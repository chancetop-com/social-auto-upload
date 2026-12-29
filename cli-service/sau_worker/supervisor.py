"""Supervise one desktop worker and coordinate operator lifecycle commands."""
import os
import signal
import subprocess
import sys
import threading
import time
from uuid import uuid4

from .children import Children
from . import volume_login
from .login import label, native_login, persist_app_login, retire_legacy_jobs, start_browsers
from .state import held, lock, read, write
from .worker import Settings
from .polling import STATUS_EXPIRY_SECONDS, timing_overrides
from .rollout import complete_legacy_runtime, start_monitor


class Backoff:
    delays = (0, 10, 20, 40, 80, 160, 300)

    def __init__(self):
        self.failures = 0

    def after_exit(self, uptime):
        if uptime >= 600:
            self.failures = 0
        delay = self.delays[min(self.failures, len(self.delays) - 1)]
        self.failures += 1
        return delay


def interpreter(root):
    return root / "program/runtime" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def requested(state, generation):
    request = read(state / "request.json")
    return request.get("action") if request.get("generation") == generation else None


def ending(state, generation):
    return (requested(state, generation) or (state / "disabled").exists()
            or read(state / "supervisor.json").get("generation") != generation
            or not held(state / "supervisor.lock"))


def claimed_worker(root, generation):
    state = root / "state"
    # A replacement supervisor cannot start a second claiming process while an
    # orphaned worker finishes its command and attempts its original report.
    with lock(state / "worker.lock", lifetime=True) as acquired:
        if not acquired:
            return 1
        if ending(state, generation):
            return 0
        # Works when this supervisor has already died and Popen is gone.
        # The marker addresses this unique worker birth, never a reused PID.
        nonce = uuid4().hex
        kill = state / ("force-" + nonce)
        write(state / "worker-owner.json", {"nonce": nonce})

        def check_force():
            while not kill.exists():
                time.sleep(.1)
            os._exit(125)

        threading.Thread(target=check_force, daemon=True).start()
        os.environ["SAU_WORKER_GENERATION"] = generation
        sys.argv = ["cli-service", "run"]
        from .__main__ import main
        return main()


def supervise(root):
    state = root / "state"
    macos = sys.platform == "darwin"
    login_generation = os.environ.get(volume_login.GENERATION) if macos else None
    if login_generation:
        plist = volume_login.login_plist(label(root))
        # bootstrap may return just as the app starts. Wait for control before
        # taking the supervisor lock so stop/drain can always make progress.
        while volume_login.generation(volume_login.read_plist(plist)) == login_generation:
            with lock(state / "control.lock") as can_register:
                if can_register:
                    if (volume_login.generation(volume_login.read_plist(plist)) != login_generation or
                            (state / "disabled").exists() or (state / "uninstalled").exists()):
                        return 0
                    (state / "volume-handoff-stopped").unlink(missing_ok=True)
                    persist_app_login(root)
                    if (root / ".versions/switch").is_file():
                        from .desktop import launcher_script
                        from .state import atomic_write
                        entry = root / "cli-service"
                        script = launcher_script(windows=False)
                        if entry.is_file() and entry.read_text(encoding="utf-8") != script:
                            atomic_write(entry, script, executable=True)
                    retire_legacy_jobs(root)
                    break
            time.sleep(.05)
        else:
            return 0
    if login_generation:
        def current_login():
            return (volume_login.generation(volume_login.read_plist(plist)) == login_generation and
                    not (state / "disabled").exists() and not (state / "uninstalled").exists())
        if complete_legacy_runtime(root, current_login):
            return 75  # The release host re-enters through the newly published interpreter.
        if not current_login():
            return 0
    with lock(state / "supervisor.lock", lifetime=True) as acquired:
        if not acquired or (state / "disabled").exists() or (state / "uninstalled").exists():
            return 0
        if login_generation and volume_login.generation(volume_login.read_plist(plist)) != login_generation:
            # stop rotates the plist before draining; re-check under this lock.
            return 0
        if macos and not login_generation:
            with lock(state / "control.lock") as can_register:
                if can_register and not (state / "volume-handoff-stopped").exists():
                    persist_app_login(root)
        generation = uuid4().hex
        status_file = state / "supervisor.json"
        status = {"generation": generation, "pid": os.getpid(), "workerPid": None,
                  "lastExit": read(status_file).get("lastExit"), "nextAttempt": None}
        if login_generation:
            status["volumeLoginGeneration"] = login_generation
        if held(state / "polling-start.lock"):
            handoff = read(state / "polling-start.json")
            os.environ.update(timing_overrides(handoff.get("timers", {})))
            status["pollingStartId"] = handoff.get("id")
        write(status_file, status)
        quitting = False

        def stop_on_signal(_signal, _frame):
            nonlocal quitting
            quitting = True

        signal.signal(signal.SIGTERM, stop_on_signal)
        signal.signal(signal.SIGINT, stop_on_signal)
        children = Children(state)
        retry = Backoff()
        start_browsers(Settings.from_env(os.environ))
        monitor = start_monitor(root)
        release = monitor.agent if monitor else None
        retry_release = 0
        process = None
        due = time.monotonic()
        with (state / "worker.log").open("ab") as log:
            while True:
                action = requested(state, generation)
                if quitting and not action:
                    write(state / "request.json", {"generation": generation, "action": "stop"})
                    action = "stop"
                exited = False
                changing = release and release.needs_drain()
                stopping = action or (state / "disabled").exists() or changing
                if process is not None and process.poll() is not None:
                    elapsed = time.monotonic() - started
                    delay = retry.after_exit(elapsed)
                    reason = action or ("upgrade" if changing else "disabled" if stopping else "unexpected")
                    status.update(workerPid=None, lastExit={"reason": reason, "code": process.returncode, "at": time.time()},
                                  nextAttempt=None if stopping else time.time() + delay)
                    write(status_file, status)
                    process = None
                    due = time.monotonic() + delay
                    exited = reason == "unexpected"
                if monitor and not action:
                    monitor.observe(status["workerPid"], exited=exited)
                if stopping:
                    if action == "force":
                        # Popen refers to this child; the CLI registry uses per-process nonces.
                        if process is not None:
                            process.kill()
                        elif not held(state / "worker.lock"):
                            children.terminate()
                    if process is None and not held(state / "worker.lock") and not children.count():
                        status.update(workerPid=None, nextAttempt=None)
                        write(status_file, status)
                        if changing and not action and not (state / "disabled").exists():
                            if release.can_advance() and time.monotonic() >= retry_release:
                                if monitor.after_drain():
                                    monitor.stop()
                                    return 0 if requested(state, generation) else 75
                                retry_release = time.monotonic() + 5
                        else:
                            if monitor:
                                monitor.stop()
                            return 0
                elif (process is None and time.monotonic() >= due and not held(state / "worker.lock")
                      and not (release and release.waiting_for_switch())):
                    started = time.monotonic()
                    process = subprocess.Popen([interpreter(root), "-IB", "-m", "sau_worker.desktop", "_worker",
                                                generation], cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
                    status.update(workerPid=process.pid, nextAttempt=None)
                    write(status_file, status)
                time.sleep(.1)


def local_status(root):
    state = root / "state"
    manifest = read(root / "program/release.json")
    supervisor = read(state / "supervisor.json")
    worker = read(state / "worker.json")
    running = held(state / "supervisor.lock")
    worker_live = held(state / "worker.lock") and worker.get("pid") == supervisor.get("workerPid")
    enabled = not (state / "disabled").exists()
    ready = (worker_live and running and enabled and worker.get("claimReady", False)
             and not requested(state, supervisor.get("generation"))
             and time.time() - worker.get("updatedAt", 0) < STATUS_EXPIRY_SECONDS)
    active = Children(state).count(excluding=worker.get("sessionId") if worker_live else None)
    if worker_live:
        active += worker.get("active", 0)
    capacity = worker.get("capacity") if worker_live else None
    capacity = capacity or int(os.environ.get("WORKER_MAX_CONCURRENCY", 1))
    upgrade = read(state / "upgrade.json")
    return {"upgrade": {k: upgrade.get(k) for k in ("releaseId","batchId","step","defect")} if upgrade else None,
            "root": str(root), "running": running, "enabled": enabled, "claimReady": bool(ready and active < capacity),
            "release": manifest.get("version"), "revision": manifest.get("revision"),
            "gatewayOrigin": worker.get("gatewayOrigin") if worker_live else None,
            "cliRelease": worker.get("cliRelease") if worker_live else None,
            "activeCount": active, "capacity": capacity,
            "pid": supervisor.get("pid") if running else None, "workerPid": supervisor.get("workerPid") if worker_live else None,
            "sessionId": worker.get("sessionId") if worker_live else None,
            "lastExit": supervisor.get("lastExit"), "nextAttempt": supervisor.get("nextAttempt") if running else None}


def drain(root, force=False):
    state = root / "state"
    children = Children(state)
    while True:
        supervisor = read(state / "supervisor.json")
        if held(state / "supervisor.lock"):
            action = "force" if force or requested(state, supervisor.get("generation")) == "force" else "stop"
            if supervisor.get("generation") and requested(state, supervisor["generation"]) != action:
                write(state / "request.json", {"generation": supervisor["generation"], "action": action})
        elif not held(state / "worker.lock"):
            if not children.count():
                return
            if force:
                children.terminate()
        if force and held(state / "worker.lock"):
            nonce = read(state / "worker-owner.json").get("nonce")
            if nonce:
                (state / ("force-" + nonce)).touch()
        time.sleep(.1)


def start(root, *, login_generation=None, polling_start_id=None):
    state = root / "state"
    if not login_generation and ((state / "disabled").exists() or (state / "uninstalled").exists()):
        return local_status(root)
    helper = volume_login.launcher_directory(root) if sys.platform == "darwin" else None
    expected = None
    if helper:
        if volume_login.on_volume(root):
            print("If prompted, allow SAU Worker to access the removable volume.", file=sys.stderr, flush=True)
        expected = login_generation or native_login(root, start=True)
        plist = volume_login.login_plist(label(root))
    retry_at = 0
    deadline = time.monotonic() + (120 if helper else 15)
    while True:
        if helper and volume_login.generation(volume_login.read_plist(plist)) != expected:
            raise ValueError("This worker start was cancelled or superseded")
        snapshot = read(state / "supervisor.json")
        if (snapshot.get("pid") and held(state / "supervisor.lock") and
                (not polling_start_id or snapshot.get("pollingStartId") == polling_start_id) and
                (not helper or snapshot.get("volumeLoginGeneration") == expected)):
            return {"root": str(root), "pid": snapshot["pid"]}
        if helper and time.monotonic() >= retry_at:
            retry_at = time.monotonic() + .5
            error = volume_login.failure(root, label(root), expected)
            if error:
                raise ValueError(error)
        if time.monotonic() >= deadline:
            if helper:
                raise ValueError(f"Supervisor did not start. Open the SAU Worker app under {helper} in Finder to check access, "
                                 f"then run cli-service start. When the volume is writable, see {state}/launcher.log.")
            raise ValueError("Supervisor did not start; see state/worker.log and the user's login task")
        if not helper and time.monotonic() >= retry_at:
            native_login(root, start=True)
            retry_at = time.monotonic() + 2
        time.sleep(.05)

"""Occupancy follows the paired CLI process, even if its worker disappears."""
from contextlib import contextmanager
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import time
from typing import NamedTuple
from uuid import uuid4

from .state import held, lock, read


class Deadline(NamedTuple):
    """Process-shared clocks. A backward wall correction cannot extend a grant.
    Wall elapsed time also covers systems whose monotonic clock pauses in sleep.
    """
    wall: float
    monotonic: float

    @classmethod
    def now(cls):
        return cls(time.time(), time.monotonic())

    def after(self, seconds):
        return Deadline(self.wall + seconds, self.monotonic + seconds)

    def remaining(self):
        return min(self.wall - time.time(), self.monotonic - time.monotonic())


def discard_marker(marker):
    # A Windows status reader can briefly hold the inode after the CLI exits.
    # Housekeeping must not change the exit status or lose its completed receipt.
    try:
        marker.unlink(missing_ok=True)
        marker.with_suffix(".ready").unlink(missing_ok=True)
        marker.with_suffix(".terminate").unlink(missing_ok=True)
        marker.with_suffix(".expires").unlink(missing_ok=True)
    except PermissionError:
        pass


class Children:
    def __init__(self, state):
        self.directory = state / "children"

    def live(self, excluding=None):
        for marker in self.directory.glob("*.lock"):
            if marker.name.split(".", 1)[0] == excluding:
                continue
            if held(marker):
                yield marker
            elif marker.with_suffix(".ready").exists() and not held(marker):
                # A ready marker was written under this unique lifetime lock.
                # Its release proves that even an orphaned child has finished.
                discard_marker(marker)

    def count(self, excluding=None):
        return sum(1 for _ in self.live(excluding))

    def terminate(self):
        for marker in self.live():
            # The matching process monitors its unique marker. Never signal a stored PID.
            marker.with_suffix(".terminate").touch()

    @contextmanager
    def launch(self, session, python, args, env, *, grant=None, external=False):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        marker = self.directory / (session + "." + uuid4().hex + ".lock")
        argv = [*python, "-m", "sau_worker.children", str(marker), *args]
        with subprocess.Popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", errors="replace") as proc:
            def stop():
                if not external or proc.stdin is not None:
                    proc.kill()  # Module is the command, or launch has not yet been authorized.
                else:
                    # Killing a watchdog alone would strand its command.
                    try:
                        marker.with_suffix(".terminate").touch()
                    except OSError:
                        marker.with_suffix(".expires").unlink(missing_ok=True)

            try:
                if grant is not None:
                    grant.attach(stop, marker.with_suffix(".expires"))
                # Grant execution only after the child holds its own occupancy lock.
                # EOF before that grant (parent crash) means no command may start.
                deadline = time.monotonic() + 15
                while not marker.with_suffix(".ready").exists() and proc.poll() is None:
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(argv, 15)
                    time.sleep(.02)
                if proc.poll() is None:
                    if grant is not None and grant.remaining <= 0:
                        raise OSError("Profile lease expired before CLI launch")
                    control, proc.stdin = proc.stdin, None
                    with control:
                        mode = "external" if external else "leased" if grant is not None else "run"
                        control.write(mode + "\n")
                yield proc
            except BaseException:
                stop()
                proc.wait()
                raise
            finally:
                if grant is not None:
                    grant.child_deadline = None
                    grant.stop = None
                discard_marker(marker)


def dispatch():
    marker = Path(sys.argv.pop(1))
    # Readers can briefly hold the lock while checking capacity.
    while True:
        with lock(marker, lifetime=True) as acquired:
            if acquired:
                marker.with_suffix(".ready").touch()
                command = sys.stdin.readline()
                if command == "external\n":
                    run_external(marker)
                elif command in ("run\n", "leased\n"):
                    run_cli(marker, leased=command == "leased\n")
                return
        time.sleep(.01)


def remaining(marker, leased=True):
    if marker.with_suffix(".terminate").exists():
        return 0
    if not leased:
        return .1
    try:
        return Deadline(*read(marker.with_suffix(".expires"))).remaining()
    except (OSError, ValueError, TypeError):
        return 0


def run_external(marker):
    # Own the process handle until exit, including after the Worker crashes.
    # Inherit the original pipes so streaming and late receipts stay intact.
    if os.name == "nt":
        from .windows_job import contain_watchdog
        contain_watchdog()
    if remaining(marker) <= 0:
        sys.exit(125)
    with subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, start_new_session=os.name == "posix") as child:
        while (delay := remaining(marker)) > 0:
            try:
                sys.exit(child.wait(timeout=min(.05, delay)))
            except subprocess.TimeoutExpired:
                pass
        if child.poll() is not None:
            sys.exit(child.returncode)  # Preserve evidence that raced the deadline.
        if os.name == "posix":
            # This watcher is the sole reaper. The group leader cannot
            # have its PID reused until wait, even if a shell wraps the CLI.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            child.kill()
        sys.exit(125)


def run_cli(marker, *, leased):
    def watch():
        while (delay := remaining(marker, leased)) > 0:
            time.sleep(min(.1, delay))
        os._exit(125)
    if remaining(marker, leased) <= 0:
        os._exit(125)
    threading.Thread(target=watch, daemon=True).start()
    sys.argv[0] = "sau"
    runpy.run_module("sau_cli", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    dispatch()

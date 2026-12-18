"""Stage an authenticated Git revision with uv before a native host switches it."""

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tarfile
import threading
import time
from importlib.metadata import version
from uuid import UUID, uuid4
from tempfile import TemporaryDirectory

import httpx

from . import __version__
from .gateway_retry import GatewayRetry
from .polling import Polling, STATUS_EXPIRY_SECONDS
from .state import atomic_write, held, lock, read, write

DEFAULT_REPO_URL = "git@github.com:chancetop-com/social-auto-upload.git"
DEFAULT_HTTPS_REPO_URL = "https://github.com/chancetop-com/social-auto-upload.git"
MAX_DEFECT_REASON_LEN = 512

# Deterministic integrity defects in the pinned lockfile.
_LOCK_DEFECT_MARKERS = (
    "hash mismatch",
    "hashes are required",
    "missing a hash",
    "does not match the hashes",
    "does not match the expected hash",
    "invalid requirement",
    "failed to parse",
)

# Deterministic defects in the checked-out repository itself.
_SOURCE_DEFECT_MARKERS = (
    "failed to parse",
    "pyproject.toml",
    "build backend returned an error",
    "syntaxerror",
    "importerror",
    "modulenotfounderror",
    "attributeerror",
    "does not appear to be a python project",
    "invalid metadata",
)

# A genuine resolution failure is a defect, but an unreachable index or a cold
# cache also surfaces as "No solution found"; _TRANSIENT_UV_MARKERS wins.
_SOLVER_DEFECT_MARKERS = (
    "no solution found",
    "no wheels with a matching",
    "no matching distribution",
    "unsatisfiable",
)

_TRANSIENT_UV_MARKERS = (
    "failed to fetch",
    "failed to download",
    "error sending request",
    "request failed",
    "client error",
    "timed out",
    "timeout",
    "temporary failure",
    "name or service not known",
    "nodename nor servname",
    "network is unreachable",
    "network was disabled",
    "connection refused",
    "connection reset",
    "broken pipe",
    "could not connect",
    "proxy",
    "ssl",
    "tls",
    "certificate",
    "no cached",
    "not found in the cache",
    "offline",
    "failed to resolve requirements from `build-system.requires`",
    "failed to resolve requirements from build-system.requires",
    "failed to install build dependencies",
    "http status 429",
    "http status 500",
    "http status 502",
    "http status 503",
    "http status 504",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
)


def summarize_defect_reason(prefix: str, detail: str = "", *, max_length: int = MAX_DEFECT_REASON_LEN) -> str:
    head = " ".join((prefix or "").split())
    tail = " ".join((detail or "").split())
    if tail and head:
        combined = f"{head}: {tail}"
    else:
        combined = head or tail or "Release defect"
    if len(combined) <= max_length:
        return combined
    if max_length <= 3:
        return combined[:max_length]
    return combined[: max_length - 3].rstrip() + "..."


def _uv_failure_kind(stderr: str, defect_markers) -> str:
    """Classify a uv failure by root cause, not by its outer download wrapper.

    uv nests an integrity error under a generic ``Failed to download`` header, so
    explicit lock/source defect markers must win over transient-network markers.
    A solver failure only counts as a defect when no transient marker shows the
    index was unreachable, the cache was cold or the network was disabled.
    """
    lowered = stderr.lower()
    if any(marker in lowered for marker in defect_markers):
        return "defect"
    if any(marker in lowered for marker in _TRANSIENT_UV_MARKERS):
        return "transient"
    if any(marker in lowered for marker in _SOLVER_DEFECT_MARKERS):
        return "defect"
    return "transient"


def _record_defect_log(root: Path, revision: str, summary: str, detail: str) -> None:
    try:
        state = Path(root) / "state"
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = f"[{timestamp}] revision={revision} {summary}\n{detail}\n\n"
        with (state / "release-defect.log").open("a", encoding="utf-8") as handle:
            handle.write(entry)
    except OSError:
        pass


def resolve_repo_url(env=None):
    merged = env if env is not None else os.environ
    explicit = (merged.get("SAU_REPO_URL") or "").strip()
    if explicit:
        return explicit
    if (merged.get("SAU_GITHUB_TOKEN") or "").strip() and not (merged.get("SAU_GIT_SSH_KEY") or "").strip():
        return DEFAULT_HTTPS_REPO_URL
    return DEFAULT_REPO_URL


class StageError(ValueError):
    """Retry git/uv staging without treating transient network or index errors as a release defect."""


DownloadError = StageError


class BatchClosed(ValueError):
    """This desktop lost its serialized grant before the release was committed."""


class ReleaseDefect(ValueError):
    """A checked-out revision is incomplete or fails its paired worker/CLI check."""


PackageDefect = ReleaseDefect


def target_python(image):
    return image / "runtime" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _uv_bin(env=None):
    env = env if env is not None else os.environ
    configured = env.get("SAU_UV_BIN")
    if configured:
        return configured
    found = shutil.which("uv", path=env.get("PATH"))
    if found:
        return found
    home = Path(env.get("USERPROFILE") or env.get("HOME") or Path.home())
    candidates = (
        [home / ".local/bin/uv.exe", home / "AppData/Local/uv/uv.exe"]
        if os.name == "nt"
        else [home / ".local/bin/uv", Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")]
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise StageError("uv executable not found; set SAU_UV_BIN or install uv")


def _git_env(env=None):
    merged = dict(env if env is not None else os.environ)
    merged["GIT_TERMINAL_PROMPT"] = "0"
    ssh_key = merged.get("SAU_GIT_SSH_KEY", "").strip()
    if ssh_key:
        merged["GIT_SSH_COMMAND"] = (
            f"ssh -i {shlex.quote(ssh_key)} -o IdentitiesOnly=yes -o BatchMode=yes"
        )
    token = merged.get("SAU_GITHUB_TOKEN", "").strip()
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        count = int(merged.get("GIT_CONFIG_COUNT", "0"))
        merged["GIT_CONFIG_COUNT"] = str(count + 1)
        merged[f"GIT_CONFIG_KEY_{count}"] = "http.https://github.com/.extraHeader"
        merged[f"GIT_CONFIG_VALUE_{count}"] = f"AUTHORIZATION: basic {basic}"
    return merged


def fetch_source(root, revision, destination, *, env=None):
    merged = _git_env(env)
    repo_url = resolve_repo_url(merged)
    cache = root / "state/repo.git"
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not (cache / "HEAD").is_file():
        subprocess.run(
            ["git", "init", "--bare", str(cache)],
            env=merged,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
    has_commit = subprocess.run(
        ["git", "--git-dir", str(cache), "cat-file", "-e", f"{revision}^{{commit}}"],
        env=merged,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if has_commit.returncode != 0:
        fetched = subprocess.run(
            ["git", "--git-dir", str(cache), "fetch", "--depth=1", repo_url, revision],
            env=merged,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if fetched.returncode != 0:
            fallback = subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(cache),
                    "fetch",
                    repo_url,
                    "+refs/heads/*:refs/remotes/origin/*",
                    "+refs/tags/*:refs/tags/*",
                ],
                env=merged,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if fallback.returncode != 0:
                raise StageError("Git fetch failed for release revision")
        verify = subprocess.run(
            ["git", "--git-dir", str(cache), "cat-file", "-e", f"{revision}^{{commit}}"],
            env=merged,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        if verify.returncode != 0:
            raise StageError("Release commit not found in repository")

    destination.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        ["git", "--git-dir", str(cache), "archive", "--format=tar", revision],
        env=merged,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            archive.extractall(destination, filter="data")
    finally:
        if proc.stdout:
            proc.stdout.close()
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        rc = proc.wait()
    if rc != 0:
        raise StageError(f"git archive failed: {stderr.strip()}")


def macos_python_directory(root, env):
    return Path(env.get("UV_PYTHON_INSTALL_DIR") or root / "state/uv-python").resolve()


def build_runtime(root, revision, target, image, *, env=None):
    merged = dict(env if env is not None else os.environ)
    source = image.parent / "source"
    if source.exists():
        shutil.rmtree(source)
    fetch_source(root, revision, source, env=merged)

    lockfile = source / "desktop/requirements.lock"
    if not (lockfile.is_file() and (source / "pyproject.toml").is_file() and (source / "cli-service/pyproject.toml").is_file()):
        raise ReleaseDefect("Revision is missing desktop/requirements.lock or project manifests")

    uv = _uv_bin(merged)
    python_version = merged.get("SAU_PYTHON_VERSION", "3.11")
    runtime = image / "runtime"
    image.mkdir(parents=True, exist_ok=True)
    uv_env = {**merged, "PYTHONDONTWRITEBYTECODE": "1"}
    macos = target.startswith("macos-")
    if macos:
        uv_env.setdefault("UV_CACHE_DIR", str(root / "state/uv-cache"))
        uv_env["UV_PYTHON_INSTALL_DIR"] = str(macos_python_directory(root, merged))

    venv_run = subprocess.run(
        [uv, "venv", *(["--managed-python"] if macos else []), "--no-config", "--python", python_version, str(runtime)],
        env=uv_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if venv_run.returncode != 0:
        raise StageError(f"uv venv failed: {venv_run.stderr.strip()}")

    venv_python = target_python(image)
    if macos and not venv_python.resolve().is_relative_to(Path(uv_env["UV_PYTHON_INSTALL_DIR"]).resolve()):
        raise StageError("Worker Python is outside UV_PYTHON_INSTALL_DIR")
    pip_cmd = [
        uv,
        "pip",
        "install",
        "--no-config",
        "--python",
        str(venv_python),
        "--only-binary",
        ":all:",
        "--require-hashes",
        "-r",
        str(lockfile),
    ]
    index_url = merged.get("SAU_PIP_INDEX_URL", "").strip()
    if index_url:
        pip_cmd.extend(["--default-index", index_url])
    deps_run = subprocess.run(
        pip_cmd,
        env=uv_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if deps_run.returncode != 0:
        err = deps_run.stderr.strip()
        if _uv_failure_kind(err, _LOCK_DEFECT_MARKERS) == "defect":
            summary = summarize_defect_reason("Locked dependency install failed", err)
            _record_defect_log(root, revision, "Locked dependency install failed", err)
            raise ReleaseDefect(summary)
        raise StageError(summarize_defect_reason("uv pip install dependencies failed", err))

    app_cmd = [
        uv,
        "pip",
        "install",
        "--no-config",
        "--python",
        str(venv_python),
        "--no-deps",
    ]
    if index_url:
        app_cmd.extend(["--default-index", index_url])
    app_cmd.extend([str(source), str(source / "cli-service")])
    app_run = subprocess.run(
        app_cmd,
        env=uv_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if app_run.returncode != 0:
        err = app_run.stderr.strip()
        if _uv_failure_kind(err, _SOURCE_DEFECT_MARKERS) == "defect":
            summary = summarize_defect_reason("Local source install failed", err)
            _record_defect_log(root, revision, "Local source install failed", err)
            raise ReleaseDefect(summary)
        raise StageError(summarize_defect_reason("uv pip install local source failed", err))

    ver_run = subprocess.run(
        [str(venv_python), "-IB", "-c", "import sau_worker; print(sau_worker.__version__)"],
        env=uv_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if ver_run.returncode != 0 or not ver_run.stdout.strip():
        raise ReleaseDefect("Installed worker version could not be determined")
    manifest = {
        "schema": 1,
        "revision": revision,
        "target": target,
        "version": ver_run.stdout.strip(),
    }
    atomic_write(image / "release.json", json.dumps(manifest, sort_keys=True))


def verify_image(image, assignment):
    machine = {"amd64": "x86_64"}.get(platform.machine().lower(), platform.machine().lower())
    target = {"Darwin": "macos", "Windows": "windows"}.get(platform.system(), "") + "-" + machine
    expected = {"schema": 1, "revision": assignment["revision"], "target": target, "version": __version__}
    if (
        read(image / "release.json") != expected
        or target != assignment["target"]
        or version("social-auto-upload") != __version__
        or version("social-media-worker") != __version__
    ):
        raise ReleaseDefect("Release revision, target or paired CLI version mismatch")
    probe_proc = subprocess.run(
        [sys.executable, "-IB", "-m", "sau_cli", "--version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if probe_proc.returncode or probe_proc.stdout.strip() != "sau " + __version__:
        raise ReleaseDefect("Paired CLI failed its version check")


def probe(image, assignment):
    try:
        result = subprocess.run(
            [
                target_python(image),
                "-IB",
                "-m",
                "sau_worker.desktop",
                "_verify",
                assignment["revision"],
                assignment["target"],
            ],
            cwd=image,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=90,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, PermissionError) as exc:
        raise ReleaseDefect("Staged runtime cannot start its Python environment") from exc
    if result.returncode:
        raise ReleaseDefect("Staged revision failed its paired worker/CLI check")


def prepare_legacy_runtime_link(image):
    """A released builder calls the new _verify while its image is still private."""
    staging = image.parent
    if (image.name != "image" or staging.name != "staging" or staging.parent.name != ".versions"):
        return
    root = staging.parent.parent
    runtime = image / "runtime"
    if runtime.is_symlink() or target_python(image).resolve().is_relative_to(macos_python_directory(root, os.environ)):
        return
    # A relative pointer survives the old host's staged directory renames.
    runtime.rename(image / "runtime-bootstrap")
    runtime.symlink_to("runtime-bootstrap", target_is_directory=True)


def complete_legacy_runtime(root, current_login):
    """Build before claiming. A transient failure is retried by the login job."""
    program = root / "program"
    runtime = program / "runtime"
    if not runtime.is_symlink() or runtime.readlink() != Path("runtime-bootstrap"):
        return False
    state = root / "state"
    with lock(state / "install.lock") as acquired:
        if not acquired:
            raise StageError("Another installer is active; retrying the worker start")
        if not current_login() or runtime.readlink() != Path("runtime-bootstrap"):
            return False
        assignment = read(state / "upgrade.json")
        if not assignment or assignment["revision"] != read(program / "release.json").get("revision"):
            raise StageError("Release assignment changed while preparing the worker runtime")
        with TemporaryDirectory(dir=root / ".versions", prefix="managed-runtime-") as temporary:
            image = Path(temporary) / "image"
            defect = None
            try:
                build_runtime(root, assignment["revision"], assignment["target"], image)
                probe(image, assignment)
            except ReleaseDefect as exc:
                defect = str(exc)
            with lock(state / "control.lock") as control:
                if not control:
                    raise StageError("Another desktop maintenance operation is active")
                if not current_login():
                    return False
                if defect is not None:
                    _record_defect_log(root, assignment["revision"], "Managed runtime verification failed", defect)
                    (root / ".versions/rollback").touch()
                    return True  # Re-enter the release host to restore the previous program.
                # Publish only a complete runtime. An interrupted build leaves
                # the old pointer executable on APFS as well as HFS+.
                installed = program / ("runtime-managed-" + uuid4().hex)
                (image / "runtime").rename(installed)
                link = Path(temporary) / "ready"
                link.symlink_to(installed.name, target_is_directory=True)
                link.replace(runtime)
    return True


def stage(root, assignment, *, builder=build_runtime, check=probe):
    versions = root / ".versions"
    versions.mkdir(mode=0o700, exist_ok=True)
    if (versions / "switch").exists():
        if (versions / "switch").read_text() != assignment["revision"]:
            raise StageError("Finishing a prior release switch")
        return
    scratch = versions / "staging"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir()
    image = scratch / "image"
    image.mkdir()
    builder(root, assignment["revision"], assignment["target"], image)
    check(image, assignment)
    atomic_write(image / "release.revision", assignment["revision"])
    ready = versions / "next"
    if ready.is_dir():
        shutil.rmtree(ready)
    image.rename(ready)
    atomic_write(versions / "switch", assignment["revision"])


def ensure_machine_id(state, preferred=None):
    identity = state / "machine-id"
    candidate = preferred or str(uuid4())
    if str(UUID(candidate)) != candidate:
        raise ValueError("machine-id must be a canonical lowercase UUID")
    if not identity.exists():
        with lock(state / "machine.lock") as acquired:
            if acquired and not identity.exists():
                atomic_write(identity, candidate)
    if not identity.is_file():
        raise ValueError("Another process is initializing the machine identity; retry")
    actual = identity.read_text().strip()
    if str(UUID(actual)) != actual:
        raise ValueError("Invalid machine-id on disk")
    return actual


def installation(root):
    program = root / "program"
    marker = program / "release.revision"
    if not marker.exists():
        return None
    state = root / "state"
    machine_id = ensure_machine_id(state)
    manifest = read(program / "release.json")
    observed = {
        "machineId": machine_id,
        "revision": marker.read_text().strip(),
        "target": manifest["target"],
    }
    batch = read(state / "upgrade.json")
    if batch.get("step") == "validating" and all(
        batch.get(k) == observed[k] for k in ("revision", "target")
    ):
        observed["batchId"] = batch["batchId"]
    return observed


def assignment_for(value, target):
    if not isinstance(value, dict):
        raise TypeError("Expected release assignment")
    keys = ("releaseId", "batchId", "revision", "target")
    result = {key: value[key] for key in keys}
    for key in ("releaseId", "batchId"):
        UUID(result[key])
    if result["target"] != target or not re.fullmatch("[a-f0-9]{40}", result["revision"]):
        raise ValueError("Invalid Gateway release revision or target")
    return result


def progress_body(root, batch, phase, **extra):
    return {key: batch[key] for key in ("releaseId", "batchId")} | {
        "machineId": installation(root)["machineId"],
        "phase": phase,
        **extra,
    }


class ReleaseAgent:
    def __init__(self, root, client, auth, polling=Polling()):
        self.root = root
        self.client = client
        self.auth = auth
        self.state = root / "state"
        self.pending = self.state / "upgrade.json"
        self.versions = root / ".versions"
        self.grant = None
        self.transition = threading.Lock()
        self.requests = threading.Lock()
        self.retry = GatewayRetry(polling)
        self.retry_at = 0

    def post(self, path, body):
        # Staging and the monitor share one signed client. A concurrent
        # progress request must also respect a discovery Retry-After.
        with self.requests:
            if time.monotonic() < self.retry_at:
                raise httpx.RequestError("Release requests paused")

            def send():
                return self.client.post("/session/release/" + path, auth=self.auth,
                                        follow_redirects=False, json=body)

            try:
                response = send()
                if self.retry.needs_auth(response.status_code):
                    self.auth.refresh_on_next_request()
                    response = send()
                response.raise_for_status()
            except httpx.HTTPError as exc:
                delay = self.retry.backoff(exc)
                self.retry_at = time.monotonic() + delay if delay is not None else float("inf")
                raise
            self.retry.succeeded()
            self.retry_at = 0
            return response.json()

    def progress(self, batch, phase, **extra):
        if phase == "defect" and isinstance(extra.get("reason"), str):
            extra = {**extra, "reason": summarize_defect_reason(extra["reason"])}
        return self.post("progress", progress_body(self.root, batch, phase, **extra))

    def clear(self):
        # Only the supervisor clears the previous program and the assignment.
        retired = self.root / ".retired-release"
        if retired.exists():
            shutil.rmtree(retired)
        if self.versions.is_dir():
            self.versions.rename(retired)
            shutil.rmtree(retired)
        (self.state / "release-check-result.json").unlink(missing_ok=True)
        self.pending.unlink(missing_ok=True)
        self.grant = None

    def discover(self):
        observed = installation(self.root)
        if not observed:
            return
        batch = read(self.pending)
        if batch.get("step") in ("draining", "staging", "validating"):
            observed["batchId"] = batch["batchId"]
        worker = read(self.state / "worker.json")
        # A new process writes local status even when its first report failed.
        # Until the Gateway confirms it, renew by installation and batch only.
        if (worker.get("sessionId") and worker.get("updatedAt") and held(self.state / "worker.lock") and
                worker.get("pid") == read(self.state / "supervisor.json").get("workerPid")):
            observed["sessionId"] = worker["sessionId"]
        reply = self.post("discover", observed)
        assignment = reply["assignment"]
        if assignment is not None:
            pin = assignment_for(assignment, observed["target"])
            if assignment.get("machineId", observed["machineId"]) != observed["machineId"]:
                raise ValueError("Assignment belongs to a different desktop")
            if "version" in assignment:
                version = assignment["version"]
                if (pin["revision"] == observed["revision"] and
                        version != read(self.root / "program/release.json").get("version")):
                    raise ValueError("Installed version differs from the Gateway release pin")
                if not batch or "version" in batch:
                    pin["version"] = version
            assignment = pin
        # During a long build continue renewing, but never tear down its files.
        # The builder must get its own final grant just before publishing.
        if not self.transition.acquire(blocking=False):
            return False
        try:
            if batch != read(self.pending):
                return False
            self.reconcile(batch, assignment, observed, reply.get("approved"))
            return True
        finally:
            self.transition.release()

    def reconcile(self, batch, assignment, observed, approved):
        previous, self.grant = self.grant, None
        if batch:
            current = assignment and all(batch.get(key) == value for key, value in assignment.items())
            if (self.versions / "revoked").exists() and not (self.versions / "previous").exists():
                self.clear()
            elif batch.get("step") == "returning":
                return
            elif (self.versions / "repair").exists():
                write(self.pending, {**batch, "step": "draining"})
                (self.state / "release-check-result.json").unlink(missing_ok=True)
                shutil.rmtree(self.versions)
            elif (self.versions / "rollback").exists():
                self.progress(batch, "defect", reason="Activated runtime or paired CLI failed startup")
                self.clear()
            elif batch.get("defect"):
                self.progress(batch, "defect", reason=batch["defect"])
                self.clear()
            elif batch.get("step") == "validating" or (
                batch.get("step") == "staging" and (self.versions / "switch").is_file()
                and (self.versions / "previous").is_dir()
            ):
                # The host can finish renaming before the supervisor persists
                # validating. No Worker could have validated in that gap.
                if batch["step"] == "staging":
                    (self.state / "release-check-result.json").unlink(missing_ok=True)
                    batch = {**batch, "step": "validating"}
                self.validate_switch(batch, assignment if current else None, previous, observed, approved)
            elif current:
                self.grant = assignment
            else:
                self.clear()
            if self.pending.exists() or (assignment and assignment["batchId"] == batch["batchId"]):
                return
        if assignment:
            write(self.pending, {**assignment, "step": "draining"})
            if self.progress(assignment, "draining")["active"]:
                self.grant = assignment
            else:
                self.clear()

    def validate_switch(self, batch, assignment, previous, observed, approved):
        result = self.state / "release-check-result.json"
        if assignment:
            if any(batch[k] != observed[k] for k in ("revision", "target")):
                raise ValueError("Activated program does not match release assignment")
            if previous != assignment:
                # Even after a supervisor restart, validate with a new
                # worker, never with a receipt left by the prior process.
                if not self.progress(batch, "switched")["active"]:
                    self.retire_validation(batch, None)
                    return
                result.unlink(missing_ok=True)
                write(self.pending, {**batch, "switched": True})
            self.grant = assignment
        receipt = read(result)
        if receipt.get("batchId") == batch["batchId"]:
            response = self.progress(
                batch,
                "ready",
                sessionId=receipt["sessionId"],
                checkWorkflowId=receipt["checkWorkflowId"],
            )
            if response["confirmed"]:
                self.clear()
            elif not response["active"]:
                self.retire_validation(batch, approved)
        elif not assignment:
            # An approval earned by a different machine cannot stand in for
            # this installation's missing validation receipt.
            self.retire_validation(batch, None)

    def retire_validation(self, batch, approved):
        # A revoked switch is not a defect. The release host must wait for
        # worker and CLI exit before restoring the last paired installation.
        keep = approved and all(approved.get(k) == batch[k] for k in ("revision", "target"))
        restore = not keep and (self.versions / "previous").is_dir()
        if restore or held(self.state / "worker.lock"):
            write(self.pending, {**batch, "step": "returning", "restore": restore})
        else:
            self.clear()

    def waiting_for_switch(self):
        return not self.grant and read(self.pending).get("step") == "validating"

    def needs_drain(self):
        return read(self.pending).get("step") in ("draining", "staging", "returning")

    def can_advance(self):
        return (bool(self.grant) and self.retry_at <= time.monotonic()
                or read(self.pending).get("step") == "returning")

    def after_drain(self):
        """Called only after the old worker, its reports and every child have exited."""
        with self.transition:
            batch = read(self.pending)
            if batch.get("step") == "returning":
                if batch.get("restore") and (self.versions / "previous").is_dir():
                    (self.versions / "revoked").touch()
                    (self.versions / "rollback").touch()
                else:
                    self.clear()
                return True
            if not self.grant or any(batch.get(key) != value for key, value in self.grant.items()):
                return False
            return self.advance(batch)

    def advance(self, batch):
        if batch.get("step") not in ("draining", "staging") or batch.get("defect") or (self.versions / "repair").exists():
            return False
        try:
            if batch["step"] == "draining":
                # Recovery may resume after either a lost response or the local write.
                if not self.progress(batch, "draining")["active"]:
                    self.clear()
                    return False
                batch["step"] = "staging"
                write(self.pending, batch)
            if not self.progress(batch, "staging")["active"]:
                self.clear()
                return False
            actual = installation(self.root)
            if any(batch[k] != actual[k] for k in ("revision", "target")):

                def check_grant(image, pinned):
                    probe(image, pinned)
                    if "version" in pinned and read(image / "release.json").get("version") != pinned["version"]:
                        raise ReleaseDefect("Staged version differs from the Gateway release pin")
                    if not self.progress(batch, "staging")["active"]:
                        raise BatchClosed("Release batch expired during staging")

                stage(self.root, batch, check=check_grant)
            batch["step"] = "validating"
            write(self.pending, batch)
            return True
        except BatchClosed:
            self.clear()
        except ReleaseDefect as exc:
            write(self.pending, {**batch, "defect": summarize_defect_reason(str(exc))})
        except (StageError, httpx.HTTPError, OSError, subprocess.SubprocessError) as exc:
            print(f"Release staging will retry ({type(exc).__name__})", file=sys.stderr, flush=True)
        return False


class ReleaseMonitor:
    """One signed discovery at startup. The supervisor loop signals local changes."""

    def __init__(self, agent):
        self.agent = agent
        self.hint = agent.state / "upgrade-hint.json"
        self.last_hint = read(self.hint)
        self.last_result = read(agent.state / "release-check-result.json")
        self.wake = threading.Event()
        self.closed = False
        self.missing_due = None
        self.missing_interval = 27 + UUID(agent.auth.device_id).int % 6000 / 1000

    def observe(self, worker_pid, *, exited=False):
        if self.agent.pending.is_file():
            self.missing_due = None
            result = read(self.agent.state / "release-check-result.json")
            if result and result != self.last_result:
                self.wake.set()
            self.last_result = result
        elif exited or self.missing_due is not None:
            worker = read(self.agent.state / "worker.json")
            if (worker_pid and worker.get("pid") == worker_pid and
                    time.time() - worker.get("updatedAt", 0) < STATUS_EXPIRY_SECONDS):
                self.missing_due = None
            elif self.missing_due is None or time.monotonic() >= self.missing_due:
                # Crash loops form a single outage. Keep the immediate check
                # and distribute subsequent checks across a six-second window.
                self.missing_due = time.monotonic() + self.missing_interval
                self.wake.set()
        hint = read(self.hint)
        if hint and hint != self.last_hint:
            self.wake.set()
        self.last_hint = hint

    def after_drain(self):
        ready = self.agent.after_drain()
        if not ready and read(self.agent.pending).get("defect"):
            self.wake.set()
        return ready

    def stop(self):
        self.closed = True
        self.wake.set()

    def watch(self):
        try:
            while True:
                self.wake.clear()
                if self.closed:
                    return
                remaining = self.agent.retry_at - time.monotonic()
                if remaining > 0:
                    self.wake.wait(min(remaining, threading.TIMEOUT_MAX))
                    continue
                try:
                    hint = read(self.hint)
                    confirmed = self.agent.discover()
                    if confirmed and hint:
                        # A different notification may have arrived during HTTP.
                        with lock(self.agent.state / "upgrade-hint.lock") as acquired:
                            if acquired and read(self.hint) == hint:
                                self.hint.unlink(missing_ok=True)
                    retry = self.agent.pending.is_file() or self.hint.is_file()
                except httpx.HTTPError as exc:
                    if self.agent.retry_at == float("inf"):
                        print(f"Release requests paused (HTTP {self.agent.retry.status}). Check configuration.",
                              file=sys.stderr, flush=True)
                    else:
                        print(f"Release discovery will retry ({type(exc).__name__})", file=sys.stderr, flush=True)
                    continue
                except (ValueError, TypeError, KeyError, OSError) as exc:
                    print(f"Release discovery will retry ({type(exc).__name__})", file=sys.stderr, flush=True)
                    retry = True
                self.wake.wait(5 if retry else None)
        finally:
            self.agent.client.close()


def start_monitor(root):
    from .worker import Settings

    if not (root / "program/release.revision").is_file():
        return None

    settings = Settings.from_env(os.environ)
    settings.auth.device_id = ensure_machine_id(root / "state")
    ca = os.environ.get("SAU_GATEWAY_CA_FILE")
    client = httpx.Client(
        base_url=settings.gateway,
        trust_env=False,
        timeout=20,
        verify=ssl.create_default_context(cafile=ca) if ca else True,
    )
    agent = ReleaseAgent(root, client, settings.auth, settings.polling)
    monitor = ReleaseMonitor(agent)
    threading.Thread(target=monitor.watch, daemon=True).start()
    return monitor

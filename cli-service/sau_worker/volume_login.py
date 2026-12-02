"""Launch a macOS worker through the signed app in its installation."""
import hashlib
import os
import sys
import shutil
from pathlib import Path
import plistlib
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from .state import atomic_write


# open -W waits for the app but does not propagate its exit status. Preserve
# KeepAlive's distinction between an operator stop and an unexpected exit.
GENERATION = "SAU_VOLUME_LOGIN_GENERATION"
OPEN_APP = """set -eu
plist="$3"
current() {
    test "$SAU_VOLUME_LOGIN_GENERATION" = "$(/usr/bin/plutil -extract EnvironmentVariables.SAU_VOLUME_LOGIN_GENERATION raw -o - "$plist" 2>/dev/null)"
}
current || exit 0
/bin/launchctl unsetenv "$2" 2>/dev/null || :
# Only LaunchServices resolves the file URL. The login job itself must not
# chdir, open log files, or read a result on an unauthorized or absent volume.
notice=""
if [ -z "$(/bin/launchctl getenv "${2}_NOTIFIED")" ]; then notice="--explain-denial"; fi
if ! /usr/bin/open -n -W -g -u "$1" --args --sau-volume-login "$SAU_VOLUME_LOGIN_GENERATION" "$notice"; then
    current || exit 0
    /bin/launchctl setenv "$2" "$SAU_VOLUME_LOGIN_GENERATION:open-failed"
    exit 1
fi
current || exit 0
case "$(/bin/launchctl getenv "$2")" in
    "$SAU_VOLUME_LOGIN_GENERATION:stopped"|"$SAU_VOLUME_LOGIN_GENERATION:denied:"*|"$SAU_VOLUME_LOGIN_GENERATION:permissions:"*) exit 0 ;;
    *) exit 1 ;;
esac
"""


def on_volume(root):
    if sys.platform != "darwin":
        return False
    volumes = Path("/Volumes")
    # APFS also exposes /Volumes through the Data firmlink and case aliases.
    return any(p.name.casefold() == "volumes" and p.exists() and p.samefile(volumes)
               for p in root.parents)


def canonical_root(root):
    if sys.platform != "darwin" or not root.is_dir():
        return root
    # F_GETPATH gives the vnode's spelling even through the Data firmlink or
    # case-insensitive aliases. Use one identity for plist, signature and host.
    import fcntl
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except PermissionError:
        # Traversing an execute-only directory can still reach the installed CLI.
        return root.resolve()
    try:
        path = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
        return Path(os.fsdecode(path))
    finally:
        os.close(fd)


def login_plist(name):
    return Path.home() / "Library/LaunchAgents" / (name + ".plist")


def read_plist(path):
    try:
        return plistlib.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def candidate_plist(path):
    # A scan may encounter foreign, corrupt XML or binary plists. plistlib
    # exposes different parser exceptions for malformed dates and XML nodes.
    try:
        value = read_plist(path)
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def generation(spec):
    return spec.get("EnvironmentVariables", {}).get(GENERATION)


def renew(spec):
    spec.setdefault("EnvironmentVariables", {})[GENERATION] = uuid4().hex


def save_plist(path, spec):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(path, plistlib.dumps(spec).decode("utf-8"))


def launcher_directory(root):
    return root / "launcher"


def remove_bundles(root, name):
    directory = launcher_directory(root)
    if not directory.is_dir() or directory.is_symlink():
        return
    for version in directory.iterdir():
        if (not version.is_dir() or version.is_symlink() or len(version.name) != 16 or
                any(c not in "0123456789abcdef" for c in version.name)):
            continue
        app = version / f"SAU Worker {name.rsplit('.', 1)[-1]}.app"
        if app.is_symlink():
            continue
        info = candidate_plist(app / "Contents/Info.plist")
        if (info.get("CFBundleIdentifier") == name + ".launcher" and
                info.get("SAUInstallRoot") == str(canonical_root(root))):
            shutil.rmtree(app)
            if not any(version.iterdir()):
                version.rmdir()
    if not any(directory.iterdir()):
        directory.rmdir()


def status_key(name):
    return "SAU_LOGIN_STATUS_" + name.rsplit(".", 1)[-1]


def failure(root, name, expected):
    # Prior to consent an app cannot even persist a failure on its own disk.
    # A per-root launchd session variable holds only a generation and an enum.
    key = status_key(name)
    result = subprocess.run(["launchctl", "getenv", key], capture_output=True, text=True)
    token, _, status = result.stdout.strip().partition(":")
    reason, _, operation = status.partition(":")
    if token != expected:
        return None
    if reason == "open-failed":
        return (f"LaunchServices could not open the SAU Worker app under {root}/launcher. "
                "Check that the volume is mounted, open the app in Finder to check access, "
                "then run cli-service start. The login task will retry.")
    if reason == "read-only":
        return f"The volume containing {root} is read-only. Remount it writable. The login task will retry."
    if reason == "wrong-installation":
        return f"The volume at {root} contains a different worker. Mount the original volume. The login task will retry."
    if reason == "failed":
        return f"The worker release host failed under {root}. See state/launcher-result and state/launcher.log."
    if reason not in ("denied", "permissions"):
        return None
    if reason == "denied":
        return (f"macOS denied access to {root}. Allow SAU Worker in System Settings > "
                "Privacy & Security > Files & Folders, then run cli-service start again.")
    path = root / ("state/machine-id" if operation == "open" else "state")
    return (f"Permission denied: {operation} {path} (errno 13). "
            "Check ownership, file modes and ACLs, then run cli-service start again.")


def prepare(root, name):
    root = canonical_root(root)
    directory = launcher_directory(root)
    if directory.is_symlink():
        raise ValueError(f"Launcher directory must be inside the installation: {directory}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    source = Path(__file__).with_name("volume-login.js")
    metadata = {
        "CFBundleIdentifier": name + ".launcher",
        "CFBundleDisplayName": f"SAU Worker ({root.parent.name}/{root.name})",
        "LSUIElement": True,
        "NSRemovableVolumesUsageDescription": "Access this worker’s installation and save its task state on the selected volume.",
        "SAUInstallRoot": str(root),
        "SAULoginPlist": str(login_plist(name)),
        "SAUStatusKey": status_key(name),
        "SAUMachineID": (root / "state/machine-id").read_text(encoding="ascii").strip(),
    }
    # Reuse the signed bundle through ordinary restarts and worker upgrades.
    # Publish an updated helper under a fresh path only after signing succeeds.
    fingerprint = hashlib.sha256(source.read_bytes() + plistlib.dumps(metadata)).hexdigest()[:16]
    app = directory / fingerprint / f"SAU Worker {name.rsplit('.', 1)[-1]}.app"
    if app.parent.is_symlink() or app.is_symlink():
        raise ValueError(f"Launcher must be inside the installation: {app}")
    if not app.exists():
        app.parent.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=app.parent) as temporary:
            staged = Path(temporary) / app.name
            subprocess.run(["/usr/bin/osacompile", "-l", "JavaScript", "-o", staged, source], check=True)
            info = staged / "Contents/Info.plist"
            info.write_bytes(plistlib.dumps(plistlib.loads(info.read_bytes()) | metadata))
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", staged], check=True)
            staged.rename(app)
    log = root / "state/launcher.log"
    log.touch(mode=0o600, exist_ok=True)
    spec = {
        "Label": name + ".app",
        "ProgramArguments": ["/bin/sh", "-c", OPEN_APP, name, app.as_uri(), status_key(name), str(login_plist(name))],
        "AssociatedBundleIdentifiers": [metadata["CFBundleIdentifier"]],
        "WorkingDirectory": "/",
        "ThrottleInterval": 30,
    }
    previous = generation(read_plist(login_plist(name)))
    if previous:
        spec["EnvironmentVariables"] = {GENERATION: previous}
    else:
        renew(spec)
    return spec

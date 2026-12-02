"""Launch an external worker from a dedicated, user-authorized macOS app."""
import hashlib
import os
import sys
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
result="$2/result"
/bin/rm -f "$result"
/usr/bin/open -n -W -g "$1" --args --sau-volume-login "$SAU_VOLUME_LOGIN_GENERATION"
current || exit 0
case "$(/bin/cat "$result")" in
    stopped|denied:*|permissions:*) exit 0 ;;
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
    if not on_volume(root):
        return root
    # F_GETPATH gives the vnode's spelling even through the Data firmlink or
    # case-insensitive aliases. Use one identity for plist, signature and host.
    import fcntl
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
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


def generation(spec):
    return spec.get("EnvironmentVariables", {}).get(GENERATION)


def renew(spec):
    spec.setdefault("EnvironmentVariables", {})[GENERATION] = uuid4().hex


def save_plist(path, spec):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(path, plistlib.dumps(spec).decode("utf-8"))


def launcher_directory(name):
    return Path.home() / "Library/Application Support/social-auto-upload-launchers" / name


def failure(directory):
    try:
        message = (directory / "result").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if message.startswith("denied:"):
        return (f"{message}. Allow removable-volume access for the SAU Worker app in macOS "
                f"System Settings and run cli-service start again. Launcher details: {directory}")
    if message.startswith("permissions:"):
        return (f"{message}. Check ownership, file modes and ACLs on the path and its parent "
                "directories, then run cli-service start again.")
    return None


def prepare(root, name):
    root = canonical_root(root)
    directory = launcher_directory(name)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    source = Path(__file__).with_name("volume-login.js")
    metadata = {
        "CFBundleIdentifier": name + ".launcher",
        "CFBundleDisplayName": f"SAU Worker ({root.parent.name}/{root.name})",
        "LSUIElement": True,
        "NSRemovableVolumesUsageDescription": "Access this worker’s installation and save its task state on the selected volume.",
        "SAUInstallRoot": str(root),
        "SAULoginPlist": str(login_plist(name)),
        "SAULauncherDirectory": str(directory),
        "SAUMachineID": (root / "state/machine-id").read_text(encoding="ascii").strip(),
    }
    # Reuse the signed bundle through ordinary restarts and worker upgrades.
    # Publish an updated helper under a fresh path only after signing succeeds.
    fingerprint = hashlib.sha256(source.read_bytes() + plistlib.dumps(metadata)).hexdigest()[:16]
    app = directory / fingerprint / f"SAU Worker {name.rsplit('.', 1)[-1]}.app"
    if not app.exists():
        app.parent.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=app.parent) as temporary:
            staged = Path(temporary) / app.name
            subprocess.run(["/usr/bin/osacompile", "-l", "JavaScript", "-o", staged, source], check=True)
            info = staged / "Contents/Info.plist"
            info.write_bytes(plistlib.dumps(plistlib.loads(info.read_bytes()) | metadata))
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", staged], check=True)
            staged.rename(app)
    log = directory / "launcher.log"
    log.touch(mode=0o600, exist_ok=True)
    spec = {
        "Label": name + ".volume",
        "ProgramArguments": ["/bin/sh", "-c", OPEN_APP, name, str(app), str(directory), str(login_plist(name))],
        "AssociatedBundleIdentifiers": [metadata["CFBundleIdentifier"]],
        "WorkingDirectory": str(directory),
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "ThrottleInterval": 30,
    }
    previous = generation(read_plist(login_plist(name)))
    if previous:
        spec["EnvironmentVariables"] = {GENERATION: previous}
    else:
        renew(spec)
    return spec

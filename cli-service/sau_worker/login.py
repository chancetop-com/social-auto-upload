"""Per-user, interactive native login registration for one installed bundle."""
import csv
import hashlib
from itertools import chain
import os
from pathlib import Path
import plistlib
import subprocess
import xml.etree.ElementTree as ET

from . import volume_login
from .state import held, read


WINDOWS = os.name == "nt"


def path_label(root):
    return "net.connexup.social-auto-upload." + hashlib.sha256(os.fsencode(root)).hexdigest()[:16]


def label(root):
    return path_label(volume_login.canonical_root(root))


def registration(root, *, windows, user):
    host = root / ("release-host.ps1" if windows else "release-host.sh")
    if not windows:
        spec = {
            "Label": label(root), "RunAtLoad": True, "LimitLoadToSessionType": "Aqua",
            "KeepAlive": {"SuccessfulExit": False},
            "ProgramArguments": [str(host)] if host.exists() else [str(root / "program/runtime/bin/python"),
                                 "-IB", "-m", "sau_worker.desktop", "_supervise"],
            "WorkingDirectory": str(root),
            "StandardOutPath": str(root / "state/worker.log"),
            "StandardErrorPath": str(root / "state/worker.log"),
        }
        if volume_login.on_volume(root):
            spec.update(volume_login.prepare(root, label(root)))
        return plistlib.dumps(spec)
    task = ET.Element("Task", version="1.2", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task")
    trigger = ET.SubElement(ET.SubElement(task, "Triggers"), "LogonTrigger")
    ET.SubElement(trigger, "UserId").text = user
    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="Operator")
    for key, value in {"UserId": user, "LogonType": "InteractiveToken", "RunLevel": "LeastPrivilege"}.items():
        ET.SubElement(principal, key).text = value
    settings = ET.SubElement(task, "Settings")
    for key, value in {"MultipleInstancesPolicy": "IgnoreNew", "DisallowStartIfOnBatteries": "false",
                       "StopIfGoingOnBatteries": "false", "ExecutionTimeLimit": "PT0S"}.items():
        ET.SubElement(settings, key).text = value
    retry = ET.SubElement(settings, "RestartOnFailure")
    ET.SubElement(retry, "Interval").text = "PT1M"
    ET.SubElement(retry, "Count").text = "999"
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="Operator"), "Exec")
    ET.SubElement(action, "Command").text = "powershell.exe" if host.is_file() else str(root / "program/runtime/Scripts/python.exe")
    ET.SubElement(action, "Arguments").text = (f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{host}"'
                                               if host.is_file() else "-IB -m sau_worker.desktop _supervise")
    ET.SubElement(action, "WorkingDirectory").text = str(root)
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def native(args, *, check=True):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, check=check)


def persist_volume_login(root):
    # A managed rollout re-enters the supervisor directly through release-host.
    # Publish the new plist for the next GUI login without unloading our own job.
    path = volume_login.login_plist(label(root))
    spec = plistlib.loads(registration(root, windows=False, user=None))
    if volume_login.read_plist(path) != spec:
        volume_login.save_plist(path, spec)


def bootout(service):
    if native(["/bin/launchctl", "print", service], check=False).returncode == 0:
        native(["/bin/launchctl", "bootout", service])


def retire_legacy_jobs(root, *, keep_loaded=False):
    # The original LaunchAgent used the literal root, including any case or
    # firmlink alias. Only retire our generated direct-host plists for this root.
    name = label(root)
    path = volume_login.login_plist(name)
    domain = f"gui/{os.getuid()}/"
    if not keep_loaded:
        bootout(domain + name)
    archived = volume_login.launcher_directory(name) / "legacy-login-items"
    pattern = "net.connexup.social-auto-upload.*.plist"
    for other in chain(path.parent.glob(pattern), archived.glob(pattern)):
        if other == path:
            continue
        try:
            spec = volume_login.read_plist(other)
            directory = Path(spec["WorkingDirectory"])
            if spec.get("ProgramArguments") not in (
                    [str(directory / "release-host.sh")],
                    [str(directory / "program/runtime/bin/python"), "-IB", "-m", "sau_worker.desktop", "_supervise"],
                    [str(directory / "program/runtime/bin/python3.11"), "-IB", "-m", "sau_worker.desktop", "_supervise"]):
                continue
            if (directory.name.casefold() != root.name.casefold() or not directory.samefile(root)
                    or other.stem != spec.get("Label")
                    or other.stem != path_label(directory)):
                continue
        except (KeyError, OSError, plistlib.InvalidFileException):
            continue
        if keep_loaded:
            if other.parent != archived:
                # The old job may own the handoff process. Remove it from next
                # login, but keep its identity for the app or operator to retire.
                archived.mkdir(mode=0o700, parents=True, exist_ok=True)
                other.replace(archived / other.name)
        else:
            bootout(domain + other.stem)
            other.unlink(missing_ok=True)


def stop_volume_login(root):
    from .supervisor import drain
    name = label(root)
    path = volume_login.login_plist(name)
    spec = volume_login.read_plist(path)
    # An untagged legacy release host can be between interpreters during a
    # switch. It must also observe stop if it requests a handoff later.
    (root / "state/volume-handoff-stopped").touch(mode=0o600)
    if not volume_login.generation(spec) and not (root / "state/disabled").exists() and (root / "state/machine-id").is_file():
        spec = plistlib.loads(registration(root, windows=False, user=None))
    if volume_login.generation(spec):
        # Revoke in-flight apps before draining. Next login reads the new ID.
        volume_login.renew(spec)
        volume_login.save_plist(path, spec)
    drain(root)
    bootout(f"gui/{os.getuid()}/{name}.volume")
    retire_legacy_jobs(root)


def activate_volume_login(root, *, handoff=False):
    from .supervisor import drain
    fence = root / "state/volume-handoff-stopped"
    if handoff and fence.exists():
        return None
    if not handoff:
        fence.unlink(missing_ok=True)
    name = label(root)
    path = volume_login.login_plist(name)
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{name}.volume"
    loaded = native(["/bin/launchctl", "print", service], check=False).returncode == 0
    spec = plistlib.loads(registration(root, windows=False, user=None))
    snapshot = read(root / "state/supervisor.json")
    token = volume_login.generation(spec)
    if (loaded and volume_login.read_plist(path) == spec and
            snapshot.get("volumeLoginGeneration") == token and held(root / "state/supervisor.lock")):
        return token
    volume_login.renew(spec)
    volume_login.save_plist(path, spec)
    drain(root)
    # During a managed handoff the caller may itself be inside the old job.
    # That release host exits cleanly after the separate app job is registered.
    retire_legacy_jobs(root, keep_loaded=handoff)
    if loaded:
        native(["/bin/launchctl", "bootout", service])
    (volume_login.launcher_directory(name) / "result").unlink(missing_ok=True)
    native(["/bin/launchctl", "bootstrap", domain, str(path)])
    return volume_login.generation(spec)


def native_login(root, *, remove=False, start=False):
    name = label(root)
    if WINDOWS:
        who = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"], text=True)
        user = next(csv.reader([who.strip()]))[-1]
        name += "-" + user
        xml = root / "state/login-task.xml"
        exists = native(["schtasks.exe", "/query", "/tn", name], check=False).returncode == 0
        if remove:
            if exists:
                native(["schtasks.exe", "/delete", "/f", "/tn", name])
            xml.unlink(missing_ok=True)
            return
        data = registration(root, windows=True, user=user)
        if not exists or not xml.exists() or xml.read_bytes() != data:
            xml.write_bytes(data)
            native(["schtasks.exe", "/create", "/tn", name, "/xml", str(xml), "/f"])
        if start:
            native(["schtasks.exe", "/run", "/tn", name])
    else:
        domain = f"gui/{os.getuid()}"
        service = f"{domain}/{name}"
        directory = Path.home() / "Library/LaunchAgents"
        plist = directory / (name + ".plist")
        if volume_login.on_volume(root):
            if remove:
                bootout(service + ".volume")
                retire_legacy_jobs(root)
                plist.unlink(missing_ok=True)
                return
            return activate_volume_login(root)
        loaded = native(["launchctl", "print", service], check=False).returncode == 0
        if remove:
            if loaded:
                native(["launchctl", "bootout", service])
            plist.unlink(missing_ok=True)
            return
        data = registration(root, windows=False, user=None)
        if not plist.exists() or plist.read_bytes() != data:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            from .state import atomic_write
            atomic_write(plist, data.decode("utf-8"))
        if not loaded:
            native(["launchctl", "bootstrap", domain, str(plist)])
        elif start:
            native(["launchctl", "kickstart", service])


def start_browsers(settings):
    """Launch each configured desktop app independently; readiness comes from inventory."""
    for provider in settings.providers:
        path = os.environ.get(provider.upper() + "_APP_PATH")
        try:
            if WINDOWS:
                candidates = {"bitbrowser": ["BitBrowser/BitBrowser.exe"],
                              "adspower": ["AdsPower Global/AdsPower Global.exe", "adspower_global/AdsPower Global.exe"]}
                if not path:
                    path = next((str(Path(base) / rel) for key in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")
                                 if (base := os.environ.get(key)) for rel in candidates[provider]
                                 if (Path(base) / rel).is_file()), None)
                if not path:
                    raise FileNotFoundError
                os.startfile(path)
            else:
                native(["open", "-g", "-a", path or {"bitbrowser": "BitBrowser", "adspower": "AdsPower Global"}[provider]])
        except (OSError, subprocess.CalledProcessError):
            print(f"Could not launch {provider}; waiting for its Local API", flush=True)

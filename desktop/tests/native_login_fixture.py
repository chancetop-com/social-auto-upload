"""Stub macOS native commands before starting an installed worker in a disposable HOME."""
import sys


def stub_commands(directory, *, defer_app=False):
    directory.mkdir(exist_ok=True)
    for name in ("launchctl", "open"):
        exe = directory / name
        exe.write_text(f"#!{sys.executable}\ndefer_app = {defer_app!r}\n" + NATIVE)
        exe.chmod(0o755)
    return str(directory) + ":/usr/bin:/bin:/usr/sbin"


NATIVE = """
import json, os, plistlib, subprocess, sys
from urllib.parse import unquote, urlparse
from pathlib import Path
home=Path(os.environ["HOME"])
args=sys.argv[1:]
with (home/'commands').open('a') as f: print(json.dumps([Path(sys.argv[0]).name,*args]), file=f)
if Path(sys.argv[0]).name == 'open': sys.exit()
if args[0] in ('getenv', 'unsetenv'): sys.exit()
if args[0] == 'bootstrap':
    plist = Path(args[2])
    spec = plistlib.loads(plist.read_bytes())
    registration = home / ('registered-' + spec['Label'])
    try:
        registration.hardlink_to(plist)
    except FileExistsError:
        sys.exit(1)
else:
    label = args[-1].rsplit('/', 1)[-1]
    registration = home / ('registered-' + label)
    if args[0] == 'print':
        sys.exit(0 if registration.exists() else 113)
    if args[0] == 'bootout':
        registration.unlink(missing_ok=True)
        sys.exit()
    spec = plistlib.loads(registration.read_bytes())
command = spec['ProgramArguments']
env = os.environ.copy()
cwd = spec['WorkingDirectory']
if spec['Label'].endswith('.app'):
    app = Path(unquote(urlparse(command[4]).path))
    info = plistlib.loads((app/'Contents/Info.plist').read_bytes())
    root = Path(info['SAUInstallRoot'])
    cwd = root
    env = {'HOME': str(home), 'PATH': os.environ['PATH'], **spec['EnvironmentVariables']}
    if defer_app:
        # Let the test own and reap the native host process group across switches.
        (home/'launch.tmp').write_text(env['SAU_VOLUME_LOGIN_GENERATION'])
        (home/'launch.tmp').replace(home/'launch')
        sys.exit()
    command = [root/'release-host.sh']
    output = root/'state/launcher.log'
else:
    output = spec['StandardOutPath']
with open(output,"ab") as log:
    subprocess.Popen(command,cwd=cwd,env=env,stdout=log,stderr=log,
                     stdin=subprocess.DEVNULL,start_new_session=True)
"""

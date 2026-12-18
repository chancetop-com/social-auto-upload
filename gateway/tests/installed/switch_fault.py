"""Pause a temporary Supervisor at an atomic release file rename."""
from pathlib import Path
import sys
import time

home = Path.home()
switch = home / "Worker/.versions/switch"


def pause(event, args):
    if event != "os.rename":
        return
    target = Path(args[1])
    if target == switch:
        point = "before-switch"
    elif target == home / "Worker/state/upgrade.json" and switch.is_file():
        point = "after-switch"
    else:
        return
    if (home / ("hold-" + point)).exists():
        (home / "blocked").write_text(point)
        time.sleep(45)


if "_supervise" in sys.argv:
    sys.addaudithook(pause)

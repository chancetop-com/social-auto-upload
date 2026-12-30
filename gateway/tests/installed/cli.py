"""Browser-free CLI shipped inside each synthetic Git revision."""
import json
import os
from pathlib import Path
import sys
import time


LABEL = "__REVISION__"
home = Path.home()
action = sys.argv[1] if sys.argv[1] == "--version" else sys.argv[2]
if (action == "--version" and LABEL == "v2" and Path(sys.prefix).parent.name == "program"
        and (home / "reject-activated").exists()):
    action = "failed-probe"

with (home / "calls").open("a") as f:
    print(json.dumps([LABEL, action, Path(sys.prefix).parent.name, os.getpid()]), file=f)

point = action
if action == "--version" and LABEL == "v2" and Path(sys.prefix).parent.name == "program":
    point = "validating" if "SAU_WORKER_GENERATION" in os.environ else "activated"
hold = home / ("hold-" + point)
if hold.exists():
    (home / "blocked").write_text(point)
until = time.monotonic() + 45
while hold.exists():
    if time.monotonic() > until:
        sys.exit(3)
    time.sleep(.03)

if action == "--version":
    print("sau __VERSION__")
elif action == "check":
    print("valid")
elif action == "upload-video":
    print("TikTok video upload submitted: synthetic.mp4")
elif action != "predownload":
    sys.exit(2)

if marker := os.environ.get("SAU_WINDOW_CLOSED_FILE"):
    Path(marker).touch()

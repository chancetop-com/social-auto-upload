"""Browser-free CLI shipped inside each synthetic Git revision."""
import json
import os
from pathlib import Path
import sys


LABEL = "__REVISION__"
home = Path.home()
action = sys.argv[1] if sys.argv[1] == "--version" else sys.argv[2]
with (home / "calls").open("a") as f:
    print(json.dumps([LABEL, action, Path(sys.prefix).parent.name, os.getpid()]), file=f)

if action == "--version":
    print("sau 0.1.0")
elif action == "check":
    print("valid")
else:
    sys.exit(2)

if marker := os.environ.get("SAU_WINDOW_CLOSED_FILE"):
    Path(marker).touch()

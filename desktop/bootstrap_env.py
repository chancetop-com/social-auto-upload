# /// script
# requires-python = ">=3.10"
# dependencies = ["python-dotenv==1.2.4"]
# ///
"""Load the desktop configuration before the paired Python runtime exists."""
import os
from pathlib import Path
import subprocess
import sys

from dotenv import load_dotenv


if __name__ == "__main__":
    path = Path(sys.argv[1]).resolve()
    load_dotenv(path, encoding="utf-8-sig", interpolate=False)
    os.environ["SAU_BOOTSTRAP_ENV_LOADED"] = "1"
    raise SystemExit(subprocess.call(sys.argv[2:]))

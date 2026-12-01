"""Load CLI settings from the environment and the operator's .env file."""
import os
from pathlib import Path

from dotenv import load_dotenv


def _data_root():
    if os.environ.get("SAU_HOME"):
        return Path(os.environ["SAU_HOME"]).expanduser().resolve()
    source = Path(__file__).resolve().parent
    if source.name == "cli" and (source.parent / "pyproject.toml").is_file():
        return source.parent
    return Path.home() / ".social-auto-upload"


_root = _data_root()
load_dotenv(_root / ".env", encoding="utf-8-sig", interpolate=False)
BASE_DIR = Path(os.environ.get("SAU_HOME") or _root).expanduser().resolve()
BASE_DIR.mkdir(parents=True, exist_ok=True)
LOCAL_CHROME_PATH = os.environ.get("LOCAL_CHROME_PATH", "")
LOCAL_BROWSER = os.environ.get("LOCAL_BROWSER", "chrome")
YT_PROXY = os.environ.get("YT_PROXY") or None

# Keep invalid values distinguishable from False: the browser option validator
# reports a usage error if this setting is actually used.
_headless = os.environ.get("LOCAL_CHROME_HEADLESS", "false").strip().lower()
LOCAL_CHROME_HEADLESS = {
    "true": True, "1": True, "yes": True, "on": True,
    "false": False, "0": False, "no": False, "off": False, "": False,
}.get(_headless, _headless)

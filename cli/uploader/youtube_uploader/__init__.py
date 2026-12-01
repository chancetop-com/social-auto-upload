from pathlib import Path

from sau_config import BASE_DIR

Path(BASE_DIR / "cookies" / "youtube_uploader").mkdir(exist_ok=True)

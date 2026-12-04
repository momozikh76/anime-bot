import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", str(DATA_DIR / "downloads")))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}

# Optional: local Bot API (raises the 50 MB bot upload limit to 2000 MB)
BOT_API_URL = os.getenv("BOT_API_URL", "").strip().rstrip("/")

# Public address of this service. Render sets RENDER_EXTERNAL_URL automatically;
# it is used for download links that keep the pretty file name (GitHub itself
# replaces spaces with dots in release assets).
PUBLIC_URL = (os.getenv("PUBLIC_URL", "").strip()
              or os.getenv("RENDER_EXTERNAL_URL", "").strip()).rstrip("/")

# Optional proxy for scraping/downloading, e.g. http://user:pass@host:port
PROXY = os.getenv("PROXY", "").strip()

# Google Drive
GDRIVE_CLIENT_JSON = os.getenv("GDRIVE_CLIENT_JSON", "").strip()
GDRIVE_TOKEN_JSON = os.getenv("GDRIVE_TOKEN_JSON", "").strip()
GDRIVE_FOLDER_ID = os.getenv("GDRIVE_FOLDER_ID", "").strip()

# GitHub release mirror
GITHUB_TOKEN = (os.getenv("GITHUB_TOKEN", "").strip()
                or os.getenv("GITHUB_PAT", "").strip())
GITHUB_REPO = os.getenv("GITHUB_REPO", "anime--sotarge").strip()
# How many newest archive releases to keep in GITHUB_REPO. Older ones are pruned
# hourly so an always-on archive cannot grow without bound. 0 disables the count
# limit. A separate total-size cap (GITHUB_ARCHIVE_GB) is also enforced.
GITHUB_KEEP_RELEASES = int(os.getenv("GITHUB_KEEP_RELEASES", "80") or 0)
# Total gigabytes the archive may hold before the oldest releases are pruned.
# 0 disables the size limit. Large episodes make a size cap safer than a count.
GITHUB_ARCHIVE_GB = float(os.getenv("GITHUB_ARCHIVE_GB", "4") or 0)

# Limits
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "1900"))
DAILY_LIMIT_PER_USER = int(os.getenv("DAILY_LIMIT_PER_USER", "15"))

SITE_HOSTS = ["https://anikototv.bz", "https://anikototv.site", "https://anikototv.to"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

QUALITIES = {"480": "480p", "720": "720p"}

# Every delivered video is re-encoded to x265 (HEVC) on GitHub Actions because
# the anime sources only ship H.264. Set X265=0 to deliver the source codec.
X265 = os.getenv("X265", "1").strip().lower() not in ("0", "false", "no", "off")
X265_CRF = {"480": int(os.getenv("X265_CRF_480", "27")),
            "720": int(os.getenv("X265_CRF_720", "26"))}
X265_PRESET = os.getenv("X265_PRESET", "fast").strip() or "fast"

# Encode a long episode as several keyframe-aligned pieces on parallel GitHub
# runners, then join them. 1 keeps the proven single-runner path; the split is
# only used when the episode is long enough and every cut lands on a keyframe.
# The GitHub-Actions standby runner is as fast as the Render host here, so it
# defaults to 4 unless the operator overrides it.
_chunks_default = "4" if os.getenv("GITHUB_ACTIONS", "").lower() == "true" else "1"
X265_CHUNKS = max(1, int(os.getenv("X265_CHUNKS", _chunks_default) or _chunks_default))

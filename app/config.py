from dataclasses import dataclass
from pathlib import Path
import os


def load_dotenv(path: Path = Path(".env")) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()


@dataclass(frozen=True)
class Settings:
    gmail_address: str = os.getenv("GMAIL_ADDRESS", "")
    gmail_app_password: str = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")
    host: str = os.getenv("HOST", "127.0.0.1")
    port: int = int(os.getenv("PORT", "8000"))
    sync_interval_minutes: int = int(os.getenv("SYNC_INTERVAL_MINUTES", "15"))
    data_dir: Path = Path(os.getenv("DATA_DIR", "./data")).resolve()
    api_token: str = os.getenv("API_TOKEN", "change-me")


settings = Settings()

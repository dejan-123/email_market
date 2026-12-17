"""Application configuration and environment loading."""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env(path=None):
    path = path or os.path.join(BASE_DIR, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    except OSError:
        pass


load_env()

_db_path = os.environ.get("EMAIL_MARKET_DB", os.path.join(BASE_DIR, "data", "leads.db"))
if _db_path != ":memory:" and not os.path.isabs(_db_path):
    _db_path = os.path.join(BASE_DIR, _db_path)
DB_PATH = _db_path


def public_base(default="http://localhost:8000"):
    return os.environ.get("PUBLIC_BASE", default).rstrip("/")

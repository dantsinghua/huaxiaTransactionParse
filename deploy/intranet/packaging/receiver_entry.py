import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from envfile import load_env

if __name__ == "__main__":
    try:
        load_env(os.environ.get("HUAXIA_ENV_FILE", ROOT / "receiver.env"))
    except (OSError, UnicodeError, ValueError):
        sys.exit("RECEIVER_ENV_INVALID")
    from runtime.service import main
    sys.exit(main())

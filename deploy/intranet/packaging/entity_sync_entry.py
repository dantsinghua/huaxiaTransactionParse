import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from envfile import load_env

if __name__ == "__main__":
    try:
        shared = Path(os.environ.get("HUAXIA_ENV_FILE", ROOT / "receiver.env"))
        load_env(shared.with_name("entity-sync.env"))
        load_env(shared)
    except (OSError, UnicodeError, ValueError):
        sys.exit("RECEIVER_ENV_INVALID")
    from runtime.entity_sync import main
    sys.exit(main())

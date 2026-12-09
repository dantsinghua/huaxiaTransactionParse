import argparse
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from envfile import load_env

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["run", "start", "stop", "check-config", "status"])
    mode = parser.parse_args().mode
    try:
        load_env(os.environ.get("HUAXIA_ENV_FILE", ROOT / "collector.env"))
        from windows_reader.sender import main
        sys.exit(main(mode))
    except Exception as error:
        sys.exit(str(error) if type(error) is ValueError and str(error).isascii()
                 and str(error).replace("_", "").isalnum() else "COLLECTOR_START_FAILED")

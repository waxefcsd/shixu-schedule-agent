"""Read-only execution evidence; does not call the model or replay writes."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.app.config import load_settings
from backend.app.harness import inspect_run
from backend.app.store import Store

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request_id')
    args = parser.parse_args()
    result = inspect_run(Store(load_settings().database_path), args.request_id)
    if result is None:
        raise SystemExit('Run not found.')
    print(json.dumps(result, ensure_ascii=True, indent=2))

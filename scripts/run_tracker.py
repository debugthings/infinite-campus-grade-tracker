from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from trackerlib import run_pipeline  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Schoology ICS and merge with Infinite Campus captures.")
    parser.add_argument(
        "--webcal-url",
        default=None,
        help="Schoology webcal/ICS URL from the user prompt. Saved into config.json when provided.",
    )
    args = parser.parse_args()
    result = run_pipeline(webcal_url=args.webcal_url)
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

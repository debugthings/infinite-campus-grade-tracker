from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ic_capture import capture_infinite_campus  # noqa: E402
from job_progress import end_job  # noqa: E402
from trackerlib import run_pipeline  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture Infinite Campus grades with Playwright.")
    parser.add_argument("--headless", action="store_true", help="Run browser headless (only works with a saved session).")
    parser.add_argument("--no-merge", action="store_true", help="Skip Schoology refresh and merge after capture.")
    parser.add_argument(
        "--webcal-url",
        default=None,
        help="Schoology webcal/ICS URL from the user prompt. Required for merge unless already saved in config.json.",
    )
    args = parser.parse_args()

    # When merging, keep the job open until run_pipeline finishes.
    capture_result = capture_infinite_campus(headless=args.headless, complete_job=args.no_merge)
    payload = {"capture": capture_result}
    if not args.no_merge:
        merge_result = run_pipeline(webcal_url=args.webcal_url)
        payload["result"] = merge_result
        end_job(
            f"All done via {capture_result.get('captureMethod', 'capture')}: "
            f"{capture_result.get('studentCount', 0)} student(s), "
            f"{merge_result.get('assignmentCount', 0)} assignments."
        )
    print(json.dumps(payload, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

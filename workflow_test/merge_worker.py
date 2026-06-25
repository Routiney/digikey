from __future__ import annotations

import argparse
from pathlib import Path

from workflow_worker import DEFAULT_DB, merge_done


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Merge completed Digi-Key CSV shard files.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--limit", type=int, default=0, help="Maximum completed tasks to merge. 0 means all currently available tasks.")
    parser.add_argument("--category-id", default="")
    parser.add_argument("--first-n-csv", type=int, default=0, help="Only merge done tasks from the first N rows of the category CSV.")
    parser.add_argument("--delete-shards", action="store_true", help="Delete shard CSV files after a successful merge.")
    parser.add_argument("--watch", action="store_true", help="Keep polling for newly completed download tasks.")
    parser.add_argument("--interval", type=float, default=30.0, help="Polling interval in seconds when --watch is enabled.")
    parser.add_argument("--continue-on-error", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return merge_done(args)


if __name__ == "__main__":
    raise SystemExit(main())

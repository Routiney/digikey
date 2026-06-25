from __future__ import annotations

import argparse
from pathlib import Path

from workflow_worker import DEFAULT_DB, fetch_images


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download product images and annotate merged CSV files.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--limit", type=int, default=0, help="Maximum completed tasks to process. 0 means all currently available tasks.")
    parser.add_argument("--category-id", default="")
    parser.add_argument("--first-n-csv", type=int, default=0, help="Only process tasks from the first N rows of the category CSV.")
    parser.add_argument("--from-shards", action="store_true", help="Read shard CSV files directly instead of waiting for merge_status=done.")
    parser.add_argument("--images-subdir", default="images")
    parser.add_argument("--image-column", default="\u56fe\u7247")
    parser.add_argument("--local-path-column", default="\u672c\u5730\u6587\u4ef6\u5730\u5740")
    parser.add_argument("--part-column", action="append", default=[], help="Part-number column used as the filename. Repeat to define fallback order.")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--delay", type=float, default=0.05)
    parser.add_argument("--max-errors", type=int, default=20)
    parser.add_argument("--max-images", type=int, default=0, help="Per-task image cap for testing. 0 means no cap.")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--continue-on-error", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return fetch_images(args)


if __name__ == "__main__":
    raise SystemExit(main())

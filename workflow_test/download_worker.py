from __future__ import annotations

import argparse
from pathlib import Path

from workflow_worker import (
    DEFAULT_DB,
    DEFAULT_DEMO_SCRIPT,
    DEFAULT_OUTPUT_ROOT,
    DEFAULT_PYTHON,
    DEFAULT_SKIP_LOG,
    run_worker,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download Digi-Key category CSV shards.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--category-id", default="")
    parser.add_argument("--largest-first", action="store_true")
    parser.add_argument("--csv-order", action="store_true", help="Pick pending tasks in the original category CSV order.")
    parser.add_argument("--first-n-csv", type=int, default=0, help="Only pick tasks from the first N rows of the category CSV.")
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--demo-script", type=Path, default=DEFAULT_DEMO_SCRIPT)
    parser.add_argument("--python", type=Path, default=DEFAULT_PYTHON)
    parser.add_argument("--execution-mode", choices=("inline", "subprocess"), default="inline")
    parser.add_argument("--max-pages", type=int, default=0)
    parser.add_argument("--session-download-limit", type=int, default=None)
    parser.add_argument("--skip-product-count-le", type=int, default=1, help="Skip categories at or below this product count and record them. Use -1 to disable.")
    parser.add_argument("--skip-log", type=Path, default=DEFAULT_SKIP_LOG)
    parser.add_argument("--continue-on-error", action="store_true")
    parser.add_argument("--recover-running", action=argparse.BooleanOptionalAction, default=True, help="Treat tasks left as running by an interrupted previous run as resumable failed tasks.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--demo-arg", action="append", default=[], help="Append one raw argument to the demo command. Repeat as needed.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())

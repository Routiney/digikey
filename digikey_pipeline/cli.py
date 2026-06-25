from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from .db import DEFAULT_DB_PATH, connect, init_db


DEFAULT_CATEGORY_CSV = Path("digikey/digikey_deepest_categories_local_new.csv")
TASK_TYPE_CATEGORY_PRODUCTS = "category_products"


@dataclass(frozen=True)
class CategoryRow:
    category_id: str
    level1_name: str
    level1_url: str
    level2_name: str
    level2_url: str
    level3_name: str
    level3_url: str
    full_path: str
    depth: int
    is_leaf: int
    product_count: int


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def parse_int(value: str | None, default: int = 0) -> int:
    text = clean_text(value)
    if not text:
        return default
    try:
        return int(text.replace(",", ""))
    except ValueError:
        return default


def parse_bool_int(value: str | None) -> int:
    return 1 if clean_text(value).lower() in {"1", "true", "yes", "y"} else 0


def category_id_from_url(url: str) -> str:
    parsed = urlparse(url)
    path = unquote(parsed.path).rstrip("/")
    match = re.search(r"/(\d+)$", path)
    if match:
        return match.group(1)
    normalized = re.sub(r"[^a-zA-Z0-9]+", "-", path).strip("-").lower()
    return normalized or clean_text(url)


def task_priority(product_count: int) -> int:
    if product_count <= 100:
        return 10
    if product_count <= 1000:
        return 30
    if product_count <= 10000:
        return 60
    return 90


def read_category_csv(path: Path) -> list[CategoryRow]:
    rows: list[CategoryRow] = []
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        for raw in reader:
            level3_url = clean_text(raw.get("level3_url"))
            if not level3_url:
                continue
            rows.append(
                CategoryRow(
                    category_id=category_id_from_url(level3_url),
                    level1_name=clean_text(raw.get("level1_name")),
                    level1_url=clean_text(raw.get("level1_url")),
                    level2_name=clean_text(raw.get("level2_name")),
                    level2_url=clean_text(raw.get("level2_url")),
                    level3_name=clean_text(raw.get("level3_name")),
                    level3_url=level3_url,
                    full_path=clean_text(raw.get("full_path")),
                    depth=parse_int(raw.get("depth"), default=3),
                    is_leaf=parse_bool_int(raw.get("is_leaf")),
                    product_count=parse_int(raw.get("product_count")),
                )
            )
    return rows


def import_categories(args: argparse.Namespace) -> int:
    if not args.input.is_file():
        raise SystemExit(f"Category CSV not found: {args.input}")

    categories = read_category_csv(args.input)
    if not categories:
        raise SystemExit(f"No category rows found in: {args.input}")

    connection = connect(args.db)
    init_db(connection)
    before = table_count(connection, "categories")

    with connection:
        for item in categories:
            connection.execute(
                """
                INSERT INTO categories (
                    category_id, level1_name, level1_url, level2_name, level2_url,
                    level3_name, level3_url, full_path, depth, is_leaf,
                    product_count, source_file
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(category_id) DO UPDATE SET
                    level1_name = excluded.level1_name,
                    level1_url = excluded.level1_url,
                    level2_name = excluded.level2_name,
                    level2_url = excluded.level2_url,
                    level3_name = excluded.level3_name,
                    level3_url = excluded.level3_url,
                    full_path = excluded.full_path,
                    depth = excluded.depth,
                    is_leaf = excluded.is_leaf,
                    product_count = excluded.product_count,
                    source_file = excluded.source_file,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    item.category_id,
                    item.level1_name,
                    item.level1_url,
                    item.level2_name,
                    item.level2_url,
                    item.level3_name,
                    item.level3_url,
                    item.full_path,
                    item.depth,
                    item.is_leaf,
                    item.product_count,
                    str(args.input),
                ),
            )

            if args.reset_tasks:
                connection.execute(
                    """
                    INSERT INTO crawl_tasks (
                        category_id, task_type, status, priority, estimated_product_count,
                        page_cursor, retry_count, last_error, locked_at, started_at, finished_at
                    )
                    VALUES (?, ?, 'pending', ?, ?, '', 0, '', NULL, NULL, NULL)
                    ON CONFLICT(category_id, task_type) DO UPDATE SET
                        status = 'pending',
                        priority = excluded.priority,
                        estimated_product_count = excluded.estimated_product_count,
                        page_cursor = '',
                        retry_count = 0,
                        last_error = '',
                        locked_at = NULL,
                        started_at = NULL,
                        finished_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        item.category_id,
                        TASK_TYPE_CATEGORY_PRODUCTS,
                        task_priority(item.product_count),
                        item.product_count,
                    ),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO crawl_tasks (
                        category_id, task_type, status, priority, estimated_product_count
                    )
                    VALUES (?, ?, 'pending', ?, ?)
                    ON CONFLICT(category_id, task_type) DO UPDATE SET
                        priority = excluded.priority,
                        estimated_product_count = excluded.estimated_product_count,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        item.category_id,
                        TASK_TYPE_CATEGORY_PRODUCTS,
                        task_priority(item.product_count),
                        item.product_count,
                    ),
                )

    after = table_count(connection, "categories")
    task_total = table_count(connection, "crawl_tasks")
    estimated = scalar_int(connection, "SELECT COALESCE(SUM(product_count), 0) FROM categories")
    connection.close()

    print(f"Imported category rows: {len(categories)}")
    print(f"Categories before/after: {before}/{after}")
    print(f"Crawl tasks total: {task_total}")
    print(f"Estimated products: {estimated:,}")
    print(f"Database: {args.db}")
    return 0


def table_count(connection: sqlite3.Connection, table_name: str) -> int:
    row = connection.execute(f"SELECT COUNT(*) AS count FROM {table_name}").fetchone()
    return int(row["count"])


def scalar_int(connection: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    row = connection.execute(sql, params).fetchone()
    return int(row[0] or 0)


def status(args: argparse.Namespace) -> int:
    connection = connect(args.db)
    init_db(connection)

    categories_total = table_count(connection, "categories")
    tasks_total = table_count(connection, "crawl_tasks")
    products_total = table_count(connection, "products")
    estimated_products = scalar_int(connection, "SELECT COALESCE(SUM(product_count), 0) FROM categories")

    print(f"Database: {args.db}")
    print(f"Categories: {categories_total}")
    print(f"Crawl tasks: {tasks_total}")
    print(f"Products stored: {products_total}")
    print(f"Estimated products: {estimated_products:,}")
    print("")
    print("Task status:")

    rows = connection.execute(
        """
        SELECT
            status,
            COUNT(*) AS task_count,
            COALESCE(SUM(estimated_product_count), 0) AS estimated_products
        FROM crawl_tasks
        GROUP BY status
        ORDER BY
            CASE status
                WHEN 'pending' THEN 1
                WHEN 'running' THEN 2
                WHEN 'failed' THEN 3
                WHEN 'blocked' THEN 4
                WHEN 'done' THEN 5
                ELSE 9
            END,
            status
        """
    ).fetchall()
    if not rows:
        print("  none")
    for row in rows:
        print(f"  {row['status']}: {row['task_count']} tasks, {int(row['estimated_products']):,} products")

    if args.top:
        print("")
        print(f"Top pending categories by product count ({args.top}):")
        top_rows = connection.execute(
            """
            SELECT
                c.category_id,
                c.full_path,
                c.level3_url,
                t.estimated_product_count
            FROM crawl_tasks t
            JOIN categories c ON c.category_id = t.category_id
            WHERE t.status = 'pending'
            ORDER BY t.estimated_product_count DESC, c.full_path
            LIMIT ?
            """,
            (args.top,),
        ).fetchall()
        if not top_rows:
            print("  none")
        for row in top_rows:
            print(f"  {row['estimated_product_count']:>8,}  [{row['category_id']}] {row['full_path']}")

    if args.json:
        summary = {
            "db": str(args.db),
            "categories": categories_total,
            "crawl_tasks": tasks_total,
            "products_stored": products_total,
            "estimated_products": estimated_products,
            "task_status": [
                {
                    "status": row["status"],
                    "task_count": row["task_count"],
                    "estimated_products": row["estimated_products"],
                }
                for row in rows
            ],
        }
        print("")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    connection.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Digi-Key crawl pipeline commands.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite database path.")

    subparsers = parser.add_subparsers(dest="command", required=True)

    import_parser = subparsers.add_parser("import-categories", help="Import leaf categories into SQLite tasks.")
    import_parser.add_argument("--input", type=Path, default=DEFAULT_CATEGORY_CSV, help="Leaf category CSV path.")
    import_parser.add_argument(
        "--reset-tasks",
        action="store_true",
        help="Reset existing category crawl tasks back to pending.",
    )
    import_parser.set_defaults(func=import_categories)

    status_parser = subparsers.add_parser("status", help="Show crawl task status.")
    status_parser.add_argument("--top", type=int, default=10, help="Show this many largest pending categories.")
    status_parser.add_argument("--json", action="store_true", help="Also print machine-readable JSON summary.")
    status_parser.set_defaults(func=status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


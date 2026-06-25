from __future__ import annotations

import argparse
import contextlib
import csv
import importlib.util
import json
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CATEGORY_CSV = ROOT / "digikey" / "digikey_deepest_categories_local_new.csv"
DEFAULT_DB = Path(__file__).resolve().parent / "workflow.sqlite3"
DEFAULT_OUTPUT_ROOT = Path(__file__).resolve().parent / "output"
DEFAULT_SKIP_LOG = Path(__file__).resolve().parent / "skipped_categories.csv"
DEFAULT_DEMO_SCRIPT = ROOT / "digikey_ruyipage_download_demo.py"
DEFAULT_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"

CATEGORY_METADATA_COLUMNS = [
    "\u6240\u5c5e\u4e00\u7ea7\u76ee\u5f55",
    "\u6240\u5c5e\u4e8c\u7ea7\u76ee\u5f55",
    "\u6240\u5c5e\u4e09\u7ea7\u76ee\u5f55",
    "\u6240\u5c5e\u76ee\u5f55\u8def\u5f84",
    "\u6240\u5c5e\u76ee\u5f55ID",
    "DigiKey\u76ee\u5f55ID",
]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS categories (
    category_id TEXT PRIMARY KEY,
    digikey_category_id TEXT NOT NULL DEFAULT '',
    source_index INTEGER NOT NULL DEFAULT 0,
    url TEXT NOT NULL,
    full_path TEXT NOT NULL,
    level1_name TEXT NOT NULL DEFAULT '',
    level2_name TEXT NOT NULL DEFAULT '',
    level3_name TEXT NOT NULL DEFAULT '',
    product_count INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tasks (
    category_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    output_dir TEXT NOT NULL DEFAULT '',
    progress_file TEXT NOT NULL DEFAULT '',
    csv_count INTEGER NOT NULL DEFAULT 0,
    row_count INTEGER NOT NULL DEFAULT 0,
    merge_status TEXT NOT NULL DEFAULT 'pending',
    merged_file TEXT NOT NULL DEFAULT '',
    merged_row_count INTEGER NOT NULL DEFAULT 0,
    merged_at TEXT,
    merge_error TEXT NOT NULL DEFAULT '',
    image_status TEXT NOT NULL DEFAULT 'pending',
    images_dir TEXT NOT NULL DEFAULT '',
    image_count INTEGER NOT NULL DEFAULT 0,
    image_at TEXT,
    image_error TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (category_id) REFERENCES categories(category_id) ON DELETE CASCADE
);
"""


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    ensure_schema_migrations(conn)
    conn.commit()


def ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    category_columns = {row["name"] for row in conn.execute("PRAGMA table_info(categories)")}
    if "source_index" not in category_columns:
        conn.execute("ALTER TABLE categories ADD COLUMN source_index INTEGER NOT NULL DEFAULT 0")
    if "digikey_category_id" not in category_columns:
        conn.execute("ALTER TABLE categories ADD COLUMN digikey_category_id TEXT NOT NULL DEFAULT ''")

    task_columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
    task_migrations = {
        "merge_status": "ALTER TABLE tasks ADD COLUMN merge_status TEXT NOT NULL DEFAULT 'pending'",
        "merged_file": "ALTER TABLE tasks ADD COLUMN merged_file TEXT NOT NULL DEFAULT ''",
        "merged_row_count": "ALTER TABLE tasks ADD COLUMN merged_row_count INTEGER NOT NULL DEFAULT 0",
        "merged_at": "ALTER TABLE tasks ADD COLUMN merged_at TEXT",
        "merge_error": "ALTER TABLE tasks ADD COLUMN merge_error TEXT NOT NULL DEFAULT ''",
        "image_status": "ALTER TABLE tasks ADD COLUMN image_status TEXT NOT NULL DEFAULT 'pending'",
        "images_dir": "ALTER TABLE tasks ADD COLUMN images_dir TEXT NOT NULL DEFAULT ''",
        "image_count": "ALTER TABLE tasks ADD COLUMN image_count INTEGER NOT NULL DEFAULT 0",
        "image_at": "ALTER TABLE tasks ADD COLUMN image_at TEXT",
        "image_error": "ALTER TABLE tasks ADD COLUMN image_error TEXT NOT NULL DEFAULT ''",
    }
    for column, sql in task_migrations.items():
        if column not in task_columns:
            conn.execute(sql)


def clean_text(value: str | None) -> str:
    return " ".join((value or "").replace("\xa0", " ").split())


def safe_path_part(value: str, fallback: str) -> str:
    text = clean_text(value) or fallback
    text = "".join("_" if ch in '<>:"/\\|?*\x00' else ch for ch in text)
    text = " ".join(text.split()).strip(" ._")
    return text[:120] or fallback


def safe_category_token(category_id: str) -> str:
    return safe_path_part(category_id, "category")


def download_token(task: sqlite3.Row) -> str:
    return safe_path_part(task["digikey_category_id"], "") or safe_category_token(task["category_id"])


def parse_int(value: str | None) -> int:
    try:
        return int(clean_text(value).replace(",", ""))
    except ValueError:
        return 0


def digikey_category_id_from_url(url: str) -> str:
    path = unquote(urlparse(url).path).rstrip("/")
    tail = path.rsplit("/", 1)[-1]
    return tail if tail.isdigit() else ""


def build_category_id(row: dict[str, str], duplicated_level3_names: set[str]) -> str:
    level3_name = clean_text(row.get("level3_name"))
    if level3_name and level3_name not in duplicated_level3_names:
        return level3_name
    digikey_id = digikey_category_id_from_url(clean_text(row.get("level3_url")))
    if level3_name and digikey_id:
        return f"{level3_name}__{digikey_id}"
    return clean_text(row.get("full_path")) or digikey_id or "unknown_category"


def import_categories(args: argparse.Namespace) -> int:
    if args.reset and args.db.exists():
        args.db.unlink()

    conn = connect(args.db)
    init_schema(conn)

    imported = 0
    with args.input.open("r", encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))

    level3_counts: dict[str, int] = {}
    for row in rows:
        level3_name = clean_text(row.get("level3_name"))
        if level3_name:
            level3_counts[level3_name] = level3_counts.get(level3_name, 0) + 1
    duplicated_level3_names = {name for name, count in level3_counts.items() if count > 1}

    with conn:
        for source_index, row in enumerate(rows, start=1):
            url = clean_text(row.get("level3_url"))
            if not url:
                continue
            category_id = build_category_id(row, duplicated_level3_names)
            digikey_category_id = digikey_category_id_from_url(url)
            product_count = parse_int(row.get("product_count"))
            if args.max_categories and imported >= args.max_categories:
                break
            conn.execute(
                """
                INSERT INTO categories (
                    category_id, digikey_category_id, source_index, url, full_path,
                    level1_name, level2_name, level3_name, product_count
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(category_id) DO UPDATE SET
                    digikey_category_id = excluded.digikey_category_id,
                    source_index = excluded.source_index,
                    url = excluded.url,
                    full_path = excluded.full_path,
                    level1_name = excluded.level1_name,
                    level2_name = excluded.level2_name,
                    level3_name = excluded.level3_name,
                    product_count = excluded.product_count
                """,
                (
                    category_id,
                    digikey_category_id,
                    source_index,
                    url,
                    clean_text(row.get("full_path")),
                    clean_text(row.get("level1_name")),
                    clean_text(row.get("level2_name")),
                    clean_text(row.get("level3_name")),
                    product_count,
                ),
            )
            conn.execute(
                """
                INSERT INTO tasks (category_id, status, updated_at)
                VALUES (?, 'pending', ?)
                ON CONFLICT(category_id) DO NOTHING
                """,
                (category_id, now_text()),
            )
            imported += 1

    print(f"Imported categories: {imported}")
    print(f"Database: {args.db}")
    return 0


def status(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    init_schema(conn)
    rows = conn.execute(
        """
        SELECT status, COUNT(*) AS task_count, COALESCE(SUM(c.product_count), 0) AS products
        FROM tasks t
        JOIN categories c ON c.category_id = t.category_id
        GROUP BY status
        ORDER BY status
        """
    ).fetchall()
    print(f"Database: {args.db}")
    if not rows:
        print("No tasks. Run init first.")
    for row in rows:
        print(f"{row['status']}: {row['task_count']} tasks, {int(row['products']):,} products")

    merge_rows = conn.execute(
        """
        SELECT merge_status, COUNT(*) AS task_count, COALESCE(SUM(merged_row_count), 0) AS rows
        FROM tasks
        GROUP BY merge_status
        ORDER BY merge_status
        """
    ).fetchall()
    if merge_rows:
        print("")
        print("Merge status:")
        for row in merge_rows:
            print(f"{row['merge_status']}: {row['task_count']} tasks, {int(row['rows']):,} merged rows")

    image_rows = conn.execute(
        """
        SELECT image_status, COUNT(*) AS task_count, COALESCE(SUM(image_count), 0) AS images
        FROM tasks
        GROUP BY image_status
        ORDER BY image_status
        """
    ).fetchall()
    if image_rows:
        print("")
        print("Image status:")
        for row in image_rows:
            print(f"{row['image_status']}: {row['task_count']} tasks, {int(row['images']):,} images")

    top = conn.execute(
        """
        SELECT c.category_id, c.product_count, c.full_path
        FROM tasks t
        JOIN categories c ON c.category_id = t.category_id
        WHERE t.status IN ('pending', 'failed')
        ORDER BY c.product_count ASC, c.category_id
        LIMIT ?
        """,
        (args.top,),
    ).fetchall()
    if top:
        print("")
        print("Next candidates:")
        for row in top:
            print(f"  {row['category_id']:>6}  {row['product_count']:>8,}  {row['full_path']}")
    return 0


def next_task(conn: sqlite3.Connection, args: argparse.Namespace, excluded: set[str] | None = None) -> sqlite3.Row | None:
    where = "t.status IN ('pending', 'failed')"
    params: list[object] = []
    if args.category_id:
        where = "t.category_id = ?"
        params.append(args.category_id)
    elif args.first_n_csv > 0:
        where += " AND c.source_index BETWEEN 1 AND ?"
        params.append(args.first_n_csv)

    if args.csv_order or args.first_n_csv > 0:
        order = "c.source_index ASC"
    elif args.largest_first:
        order = "c.product_count DESC"
    else:
        order = "c.product_count ASC"
    if excluded:
        placeholders = ", ".join("?" for _ in excluded)
        where += f" AND t.category_id NOT IN ({placeholders})"
        params.extend(sorted(excluded))
    row = conn.execute(
        f"""
        SELECT
            t.category_id,
            t.attempts,
            c.digikey_category_id,
            c.source_index,
            c.url,
            c.full_path,
            c.level1_name,
            c.level2_name,
            c.level3_name,
            c.product_count
        FROM tasks t
        JOIN categories c ON c.category_id = t.category_id
        WHERE {where}
        ORDER BY {order}, t.category_id
        LIMIT 1
        """,
        params,
    ).fetchone()
    return row


def claim_task(conn: sqlite3.Connection, category_id: str, output_dir: Path, progress_file: Path) -> None:
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET status = 'running',
                attempts = attempts + 1,
                last_error = '',
                output_dir = ?,
                progress_file = ?,
                started_at = COALESCE(started_at, ?),
                updated_at = ?
            WHERE category_id = ?
            """,
            (str(output_dir), str(progress_file), now_text(), now_text(), category_id),
        )


def recover_running_tasks(conn: sqlite3.Connection) -> int:
    now = now_text()
    with conn:
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'failed',
                last_error = 'Recovered stale running task from previous interrupted worker run',
                updated_at = ?
            WHERE status = 'running'
            """,
            (now,),
        )
    return cur.rowcount


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
            stream.flush()
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


def build_demo_argv(task: sqlite3.Row, args: argparse.Namespace, output_dir: Path, progress_file: Path) -> list[str]:
    argv = [
        "--url",
        task["url"],
        "--output-dir",
        str(output_dir),
        "--download-dir",
        str(output_dir / "downloads"),
        "--progress-file",
        str(progress_file),
        "--filename",
        f"category_{download_token(task)}" + "_{page:03d}.csv",
        "--close",
    ]
    if args.max_pages:
        argv.extend(["--max-pages", str(args.max_pages)])
    if args.session_download_limit is not None:
        argv.extend(["--session-download-limit", str(args.session_download_limit)])
    for item in args.demo_arg:
        argv.append(item)
    return argv


def build_demo_command(task: sqlite3.Row, args: argparse.Namespace, output_dir: Path, progress_file: Path) -> list[str]:
    python_path = args.python if args.python else DEFAULT_PYTHON
    return [str(python_path), "-u", str(args.demo_script), *build_demo_argv(task, args, output_dir, progress_file)]


def category_output_dir(task: sqlite3.Row, output_root: Path) -> Path:
    parts = [
        safe_path_part(part, "")
        for part in str(task["full_path"] or "").split(">")
        if safe_path_part(part, "")
    ]
    if len(parts) >= 2:
        return output_root.joinpath(*parts)

    fallback_parts = [
        safe_path_part(task["level1_name"], "未分类一级"),
        safe_path_part(task["level2_name"], ""),
        safe_path_part(task["level3_name"], f"category_{task['category_id']}"),
    ]
    return output_root.joinpath(*(part for part in fallback_parts if part))


def load_demo_module(script: Path):
    spec = importlib.util.spec_from_file_location("digikey_ruyipage_download_demo_workflow", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load demo script: {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    sys.path.insert(0, str(ROOT))
    try:
        spec.loader.exec_module(module)
    finally:
        try:
            sys.path.remove(str(ROOT))
        except ValueError:
            pass
    return module


def parse_demo_args(demo, script: Path, argv: list[str]) -> argparse.Namespace:
    old_argv = sys.argv[:]
    sys.argv = [str(script), *argv]
    try:
        return demo.parse_args()
    finally:
        sys.argv = old_argv


def patch_demo_block_detection(demo) -> None:
    original_is_block_page = demo.is_block_page

    def is_block_page(page) -> bool:
        try:
            if demo.has_product_table(page):
                return False
        except Exception:
            pass
        return original_is_block_page(page)

    demo.is_block_page = is_block_page


def run_demo_inline(task: sqlite3.Row, args: argparse.Namespace, output_dir: Path, progress_file: Path, log) -> int:
    argv = build_demo_argv(task, args, output_dir, progress_file)
    print("[inline] " + " ".join(quote_arg(part) for part in [str(args.demo_script), *argv]))
    log.write("[inline] " + " ".join(quote_arg(part) for part in [str(args.demo_script), *argv]) + "\n")
    log.flush()

    demo = load_demo_module(args.demo_script)
    patch_demo_block_detection(demo)
    demo_args = parse_demo_args(demo, args.demo_script, argv)
    started = time.perf_counter()
    try:
        with contextlib.redirect_stdout(Tee(sys.stdout, log)), contextlib.redirect_stderr(Tee(sys.stderr, log)):
            return_code = demo.run(demo_args)
    except SystemExit as exc:
        return_code = int(exc.code or 0) if isinstance(exc.code, int) else 1
    except Exception:
        traceback.print_exc(file=log)
        traceback.print_exc()
        return_code = 1
    elapsed = time.perf_counter() - started
    print(f"[timing] demo_elapsed_seconds={elapsed:.1f}")
    log.write(f"[timing] demo_elapsed_seconds={elapsed:.1f}\n")
    return return_code


def run_demo_subprocess(task: sqlite3.Row, args: argparse.Namespace, output_dir: Path, progress_file: Path, log) -> int:
    cmd = build_demo_command(task, args, output_dir, progress_file)
    print("[run] " + " ".join(quote_arg(part) for part in cmd))
    log.write("command: " + " ".join(quote_arg(part) for part in cmd) + "\n")
    log.flush()
    proc = subprocess.run(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    return proc.returncode


def run_demo(task: sqlite3.Row, args: argparse.Namespace, output_dir: Path, progress_file: Path) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / "worker.log"
    if args.dry_run:
        cmd = build_demo_command(task, args, output_dir, progress_file)
        print("[run:dry-run] " + " ".join(quote_arg(part) for part in cmd))
        return 0
    with log_path.open("a", encoding="utf-8") as log:
        log.write("\n\n=== run started " + now_text() + " ===\n")
        log.write(f"execution_mode: {args.execution_mode}\n")
        log.flush()
        started = time.perf_counter()
        if args.execution_mode == "inline":
            return_code = run_demo_inline(task, args, output_dir, progress_file, log)
        else:
            return_code = run_demo_subprocess(task, args, output_dir, progress_file, log)
        elapsed = time.perf_counter() - started
        log.write("=== run finished " + now_text() + f" rc={return_code} elapsed_seconds={elapsed:.1f} ===\n")
        print(f"[task-timing] category={task['category_id']} seconds={elapsed:.1f} rc={return_code}")
        return return_code


def quote_arg(value: object) -> str:
    text = str(value)
    if not text or any(ch.isspace() for ch in text):
        return '"' + text.replace('"', '\\"') + '"'
    return text


def csv_row_count(path: Path) -> int:
    encodings = ("utf-8-sig", "utf-8", "gb18030", "utf-16")
    for encoding in encodings:
        try:
            with path.open("r", encoding=encoding, newline="") as file:
                reader = csv.DictReader(file)
                return sum(1 for _ in reader)
        except Exception:
            continue
    return 0


def catalog_outputs(conn: sqlite3.Connection, category_id: str, output_dir: Path) -> tuple[int, int]:
    files = sorted(path for path in output_dir.glob("*.csv") if path.is_file())
    total_rows = 0
    for path in files:
        total_rows += csv_row_count(path)
    return len(files), total_rows


def shard_page_no(path: Path) -> int:
    match = re.search(r"_(\d{3,})\.csv$", path.name, flags=re.IGNORECASE)
    return int(match.group(1)) if match else 10**9


def shard_csv_files(output_dir: Path) -> list[Path]:
    files = [
        path
        for path in output_dir.glob("*.csv")
        if path.is_file() and not path.name.startswith("merged_")
    ]
    return sorted(files, key=lambda path: (shard_page_no(path), path.name))


def open_csv_reader(path: Path) -> tuple[object, csv.DictReader]:
    encodings = ("utf-8-sig", "utf-8", "gb18030", "utf-16")
    last_error: Exception | None = None
    for encoding in encodings:
        file = None
        try:
            file = path.open("r", encoding=encoding, newline="")
            sample = file.read(4096)
            file.seek(0)
            dialect = csv.Sniffer().sniff(sample) if sample else csv.excel
            reader = csv.DictReader(file, dialect=dialect)
            return file, reader
        except Exception as exc:
            last_error = exc
            if file is not None:
                file.close()  # type: ignore[name-defined]
    raise RuntimeError(f"Cannot read CSV: {path}") from last_error


def category_metadata_values(task: sqlite3.Row) -> dict[str, str]:
    return {
        "所属一级目录": task["level1_name"],
        "所属二级目录": task["level2_name"],
        "所属三级目录": task["level3_name"],
        "所属目录路径": task["full_path"],
        "所属目录ID": task["category_id"],
        "DigiKey目录ID": task["digikey_category_id"],
    }


def with_extra_columns(fieldnames: list[str], extra_columns: list[str]) -> list[str]:
    result = list(fieldnames)
    for column in extra_columns:
        if column not in result:
            result.append(column)
    return result


def merge_csv_shards(task: sqlite3.Row, output_dir: Path, merged_file: Path) -> tuple[int, int, list[Path]]:
    shards = shard_csv_files(output_dir)
    if not shards:
        raise RuntimeError(f"No shard CSV files found in {output_dir}")

    merged_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = merged_file.with_suffix(merged_file.suffix + ".tmp")
    row_count = 0
    fieldnames: list[str] | None = None
    metadata = category_metadata_values(task)

    with tmp_file.open("w", encoding="utf-8-sig", newline="") as output:
        writer: csv.DictWriter | None = None
        for shard in shards:
            file, reader = open_csv_reader(shard)
            try:
                if fieldnames is None:
                    fieldnames = with_extra_columns(list(reader.fieldnames or []), CATEGORY_METADATA_COLUMNS)
                    if not fieldnames:
                        raise RuntimeError(f"CSV has no header: {shard}")
                    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
                    writer.writeheader()
                elif with_extra_columns(list(reader.fieldnames or []), CATEGORY_METADATA_COLUMNS) != fieldnames:
                    print(f"[merge-warning] header differs; extra columns ignored file={shard}")

                assert writer is not None
                for row in reader:
                    row.update(metadata)
                    writer.writerow(row)
                    row_count += 1
            finally:
                file.close()

    tmp_file.replace(merged_file)
    return len(shards), row_count, shards


def finish_task(conn: sqlite3.Connection, category_id: str, status_value: str, error: str, csv_count: int, row_count: int) -> None:
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET status = ?,
                last_error = ?,
                csv_count = ?,
                row_count = ?,
                finished_at = CASE WHEN ? = 'done' THEN ? ELSE finished_at END,
                updated_at = ?
            WHERE category_id = ?
            """,
            (status_value, error[:2000], csv_count, row_count, status_value, now_text(), now_text(), category_id),
        )


def next_merge_task(conn: sqlite3.Connection, args: argparse.Namespace, excluded: set[str] | None = None) -> sqlite3.Row | None:
    where = "t.status = 'done' AND t.merge_status IN ('pending', 'failed')"
    params: list[object] = []
    if args.category_id:
        where += " AND t.category_id = ?"
        params.append(args.category_id)
    elif args.first_n_csv > 0:
        where += " AND c.source_index BETWEEN 1 AND ?"
        params.append(args.first_n_csv)
    if excluded:
        placeholders = ", ".join("?" for _ in excluded)
        where += f" AND t.category_id NOT IN ({placeholders})"
        params.extend(sorted(excluded))
    return conn.execute(
        f"""
        SELECT
            t.category_id,
            t.output_dir,
            t.csv_count,
            t.row_count,
            t.merged_file,
            c.digikey_category_id,
            c.source_index,
            c.full_path,
            c.level1_name,
            c.level2_name,
            c.level3_name,
            c.product_count
        FROM tasks t
        JOIN categories c ON c.category_id = t.category_id
        WHERE {where}
        ORDER BY c.source_index ASC, t.category_id
        LIMIT 1
        """,
        params,
    ).fetchone()


def recover_running_merges(conn: sqlite3.Connection) -> int:
    now = now_text()
    with conn:
        cur = conn.execute(
            """
            UPDATE tasks
            SET merge_status = 'failed',
                merge_error = 'Recovered stale running merge from previous interrupted merger run',
                updated_at = ?
            WHERE merge_status = 'running'
            """,
            (now,),
        )
    return cur.rowcount


def claim_merge(conn: sqlite3.Connection, category_id: str) -> None:
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET merge_status = 'running',
                merge_error = '',
                updated_at = ?
            WHERE category_id = ?
            """,
            (now_text(), category_id),
        )


def finish_merge(conn: sqlite3.Connection, category_id: str, merged_file: Path, row_count: int) -> None:
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET merge_status = 'done',
                merged_file = ?,
                merged_row_count = ?,
                merged_at = ?,
                merge_error = '',
                updated_at = ?
            WHERE category_id = ?
            """,
            (str(merged_file), row_count, now_text(), now_text(), category_id),
        )


def fail_merge(conn: sqlite3.Connection, category_id: str, error: str) -> None:
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET merge_status = 'failed',
                merge_error = ?,
                updated_at = ?
            WHERE category_id = ?
            """,
            (error[:2000], now_text(), category_id),
        )


def normalize_image_url(value: str) -> str:
    text = clean_text(value)
    if not text:
        return ""
    if ";" in text:
        text = clean_text(text.split(";", 1)[0])
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("http://") or text.startswith("https://"):
        return text
    return ""


def extension_from_url(url: str, content_type: str = "") -> str:
    path = urlparse(url).path.lower()
    suffix = Path(path).suffix
    if suffix and len(suffix) <= 8:
        return suffix
    content_type = content_type.lower()
    if "png" in content_type:
        return ".png"
    if "gif" in content_type:
        return ".gif"
    if "webp" in content_type:
        return ".webp"
    if "jpeg" in content_type or "jpg" in content_type:
        return ".jpg"
    return ".jpg"


def row_part_number(row: dict[str, str], part_columns: list[str]) -> str:
    for column in part_columns:
        value = clean_text(row.get(column))
        if value:
            return value
    return ""


def csv_input_files_for_images(task: sqlite3.Row, args: argparse.Namespace) -> list[Path]:
    if args.from_shards:
        return shard_csv_files(Path(task["output_dir"]))
    merged_file = Path(task["merged_file"])
    if merged_file.is_file():
        return [merged_file]
    return []


def iter_image_jobs(csv_files: list[Path], part_columns: list[str], image_column: str):
    seen: set[tuple[str, str]] = set()
    for csv_file in csv_files:
        file, reader = open_csv_reader(csv_file)
        try:
            if image_column not in (reader.fieldnames or []):
                raise RuntimeError(f"Image column not found in {csv_file}: {image_column}")
            for row in reader:
                part_number = row_part_number(row, part_columns)
                image_url = normalize_image_url(row.get(image_column, ""))
                if not part_number or not image_url:
                    continue
                key = (part_number, image_url)
                if key in seen:
                    continue
                seen.add(key)
                yield part_number, image_url
        finally:
            file.close()


def annotate_csv_image_paths(
    csv_file: Path,
    part_columns: list[str],
    image_column: str,
    output_column: str,
    saved_images: dict[tuple[str, str], str],
) -> int:
    file, reader = open_csv_reader(csv_file)
    tmp_file = csv_file.with_suffix(csv_file.suffix + ".tmp")
    updated = 0
    try:
        fieldnames = with_extra_columns(list(reader.fieldnames or []), [output_column])
        if image_column not in fieldnames:
            raise RuntimeError(f"Image column not found in {csv_file}: {image_column}")
        with tmp_file.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for row in reader:
                part_number = row_part_number(row, part_columns)
                image_url = normalize_image_url(row.get(image_column, ""))
                saved_path = saved_images.get((part_number, image_url))
                if saved_path:
                    row[output_column] = saved_path
                    updated += 1
                writer.writerow(row)
    finally:
        file.close()
    tmp_file.replace(csv_file)
    return updated


def download_image(url: str, target_without_ext: Path, timeout: float, overwrite: bool) -> Path:
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get("Content-Type", "")
        ext = extension_from_url(response.geturl(), content_type)
        target = target_without_ext.with_suffix(ext)
        if target.exists() and not overwrite:
            return target
        tmp = target.with_suffix(target.suffix + ".tmp")
        with tmp.open("wb") as file:
            while True:
                chunk = response.read(1024 * 128)
                if not chunk:
                    break
                file.write(chunk)
        tmp.replace(target)
        return target


def next_image_task(conn: sqlite3.Connection, args: argparse.Namespace, excluded: set[str] | None = None) -> sqlite3.Row | None:
    if args.from_shards:
        where = "t.status = 'done' AND t.image_status IN ('pending', 'failed')"
    else:
        where = "t.status = 'done' AND t.merge_status = 'done' AND t.merged_file != '' AND t.image_status IN ('pending', 'failed')"
    params: list[object] = []
    if args.category_id:
        where += " AND t.category_id = ?"
        params.append(args.category_id)
    elif args.first_n_csv > 0:
        where += " AND c.source_index BETWEEN 1 AND ?"
        params.append(args.first_n_csv)
    if excluded:
        placeholders = ", ".join("?" for _ in excluded)
        where += f" AND t.category_id NOT IN ({placeholders})"
        params.extend(sorted(excluded))
    return conn.execute(
        f"""
        SELECT
            t.category_id,
            t.output_dir,
            t.merged_file,
            c.digikey_category_id,
            c.source_index,
            c.full_path,
            c.product_count
        FROM tasks t
        JOIN categories c ON c.category_id = t.category_id
        WHERE {where}
        ORDER BY c.source_index ASC, t.category_id
        LIMIT 1
        """,
        params,
    ).fetchone()


def recover_running_images(conn: sqlite3.Connection) -> int:
    now = now_text()
    with conn:
        cur = conn.execute(
            """
            UPDATE tasks
            SET image_status = 'failed',
                image_error = 'Recovered stale running image task from previous interrupted image run',
                updated_at = ?
            WHERE image_status = 'running'
            """,
            (now,),
        )
    return cur.rowcount


def claim_images(conn: sqlite3.Connection, category_id: str, images_dir: Path) -> None:
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET image_status = 'running',
                images_dir = ?,
                image_error = '',
                updated_at = ?
            WHERE category_id = ?
            """,
            (str(images_dir), now_text(), category_id),
        )


def finish_images(conn: sqlite3.Connection, category_id: str, images_dir: Path, image_count: int, error: str = "") -> None:
    status_value = "done" if not error else "failed"
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET image_status = ?,
                images_dir = ?,
                image_count = ?,
                image_at = CASE WHEN ? = 'done' THEN ? ELSE image_at END,
                image_error = ?,
                updated_at = ?
            WHERE category_id = ?
            """,
            (status_value, str(images_dir), image_count, status_value, now_text(), error[:2000], now_text(), category_id),
        )


def append_skip_log(path: Path, task: sqlite3.Row, reason: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists()
    with path.open("a", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=("time", "category_id", "product_count", "full_path", "url", "reason"),
        )
        if not exists:
            writer.writeheader()
        writer.writerow(
            {
                "time": now_text(),
                "category_id": task["category_id"],
                "product_count": task["product_count"],
                "full_path": task["full_path"],
                "url": task["url"],
                "reason": reason,
            }
        )


def skip_task(conn: sqlite3.Connection, task: sqlite3.Row, args: argparse.Namespace, reason: str) -> None:
    category_id = task["category_id"]
    print(f"[skip] {category_id} products={task['product_count']:,} reason={reason}")
    finish_task(conn, category_id, "skipped_single_item", reason, 0, 0)
    append_skip_log(args.skip_log, task, reason)


def run_worker(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    init_schema(conn)
    if args.recover_running:
        recovered = recover_running_tasks(conn)
        if recovered:
            print(f"[recover-db] moved running tasks back to failed for resume: {recovered}")
    completed = 0
    processed = 0
    seen: set[str] = set()
    worker_started = time.perf_counter()
    while processed < args.limit:
        task = next_task(conn, args, seen)
        if not task:
            print("No pending task.")
            break

        category_id = task["category_id"]
        seen.add(category_id)
        task_started = time.perf_counter()
        if args.skip_product_count_le >= 0 and int(task["product_count"]) <= args.skip_product_count_le:
            reason = f"product_count <= {args.skip_product_count_le}; detail-like page layout not supported yet"
            if args.dry_run:
                print(f"[skip:dry-run] {category_id} products={task['product_count']:,} reason={reason}")
            else:
                skip_task(conn, task, args, reason=reason)
            processed += 1
            continue

        output_dir = category_output_dir(task, args.output_root)
        progress_file = output_dir / f"progress_{download_token(task)}.json"
        print(
            f"[task] index={task['source_index']} {category_id} "
            f"products={task['product_count']:,} path={task['full_path']}"
        )

        if args.dry_run:
            run_demo(task, args, output_dir, progress_file)
            processed += 1
            continue

        claim_task(conn, category_id, output_dir, progress_file)
        return_code = run_demo(task, args, output_dir, progress_file)
        csv_count, row_count = catalog_outputs(conn, category_id, output_dir)
        task_elapsed = time.perf_counter() - task_started

        if return_code == 0:
            finish_task(conn, category_id, "done", "", csv_count, row_count)
            completed += 1
            print(
                f"[task-done] {category_id} csv={csv_count} rows={row_count:,} "
                f"seconds={task_elapsed:.1f}"
            )
        else:
            finish_task(conn, category_id, "failed", f"demo exited with code {return_code}", csv_count, row_count)
            print(
                f"[task-failed] {category_id} rc={return_code} csv={csv_count} rows={row_count:,} "
                f"seconds={task_elapsed:.1f}"
            )
            if not args.continue_on_error:
                processed += 1
                break
        processed += 1

    worker_elapsed = time.perf_counter() - worker_started
    print(f"Worker completed tasks: {completed}")
    print(f"[worker-timing] processed={processed} completed={completed} seconds={worker_elapsed:.1f}")
    return 0


def run_merge_once(conn: sqlite3.Connection, args: argparse.Namespace) -> tuple[int, int]:
    processed = 0
    merged = 0
    seen: set[str] = set()
    limit = args.limit if args.limit > 0 else 10**9

    while processed < limit:
        task = next_merge_task(conn, args, seen)
        if not task:
            break

        category_id = task["category_id"]
        seen.add(category_id)
        output_dir = Path(task["output_dir"])
        merged_file = output_dir / f"merged_{download_token(task)}.csv"
        started = time.perf_counter()
        print(f"[merge] index={task['source_index']} {category_id} output={output_dir}")

        if args.dry_run:
            shards = shard_csv_files(output_dir)
            print(f"[merge:dry-run] shards={len(shards)} merged={merged_file}")
            processed += 1
            continue

        claim_merge(conn, category_id)
        try:
            shard_count, row_count, shards = merge_csv_shards(task, output_dir, merged_file)
            if args.delete_shards:
                for shard in shards:
                    shard.unlink()
            finish_merge(conn, category_id, merged_file, row_count)
            merged += 1
            elapsed = time.perf_counter() - started
            delete_text = " deleted_shards=true" if args.delete_shards else ""
            print(
                f"[merge-done] {category_id} shards={shard_count} "
                f"rows={row_count:,} seconds={elapsed:.1f}{delete_text}"
            )
        except Exception as exc:
            fail_merge(conn, category_id, repr(exc))
            print(f"[merge-failed] {category_id} error={exc!r}")
            if not args.continue_on_error:
                processed += 1
                break
        processed += 1

    return processed, merged


def merge_done(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    init_schema(conn)
    recovered = recover_running_merges(conn)
    if recovered:
        print(f"[recover-db] moved running merges back to failed: {recovered}")

    total_processed = 0
    total_merged = 0
    started = time.perf_counter()

    while True:
        processed, merged = run_merge_once(conn, args)
        total_processed += processed
        total_merged += merged
        if not args.watch:
            break
        if processed == 0:
            time.sleep(args.interval)

    elapsed = time.perf_counter() - started
    print(f"[merge-worker] processed={total_processed} merged={total_merged} seconds={elapsed:.1f}")
    return 0


def fetch_images_for_task(conn: sqlite3.Connection, task: sqlite3.Row, args: argparse.Namespace) -> tuple[int, str]:
    output_dir = Path(task["output_dir"])
    images_dir = output_dir / args.images_subdir
    images_dir.mkdir(parents=True, exist_ok=True)
    csv_files = csv_input_files_for_images(task, args)
    if not csv_files:
        raise RuntimeError("No CSV source files available for image download")

    part_columns = args.part_column or ["制造商零件编号", "DK 零件编号"]
    image_count = 0
    errors: list[str] = []
    saved_images: dict[tuple[str, str], str] = {}

    for part_number, image_url in iter_image_jobs(csv_files, part_columns, args.image_column):
        if args.max_images > 0 and image_count >= args.max_images:
            break
        target_without_ext = images_dir / safe_path_part(part_number, "part")
        if args.dry_run:
            print(f"[image:dry-run] {part_number} <- {image_url}")
            image_count += 1
            continue
        try:
            saved = download_image(image_url, target_without_ext, args.timeout, args.overwrite)
            saved_images[(part_number, image_url)] = str(saved.resolve())
            image_count += 1
            if args.verbose:
                print(f"[image] saved={saved.name}")
            if args.delay > 0:
                time.sleep(args.delay)
        except (OSError, URLError, TimeoutError, RuntimeError) as exc:
            message = f"{part_number}: {exc!r}"
            errors.append(message)
            print(f"[image-failed] {message}")
            if len(errors) >= args.max_errors:
                break

    error_text = "; ".join(errors)
    if not args.dry_run and not args.from_shards and saved_images:
        updated = annotate_csv_image_paths(
            Path(task["merged_file"]),
            part_columns,
            args.image_column,
            args.local_path_column,
            saved_images,
        )
        print(f"[image-csv] updated_local_paths={updated} file={task['merged_file']}")
    if not args.dry_run:
        finish_images(conn, task["category_id"], images_dir, image_count, error_text)
    return image_count, error_text


def run_fetch_images_once(conn: sqlite3.Connection, args: argparse.Namespace) -> tuple[int, int]:
    processed = 0
    completed = 0
    seen: set[str] = set()
    limit = args.limit if args.limit > 0 else 10**9

    while processed < limit:
        task = next_image_task(conn, args, seen)
        if not task:
            break
        category_id = task["category_id"]
        seen.add(category_id)
        images_dir = Path(task["output_dir"]) / args.images_subdir
        print(f"[image-task] index={task['source_index']} {category_id} images={images_dir}")

        if not args.dry_run:
            claim_images(conn, category_id, images_dir)

        started = time.perf_counter()
        try:
            image_count, error = fetch_images_for_task(conn, task, args)
            elapsed = time.perf_counter() - started
            if error:
                print(f"[image-task-failed] {category_id} images={image_count} seconds={elapsed:.1f}")
            else:
                completed += 1
                print(f"[image-task-done] {category_id} images={image_count} seconds={elapsed:.1f}")
        except Exception as exc:
            if not args.dry_run:
                finish_images(conn, category_id, images_dir, 0, repr(exc))
            print(f"[image-task-failed] {category_id} error={exc!r}")
            if not args.continue_on_error:
                processed += 1
                break
        processed += 1

    return processed, completed


def fetch_images(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    init_schema(conn)
    recovered = recover_running_images(conn)
    if recovered:
        print(f"[recover-db] moved running image tasks back to failed: {recovered}")

    total_processed = 0
    total_completed = 0
    started = time.perf_counter()
    while True:
        processed, completed = run_fetch_images_once(conn, args)
        total_processed += processed
        total_completed += completed
        if not args.watch:
            break
        if processed == 0:
            time.sleep(args.interval)

    elapsed = time.perf_counter() - started
    print(f"[image-worker] processed={total_processed} completed={total_completed} seconds={elapsed:.1f}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Minimal Digi-Key workflow test.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)

    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="Import category CSV into a local workflow DB.")
    init.add_argument("--input", type=Path, default=DEFAULT_CATEGORY_CSV)
    init.add_argument("--reset", action="store_true")
    init.add_argument("--max-categories", type=int, default=0)
    init.set_defaults(func=import_categories)

    stat = sub.add_parser("status", help="Show workflow status.")
    stat.add_argument("--top", type=int, default=10)
    stat.set_defaults(func=status)

    run = sub.add_parser("run-worker", help="Run one or more category download tasks through the frozen demo.")
    run.add_argument("--limit", type=int, default=1)
    run.add_argument("--category-id", default="")
    run.add_argument("--largest-first", action="store_true")
    run.add_argument("--csv-order", action="store_true", help="Pick pending tasks in the original category CSV order.")
    run.add_argument("--first-n-csv", type=int, default=0, help="Only pick tasks from the first N rows of the category CSV.")
    run.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    run.add_argument("--demo-script", type=Path, default=DEFAULT_DEMO_SCRIPT)
    run.add_argument("--python", type=Path, default=DEFAULT_PYTHON)
    run.add_argument("--execution-mode", choices=("inline", "subprocess"), default="inline")
    run.add_argument("--max-pages", type=int, default=0)
    run.add_argument("--session-download-limit", type=int, default=None)
    run.add_argument("--skip-product-count-le", type=int, default=1, help="Skip categories at or below this product count and record them. Use -1 to disable.")
    run.add_argument("--skip-log", type=Path, default=DEFAULT_SKIP_LOG)
    run.add_argument("--continue-on-error", action="store_true")
    run.add_argument("--recover-running", action=argparse.BooleanOptionalAction, default=True, help="Treat tasks left as running by an interrupted previous run as resumable failed tasks.")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--demo-arg", action="append", default=[], help="Append one raw argument to the demo command. Repeat as needed.")
    run.set_defaults(func=run_worker)

    merge = sub.add_parser("merge-done", help="Merge shard CSV files for completed category tasks.")
    merge.add_argument("--limit", type=int, default=0, help="Maximum completed tasks to merge. 0 means all currently available tasks.")
    merge.add_argument("--category-id", default="")
    merge.add_argument("--first-n-csv", type=int, default=0, help="Only merge done tasks from the first N rows of the category CSV.")
    merge.add_argument("--delete-shards", action="store_true", help="Delete shard CSV files after a successful merge.")
    merge.add_argument("--watch", action="store_true", help="Keep polling for newly completed download tasks.")
    merge.add_argument("--interval", type=float, default=30.0, help="Polling interval in seconds when --watch is enabled.")
    merge.add_argument("--continue-on-error", action="store_true")
    merge.add_argument("--dry-run", action="store_true")
    merge.set_defaults(func=merge_done)

    images = sub.add_parser("fetch-images", help="Download product images for completed category CSV files.")
    images.add_argument("--limit", type=int, default=0, help="Maximum completed tasks to process. 0 means all currently available tasks.")
    images.add_argument("--category-id", default="")
    images.add_argument("--first-n-csv", type=int, default=0, help="Only process tasks from the first N rows of the category CSV.")
    images.add_argument("--from-shards", action="store_true", help="Read shard CSV files directly instead of waiting for merge_status=done.")
    images.add_argument("--images-subdir", default="images")
    images.add_argument("--image-column", default="\u56fe\u7247")
    images.add_argument("--local-path-column", default="\u672c\u5730\u6587\u4ef6\u5730\u5740")
    images.add_argument("--part-column", action="append", default=[], help="Part-number column used as the filename. Repeat to define fallback order.")
    images.add_argument("--timeout", type=float, default=30.0)
    images.add_argument("--delay", type=float, default=0.05)
    images.add_argument("--max-errors", type=int, default=20)
    images.add_argument("--max-images", type=int, default=0, help="Per-task image cap for testing. 0 means no cap.")
    images.add_argument("--overwrite", action="store_true")
    images.add_argument("--watch", action="store_true")
    images.add_argument("--interval", type=float, default=30.0)
    images.add_argument("--continue-on-error", action="store_true")
    images.add_argument("--dry-run", action="store_true")
    images.add_argument("--verbose", action="store_true")
    images.set_defaults(func=fetch_images)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

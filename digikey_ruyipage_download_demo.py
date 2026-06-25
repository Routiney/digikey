import argparse
import base64
import csv
import hashlib
import json
import math
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import zlib

from ruyipage import FirefoxOptions, Firefox, Keys


DEFAULT_FIREFOX_PATH = Path(r"D:\loaddown\firefox-151.0a1.en-US.win64\firefox\firefox.exe")
DEFAULT_URL = "https://www.digikey.cn/zh/products/filter/%E6%9C%BA%E5%99%A8%E5%AE%89%E5%85%A8/%E6%9C%BA%E5%99%A8%E5%AE%89%E5%85%A8-%E9%85%8D%E4%BB%B6/1123"
DEFAULT_OUTPUT_DIR = Path("data/digikey_ruyipage_demo")
DEFAULT_PROFILE_DIR = Path("data/ruyipage_firefox_profile")


class RateLimitedError(RuntimeError):
    def __init__(self, status: int, url: str, retry_after: int | None = None):
        self.status = status
        self.url = url
        self.retry_after = retry_after
        super().__init__(f"CSV response returned status={status} url={sanitize_url(url)}")


class BrowserRestartRequested(RuntimeError):
    def __init__(self, reason: str, delay: int | float = 0):
        self.reason = reason
        self.delay = delay
        super().__init__(reason)


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def safe_filename(value: str) -> str:
    value = clean_text(value) or "digikey_table"
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    value = re.sub(r"_+", "_", value).strip(" ._")
    return value[:160] or "digikey_table"


def read_csv_summary(path: Path) -> tuple[int, list[str]]:
    encodings = ("utf-8-sig", "utf-8", "gb18030", "utf-16")
    last_error: Exception | None = None
    for encoding in encodings:
        try:
            with path.open("r", encoding=encoding, newline="") as file:
                sample = file.read(4096)
                file.seek(0)
                dialect = csv.Sniffer().sniff(sample) if sample else csv.excel
                reader = csv.DictReader(file, dialect=dialect)
                rows = sum(1 for _ in reader)
                return rows, reader.fieldnames or []
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"无法读取下载的 CSV: {path}") from last_error


def page_text(page) -> str:
    try:
        return clean_text(page.ele("css:body", timeout=3).text)
    except Exception:
        return ""


def is_block_page(page) -> bool:
    text = page_text(page).lower()
    return any(
        marker in text
        for marker in (
            "captcha",
            "access denied",
            "temporarily unavailable",
            "too many requests",
            "verify you are human",
            "checking your browser",
            "访问受限",
            "验证",
        )
    )


def has_product_table(page) -> bool:
    selectors = (
        'css:a[href*="/products/detail/"]',
        'css:a[href*="/zh/products/detail/"]',
        'css:a[href*="/en/products/detail/"]',
        "css:table",
    )
    for selector in selectors:
        try:
            if page.ele(selector, timeout=3):
                return True
        except Exception:
            pass
    return False


def wait_for_ready(page, manual_timeout: int) -> None:
    deadline = time.monotonic() + manual_timeout
    announced_block = False

    while time.monotonic() < deadline:
        try:
            page.wait_loading(timeout=2)
        except Exception:
            pass

        if has_product_table(page) and not is_block_page(page):
            return

        if is_block_page(page) and not announced_block:
            print("[block] 页面出现验证/拦截，请在 Firefox 中手动处理；脚本会继续等待。")
            announced_block = True

        time.sleep(0.5)

    raise RuntimeError(f"等待产品表格超时：{manual_timeout} 秒。")


def set_rows_per_page_100(page) -> bool:
    if set_rows_per_page_100_js(page):
        return True

    opened = False
    for locator in (
        'css:[data-testid="per-page-selector"] [role="button"]',
        'css:[data-testid="per-page-selector"]',
        'xpath://div[@role="button" and contains(normalize-space(), "1 -")]',
    ):
        try:
            picker = page.ele(locator, timeout=3)
            if picker:
                picker.click_self()
                opened = True
                break
        except Exception:
            pass

    if opened:
        time.sleep(0.2)
        for locator in (
            'css:li[role="option"]',
            'xpath://*[contains(@role, "option") and normalize-space()="100"]',
            'xpath://li[normalize-space()="100"]',
            'xpath://*[normalize-space()="100"]',
        ):
            try:
                if locator == 'css:li[role="option"]':
                    options = page.eles(locator, timeout=3)
                    option = next((item for item in options if clean_text(item.text) == "100"), None)
                else:
                    option = page.ele(locator, timeout=3)
                if not option:
                    continue
                option.click_self()
                page.wait_loading(timeout=8)
                time.sleep(0.2)
                return True
            except Exception:
                pass

    try:
        selects = page.eles("css:select", timeout=5)
    except Exception:
        selects = []

    for select in selects:
        try:
            option_text = "\n".join(option.text for option in select.eles("css:option", timeout=2))
        except Exception:
            option_text = ""

        if not re.search(r"\b100\b", option_text):
            continue

        for chooser in (
            lambda: select.select.by_value("100"),
            lambda: select.select.by_text("100"),
            lambda: select.select.by_text("100 / page"),
            lambda: select.select.by_text("100 每页"),
        ):
            try:
                chooser()
                page.wait_loading(timeout=8)
                time.sleep(0.2)
                return True
            except Exception:
                pass

    click_selectors = (
        "xpath://button[normalize-space()='100']",
        "xpath://a[normalize-space()='100']",
        "xpath://*[contains(@role,'option') and normalize-space()='100']",
        "xpath://button[contains(normalize-space(), '100')]",
        "xpath://a[contains(normalize-space(), '100')]",
    )
    for selector in click_selectors:
        try:
            element = page.ele(selector, timeout=3)
            if element:
                element.click_self()
                page.wait_loading(timeout=8)
                time.sleep(0.2)
                return True
        except Exception:
            pass

    return False


def page_range_size(page) -> int | None:
    start, end = parse_range_text(current_range_text(page))
    if start is None or end is None:
        return None
    return max(0, end - start + 1)


def is_rows_per_page_100(page) -> bool:
    size = page_range_size(page)
    if size == 100:
        return True
    try:
        text = clean_text(
            page.run_js(
                """
                const node = document.querySelector('[data-testid="per-page-selector"] [role="button"], [data-testid="per-page-selector"], select');
                return node ? (node.innerText || node.textContent || node.value || "") : "";
                """
            )
        )
        return bool(re.search(r"\b100\b", text))
    except Exception:
        return False


def click_rows_per_page_100_option_js(page) -> bool:
    try:
        return bool(
            page.run_js(
                """
                const click = (el) => {
                  if (!el) return false;
                  el.scrollIntoView({ block: "center", inline: "center" });
                  el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
                  el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
                  el.click();
                  return true;
                };
                const exact = (node) => (node.innerText || node.textContent || node.value || "").replace(/\\s+/g, " ").trim() === "100";
                const visible = (node) => {
                  const rect = node.getBoundingClientRect();
                  return rect.width > 0 && rect.height > 0;
                };
                const selectors = [
                  'li[role="option"]',
                  '[role="option"]',
                  'button',
                  'a',
                  'option'
                ];
                const candidates = selectors.flatMap((selector) => Array.from(document.querySelectorAll(selector)));
                const option = candidates.find((node) => exact(node) && (node.tagName === "OPTION" || visible(node)));
                if (!option) return false;
                if (option.tagName === "OPTION") {
                  const select = option.closest("select");
                  if (!select) return false;
                  select.value = option.value;
                  select.dispatchEvent(new Event("input", { bubbles: true }));
                  select.dispatchEvent(new Event("change", { bubbles: true }));
                  return true;
                }
                return click(option);
                """,
                as_expr=False,
            )
        )
    except Exception:
        return False


def set_rows_per_page_100_js(page) -> bool:
    if is_rows_per_page_100(page):
        return True

    opened = False
    try:
        opened = bool(
            page.run_js(
                """
                const click = (el) => {
                  if (!el) return false;
                  el.scrollIntoView({ block: "center", inline: "center" });
                  el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
                  el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
                  el.click();
                  return true;
                };
                const select = document.querySelector('[data-testid="per-page-selector"] select, select');
                if (select && Array.from(select.options || []).some((option) => option.value === "100" || option.textContent.trim() === "100")) {
                  const option = Array.from(select.options).find((item) => item.value === "100" || item.textContent.trim() === "100");
                  select.value = option.value;
                  select.dispatchEvent(new Event("input", { bubbles: true }));
                  select.dispatchEvent(new Event("change", { bubbles: true }));
                  return true;
                }
                const picker = document.querySelector('[data-testid="per-page-selector"] [role="button"], [data-testid="per-page-selector"], div[role="button"]');
                return click(picker);
                """,
                as_expr=False,
            )
        )
    except Exception:
        opened = False

    if not opened:
        return False

    if not wait_until_true(lambda: click_rows_per_page_100_option_js(page), 2.0, interval=0.08):
        return False

    try:
        page.wait_loading(timeout=8)
    except Exception:
        pass

    return wait_until_true(lambda: is_rows_per_page_100(page), 2.0, interval=0.1)


def visible_product_rows(page) -> int:
    try:
        return int(
            page.run_js(
                """
                return Array.from(document.querySelectorAll("tr"))
                  .filter((row) => row.querySelector('a[href*="/products/detail/"]')).length;
                """
            )
            or 0
        )
    except Exception:
        return 0


def product_count(page) -> int | None:
    try:
        value = page.run_js(
            """
            return (() => {
              const node = document.querySelector('[data-testid="static-product-count"]');
              const text = (node && (node.innerText || node.textContent) || "").replace(/[^0-9]/g, "");
              return text ? Number(text) : null;
            })();
            """
        )
        return int(value) if value is not None else None
    except Exception:
        return None


def current_range_text(page) -> str:
    try:
        return clean_text(
            page.run_js(
                """
                return (() => {
                  const node = document.querySelector('[data-testid="per-page-selector"] [role="button"], [data-testid="per-page-selector"]');
                  return node ? (node.innerText || node.textContent || "") : "";
                })();
                """
            )
        )
    except Exception:
        return ""


def parse_range_text(value: str) -> tuple[int | None, int | None]:
    match = re.search(r"(\d+)\s*[-–]\s*(\d+)", clean_text(value))
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def expected_page_count(total: int | None, per_page: int) -> int | None:
    if not total or per_page <= 0:
        return None
    return max(1, math.ceil(total / per_page))


def parse_range_text(value: str) -> tuple[int | None, int | None]:
    match = re.search(r"(\d+)\s*[-–—~至到]\s*(\d+)", clean_text(value))
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def build_target_path(
    output_dir: Path,
    filename: str,
    page_no: int,
    total_pages: int | None,
    label: str = "",
) -> Path:
    if "{page" in filename:
        rendered = filename.format(page=page_no, total_pages=total_pages or 0, label=label)
    elif "{label" in filename:
        rendered = filename.format(page=page_no, total_pages=total_pages or 0, label=label)
    elif total_pages and total_pages > 1:
        raw = Path(filename)
        suffix = raw.suffix or ".csv"
        rendered = f"{raw.stem}_page_{page_no:03d}{suffix}"
    else:
        rendered = filename

    target = output_dir / safe_filename(rendered)
    if target.suffix.lower() != ".csv":
        target = target.with_suffix(".csv")
    return target


def category_key(url: str) -> str:
    match = re.search(r"/(\d+)(?:[/?#]|$)", url)
    if match:
        return match.group(1)
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]


def default_progress_path(args: argparse.Namespace) -> Path:
    return args.output_dir / f"progress_{category_key(args.url)}.json"


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load_progress(args: argparse.Namespace) -> dict:
    path = args.progress_file or default_progress_path(args)
    args.progress_file = path
    if not args.resume or not path.exists():
        return {
            "url": args.url,
            "created_at": now_text(),
            "updated_at": now_text(),
            "completed": {},
            "failures": [],
        }

    try:
        progress = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        backup = path.with_suffix(path.suffix + f".broken_{int(time.time())}")
        shutil.move(str(path), str(backup))
        print(f"[resume] progress file is unreadable; moved to {backup}")
        return {
            "url": args.url,
            "created_at": now_text(),
            "updated_at": now_text(),
            "completed": {},
            "failures": [],
        }

    if progress.get("url") != args.url:
        print(f"[resume] progress URL mismatch; starting a new progress file at {path}")
        return {
            "url": args.url,
            "created_at": now_text(),
            "updated_at": now_text(),
            "completed": {},
            "failures": [],
        }

    progress.setdefault("completed", {})
    progress.setdefault("failures", [])
    print(f"[resume] loaded={path} completed={len(progress['completed'])}")
    return progress


def save_progress(progress: dict, path: Path) -> None:
    progress["updated_at"] = now_text()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def download_key(scope: str, page_no: int) -> str:
    return "first500" if scope == "first500" else f"page_{page_no:03d}"


def completed_download(progress: dict, key: str, target_path: Path) -> tuple[Path, int] | None:
    item = progress.get("completed", {}).get(key)
    if item:
        path = Path(item.get("path", target_path))
        if path.exists():
            return path, int(item.get("rows", 0) or 0)
        print(f"[resume] missing_completed_file key={key} path={path}")

    if target_path.exists():
        try:
            rows, _ = read_csv_summary(target_path)
            return target_path, rows
        except Exception:
            print(f"[resume] existing file is unreadable; redownloading key={key} path={target_path}")

    return None


def mark_download_completed(
    progress: dict,
    progress_path: Path,
    key: str,
    page_no: int,
    scope: str,
    path: Path,
    rows: int,
    range_text: str,
) -> None:
    progress.setdefault("completed", {})[key] = {
        "page": page_no,
        "scope": scope,
        "path": str(path),
        "rows": rows,
        "range": range_text,
        "completed_at": now_text(),
    }
    save_progress(progress, progress_path)


def record_failure(progress: dict, progress_path: Path, label: str, attempt: int, error: Exception) -> None:
    failures = progress.setdefault("failures", [])
    failures.append(
        {
            "label": label,
            "attempt": attempt,
            "error": repr(error),
            "time": now_text(),
        }
    )
    del failures[:-50]
    save_progress(progress, progress_path)


def current_page_url(page) -> str:
    try:
        return str(page.run_js("return location.href") or "")
    except Exception:
        pass
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:
        return ""


def save_page_checkpoint(
    progress: dict,
    progress_path: Path,
    page,
    page_no: int | None,
    reason: str,
) -> None:
    progress["current_page"] = {
        "reason": reason,
        "page": page_no,
        "url": current_page_url(page),
        "range": current_range_text(page),
        "saved_at": now_text(),
    }
    save_progress(progress, progress_path)
    print(
        "[resume] current_page "
        f"reason={reason} page={page_no} range={progress['current_page']['range']!r} "
        f"url={progress['current_page']['url']}"
    )


def save_session_checkpoint(progress: dict, progress_path: Path, page, page_no: int | None, reason: str) -> None:
    progress["session_checkpoint"] = {
        "reason": reason,
        "page": page_no,
        "url": current_page_url(page),
        "range": current_range_text(page),
        "saved_at": now_text(),
    }
    progress["current_page"] = dict(progress["session_checkpoint"])
    save_progress(progress, progress_path)
    print(
        "[session] checkpoint "
        f"reason={reason} page={page_no} range={progress['session_checkpoint']['range']!r} "
        f"url={progress['session_checkpoint']['url']}"
    )


def resume_checkpoint(progress: dict, args: argparse.Namespace) -> dict | None:
    if not args.resume:
        return None

    for key in ("current_page", "session_checkpoint"):
        checkpoint = progress.get(key)
        if not isinstance(checkpoint, dict):
            continue
        url = checkpoint.get("url")
        if url:
            return checkpoint
    return None


def collect_controls(page) -> list[dict]:
    try:
        return page.run_js(
            """
            return Array.from(document.querySelectorAll("button,a,select,label,input,[role='button'],[role='menuitem'],[role='option'],[role='radio']")).map((node, index) => {
              const rect = node.getBoundingClientRect();
              const optionText = node.tagName === "SELECT"
                ? Array.from(node.options || []).map((option) => `${option.text}|${option.value}`).join(" ; ")
                : "";
              return {
                index,
                tag: node.tagName.toLowerCase(),
                role: node.getAttribute("role") || "",
                text: (node.innerText || node.textContent || "").replace(/\\s+/g, " ").trim().slice(0, 160),
                aria: node.getAttribute("aria-label") || "",
                title: node.getAttribute("title") || "",
                id: node.id || "",
                className: node.className || "",
                href: node.href || "",
                optionText,
                visible: rect.width > 0 && rect.height > 0,
                rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
              };
            }).filter((item) => item.visible || /download|csv|下载|100|250|500|25|50|page|每页|当前可见|前 /i.test(`${item.text} ${item.aria} ${item.title} ${item.optionText}`));
            """
        ) or []
    except Exception as exc:
        return [{"error": str(exc)}]


def save_diagnostics(page, output_dir: Path, prefix: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        (output_dir / f"{prefix}.html").write_text(page.html, encoding="utf-8")
    except Exception:
        pass
    controls = collect_controls(page)
    (output_dir / f"{prefix}_controls.json").write_text(
        json.dumps(controls, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    interesting = [
        item
        for item in controls
        if re.search(
            r"download|csv|下载|100|250|500|25|50|page|每页|当前可见|前 ",
            " ".join(
                str(item.get(key, ""))
                for key in ("text", "aria", "title", "id", "className", "optionText")
            ),
            flags=re.I,
        )
    ]
    print(f"[diag] saved={output_dir / f'{prefix}.html'}")
    print(f"[diag] controls={output_dir / f'{prefix}_controls.json'}")
    for item in interesting[:30]:
        print(
            "[control] "
            f"#{item.get('index')} {item.get('tag')} role={item.get('role')} "
            f"text={item.get('text')!r} aria={item.get('aria')!r} title={item.get('title')!r} "
            f"options={item.get('optionText')!r}"
        )


def find_download_button(page):
    locators = (
        'xpath://button[normalize-space()="下载表格"]',
        'xpath://button[normalize-space()="Download Table"]',
        'xpath://button[contains(normalize-space(), "CSV")]',
        'css:[aria-label*="Download" i]',
        'css:[title*="Download" i]',
        'css:[aria-label*="下载"]',
        'css:[title*="下载"]',
        'xpath://button[contains(normalize-space(), "Download") or contains(normalize-space(), "CSV") or contains(normalize-space(), "下载")]',
        'xpath://a[contains(normalize-space(), "Download") or contains(normalize-space(), "CSV") or contains(normalize-space(), "下载")]',
    )
    for locator in locators:
        try:
            element = page.ele(locator, timeout=4)
            if element:
                return element
        except Exception:
            pass
    return None


def click_download_table(page) -> bool:
    return bool(
        page.run_js(
            """
            const click = (el) => {
              if (!el) return false;
              el.scrollIntoView({ block: "center", inline: "center" });
              el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
              el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
              el.click();
              return true;
            };
            const nodes = Array.from(document.querySelectorAll("button,a,[role='button']"));
            const button = nodes.find((node) => /^(下载表格|Download Table)$/i.test((node.innerText || node.textContent || "").trim()))
              || nodes.find((node) => /下载表格|Download Table|CSV/i.test([
                   node.innerText,
                   node.textContent,
                   node.getAttribute("aria-label"),
                   node.getAttribute("title"),
                 ].filter(Boolean).join(" ")));
            return click(button);
            """,
            as_expr=False,
        )
    )


def open_download_modal(page) -> bool:
    clicked = click_download_table(page)
    if clicked:
        return True

    button = find_download_button(page)
    if not button:
        return False
    button.click_self()
    return True


def select_download_scope(page, scope: str) -> bool:
    if scope == "current":
        pattern = "当前可见的结果|Current visible"
    elif scope == "first250":
        pattern = "前 250 条结果|First 250"
    elif scope == "first500":
        pattern = "前 500 条结果|First 500"
    else:
        raise ValueError(f"Unsupported download scope: {scope}")

    script = """
    const pattern = new RegExp(__PATTERN__, "i");
    const click = (el) => {
      if (!el) return false;
      el.scrollIntoView({ block: "center", inline: "center" });
      el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
      el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
      el.click();
      return true;
    };
    const candidates = Array.from(document.querySelectorAll("label"))
      .filter((node) => {
        const text = (node.innerText || node.textContent || "").replace(/\\s+/g, " ").trim();
        const rect = node.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && pattern.test(text);
      });
    const label = candidates[0];
    if (!label) return false;
    const input = label.querySelector('input[type="radio"], input');
    click(input || label);
    click(label);
    return input ? !!input.checked : true;
    """.replace("__PATTERN__", json.dumps(pattern, ensure_ascii=False))
    return bool(
        page.run_js(
            script,
            as_expr=False,
        )
    )


def click_download_confirm(page) -> bool:
    return bool(
        page.run_js(
            """
            const click = (el) => {
              if (!el) return false;
              el.scrollIntoView({ block: "center", inline: "center" });
              el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
              el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
              el.click();
              return true;
            };
            const candidates = Array.from(document.querySelectorAll("button,a,[role='button']"))
              .filter((node) => {
                const text = (node.innerText || node.textContent || "").replace(/\\s+/g, " ").trim();
                const rect = node.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0 && /^(下载|Download)$/i.test(text);
              });
            return click(candidates[candidates.length - 1]);
            """,
            as_expr=False,
        )
    )


def wait_until_true(action, timeout: int | float, interval: float = 0.12) -> bool:
    deadline = time.monotonic() + max(float(timeout), 0.1)
    while time.monotonic() < deadline:
        try:
            if action():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def try_js_download_interaction(page, args: argparse.Namespace, scope: str) -> tuple[bool, bool, bool]:
    clicked = click_download_table(page)
    if not clicked:
        return False, False, False

    selected = wait_until_true(
        lambda: select_download_scope(page, scope),
        args.download_modal_timeout,
        interval=0.1,
    )
    if not selected:
        return clicked, False, False

    confirmed = wait_until_true(
        lambda: click_download_confirm(page),
        args.download_modal_timeout,
        interval=0.1,
    )
    return clicked, selected, confirmed


def legacy_download_interaction(page, args: argparse.Namespace, scope: str) -> tuple[bool, bool, bool]:
    clicked = click_download_table(page)
    if not clicked:
        button = find_download_button(page)
        if not button:
            return False, False, False
        button.click_self()
        clicked = True

    if args.download_modal_delay > 0:
        time.sleep(args.download_modal_delay)

    selected = wait_until_true(
        lambda: select_download_scope(page, scope),
        args.download_modal_timeout,
        interval=0.15,
    )
    confirmed = wait_until_true(
        lambda: click_download_confirm(page),
        args.download_modal_timeout,
        interval=0.15,
    )
    return clicked, selected, confirmed


def perform_download_interaction(page, args: argparse.Namespace, scope: str) -> None:
    if args.download_click_mode in ("auto", "js"):
        clicked, selected, confirmed = try_js_download_interaction(page, args, scope)
        print(f"[download] js_clicked={clicked} scope_selected={selected} confirm_clicked={confirmed}")
        if clicked and selected and confirmed:
            return
        if args.download_click_mode == "js":
            raise RuntimeError("JS download interaction failed")

    clicked, selected, confirmed = legacy_download_interaction(page, args, scope)
    print(f"[download] legacy_clicked={clicked} scope_selected={selected} confirm_clicked={confirmed}")
    if not clicked:
        raise RuntimeError("download table button was not found")
    if not selected:
        raise RuntimeError(f"download scope could not be selected: {scope}")
    if not confirmed:
        raise RuntimeError("download confirm button could not be clicked")


def close_browser_popups(page) -> None:
    try:
        page.actions.press(Keys.ESCAPE).perform()
    except Exception:
        pass


def reset_interaction_focus(page) -> None:
    try:
        page.run_js(
            """
            if (document.activeElement && document.activeElement !== document.body) {
              document.activeElement.blur();
            }
            document.body && document.body.focus && document.body.focus();
            """,
            as_expr=False,
        )
    except Exception:
        pass


def wait_for_page_stable(page, args: argparse.Namespace, expected_page_no: int | None = None) -> None:
    deadline = time.monotonic() + args.stable_timeout
    last_state = None
    stable_since = None
    next_log = time.monotonic() + 5

    while time.monotonic() < deadline:
        try:
            wait_for_ready(page, min(8, args.stable_timeout))
        except Exception:
            pass

        range_text = current_range_text(page)
        rows = visible_product_rows(page)
        state = (range_text, rows)
        range_ok = True
        if expected_page_no and expected_page_no > 1:
            range_ok = page_matches_expected_range(page, args, expected_page_no)

        if rows > 0 and range_text and range_ok:
            if state == last_state:
                stable_since = stable_since or time.monotonic()
                if time.monotonic() - stable_since >= args.stable_quiet:
                    return
            else:
                last_state = state
                stable_since = time.monotonic()
        else:
            stable_since = None

        if time.monotonic() >= next_log:
            print(f"[wait] page_stable range={range_text!r} rows={rows} range_ok={range_ok}")
            next_log = time.monotonic() + 5
        time.sleep(0.25)

    print(f"[wait] page_stable timeout range={current_range_text(page)!r} rows={visible_product_rows(page)}")


def download_current_page(
    page,
    args: argparse.Namespace,
    page_no: int,
    total_pages: int | None,
    scope: str = "current",
) -> tuple[Path, int]:
    label = scope if scope != "current" else f"page_{page_no:03d}"
    target_path = build_target_path(args.output_dir, args.filename, page_no, total_pages, label=label)
    if args.download_mode == "listener":
        return download_current_page_via_listener(page, args, page_no, total_pages, scope, target_path)

    before = {path for path in args.download_dir.iterdir() if path.is_file()}

    wait_for_page_stable(page, args, page_no if scope == "current" else None)
    range_text = current_range_text(page)
    print(f"[download] page={page_no} scope={scope} range={range_text!r} target={target_path.name}")
    close_browser_popups(page)
    reset_interaction_focus(page)
    perform_download_interaction(page, args, scope)
    event = page.downloads.wait("browsingContext.downloadEnd", timeout=args.download_timeout)
    try:
        downloaded = wait_download_file(args.download_dir, before, args.download_timeout)
    except Exception:
        save_diagnostics(page, args.output_dir, f"download_failed_page_{page_no:03d}")
        raise

    saved = move_to_target(downloaded, target_path)
    rows, columns = read_csv_summary(saved)
    print(f"[download] event={event}")
    print(f"[download] saved={saved}")
    print(f"[csv] page={page_no} rows={rows} columns={len(columns)}")
    if columns:
        print("[csv] first_columns=" + ", ".join(columns[:8]))
    close_browser_popups(page)
    return saved, rows


def download_current_page_via_listener(
    page,
    args: argparse.Namespace,
    page_no: int,
    total_pages: int | None,
    scope: str,
    target_path: Path,
) -> tuple[Path, int]:
    wait_for_page_stable(page, args, page_no if scope == "current" else None)
    range_text = current_range_text(page)
    print(f"[download] page={page_no} scope={scope} mode=listener range={range_text!r} target={target_path.name}")
    close_browser_popups(page)
    reset_interaction_focus(page)

    try:
        page.listen.start("products-download", collect_response=True)
        page.listen.clear()
        perform_download_interaction(page, args, scope)

        packet = page.listen.wait(timeout=args.download_timeout)
        if not packet:
            raise RuntimeError(f"waiting for CSV response timed out: {args.download_timeout} seconds")
        if packet.status != 200:
            if packet.status == 429:
                raise RateLimitedError(packet.status, packet.url, retry_after_from_headers(packet.headers))
            raise RuntimeError(f"CSV response returned status={packet.status} url={sanitize_url(packet.url)}")

        text = packet.text
        if not text:
            raise RuntimeError(f"CSV response body is empty url={sanitize_url(packet.url)}")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(text, encoding="utf-8-sig")
        saved = target_path
    except Exception:
        save_diagnostics(page, args.output_dir, f"download_failed_page_{page_no:03d}")
        raise
    finally:
        try:
            page.listen.stop()
        except Exception:
            pass
        close_browser_popups(page)

    rows, columns = read_csv_summary(saved)
    print(f"[download] captured_url={sanitize_url(packet.url)}")
    print(f"[download] saved={saved}")
    print(f"[csv] page={page_no} rows={rows} columns={len(columns)}")
    if columns:
        print("[csv] first_columns=" + ", ".join(columns[:8]))
    return saved, rows


def retry_after_from_headers(headers: dict | None) -> int | None:
    if not headers:
        return None
    value = headers.get("retry-after") or headers.get("Retry-After")
    if not value:
        return None
    value = str(value).strip()
    if value.isdigit():
        return int(value)
    return None


def packet_summary(packet) -> dict:
    headers = getattr(packet, "headers", {}) or {}
    content_type = headers.get("content-type", "")
    content_disposition = headers.get("content-disposition", "")
    url = getattr(packet, "url", "")
    return {
        "url": sanitize_url(url),
        "query_keys": query_keys(url),
        "method": getattr(packet, "method", ""),
        "status": getattr(packet, "status", 0),
        "event_type": getattr(packet, "event_type", ""),
        "content_type": content_type,
        "content_disposition": sanitize_header_hint(content_disposition),
        "request_id": getattr(packet, "request_id", ""),
        "interesting": is_interesting_packet(url, content_type, content_disposition),
    }


def sanitize_url(url: str) -> str:
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        query = urlencode([(key, "<value>") for key, _ in parse_qsl(parts.query, keep_blank_values=True)])
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    except Exception:
        return re.sub(r"([?&][^=&#]+)=([^&#]*)", r"\1=<value>", url)


def query_keys(url: str) -> list[str]:
    try:
        return sorted({key for key, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)})
    except Exception:
        return []


def query_value_hints(url: str) -> dict:
    hints = {}
    try:
        pairs = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    except Exception:
        return hints

    for key, value in pairs:
        hint = {
            "length": len(value),
            "looks_base64": bool(re.fullmatch(r"[A-Za-z0-9_\-+/=]+", value or "")),
        }
        decoded = decode_structured_value(value)
        if decoded:
            hint.update(decoded)
        hints[key] = hint
    return hints


def decode_structured_value(value: str) -> dict | None:
    if not value:
        return None

    candidates: list[bytes] = []
    for raw in (value, value + "=" * (-len(value) % 4)):
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                candidates.append(decoder(raw))
            except Exception:
                pass

    for data in candidates:
        for payload in (data, decompress_bytes(data)):
            if not payload:
                continue
            text = payload.decode("utf-8", errors="ignore").strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except Exception:
                if re.search(r"[{\\[]|page|sort|filter|keyword|category", text, flags=re.I):
                    return {
                        "decoded_kind": "text",
                        "decoded_length": len(text),
                        "decoded_preview": re.sub(r'"[^"]{16,}"', '"<value>"', text[:240]),
                    }
                continue

            if isinstance(parsed, dict):
                return {
                    "decoded_kind": "json_object",
                    "decoded_keys": sorted(str(key) for key in parsed.keys())[:50],
                }
            if isinstance(parsed, list):
                return {
                    "decoded_kind": "json_array",
                    "decoded_length": len(parsed),
                }
    return None


def decompress_bytes(data: bytes) -> bytes | None:
    for args in ({}, {"wbits": zlib.MAX_WBITS | 16}, {"wbits": -zlib.MAX_WBITS}):
        try:
            return zlib.decompress(data, **args)
        except Exception:
            pass
    return None


def sanitize_header_hint(value: str) -> str:
    if not value:
        return ""
    filename = re.search(r'filename\*?=([^;]+)', value, flags=re.I)
    if filename:
        return f"filename={filename.group(1)[:120]}"
    return value.split(";", 1)[0][:120]


def is_interesting_packet(url: str, content_type: str, content_disposition: str) -> bool:
    text = f"{url} {content_type} {content_disposition}".lower()
    return any(
        token in text
        for token in (
            "csv",
            "download",
            "export",
            "api",
            "filter",
            "product",
            "search",
            "application/json",
            "text/csv",
            "octet-stream",
            "content-disposition",
        )
    )


def probe_download_api(page, args: argparse.Namespace, scope: str) -> None:
    probe_dir = args.output_dir / "probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    page.listen.start(True, collect_response=False)
    page.listen.clear()
    try:
        saved, rows = download_current_page(page, args, 1, None, scope=scope)
        time.sleep(args.probe_wait)
        packets = page.listen.steps
    finally:
        try:
            page.listen.stop()
        except Exception:
            pass

    summaries = [packet_summary(packet) for packet in packets]
    interesting = [item for item in summaries if item["interesting"]]
    csv_packet = next(
        (
            packet
            for packet in packets
            if "products-download" in getattr(packet, "url", "")
            and "text/csv" in ((getattr(packet, "headers", {}) or {}).get("content-type", ""))
        ),
        None,
    )
    replay = None
    if csv_packet:
        replay = replay_csv_fetch(page, csv_packet.url, probe_dir)

    report = {
        "url": args.url,
        "scope": scope,
        "downloaded_file": str(saved),
        "downloaded_rows": rows,
        "packet_count": len(summaries),
        "interesting_count": len(interesting),
        "csv_api": {
            "found": bool(csv_packet),
            "url": sanitize_url(csv_packet.url) if csv_packet else "",
            "query_keys": query_keys(csv_packet.url) if csv_packet else [],
            "query_value_hints": query_value_hints(csv_packet.url) if csv_packet else {},
            "replay": replay,
        },
        "download_events": [
            {
                "method": event.method,
                "status": event.status,
                "url": sanitize_url(event.url or ""),
                "suggested_filename": event.suggested_filename,
            }
            for event in page.downloads.events
        ],
        "interesting_packets": interesting,
        "all_packets": summaries,
    }

    output_path = probe_dir / f"download_probe_{int(time.time())}.json"
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[probe] packets={len(summaries)} interesting={len(interesting)} report={output_path}")
    for item in interesting[:20]:
        print(
            "[probe] "
            f"{item['status']} {item['method']} {item['content_type']!r} "
            f"{item['url']}"
        )


def replay_csv_fetch(page, url: str, probe_dir: Path) -> dict:
    attempts = [
        ("plain", {}),
        ("locale_headers", {"site": "CN", "lang": "zh", "x-currency": "CNY"}),
    ]
    results = []
    for label, headers in attempts:
        result = replay_csv_fetch_once(page, url, headers)
        result["label"] = label
        results.append(result)
        if result.get("ok") and "csv" in (result.get("content_type") or ""):
            text = result.pop("text", "")
            replay_path = probe_dir / f"replay_{label}_{int(time.time())}.csv"
            replay_path.write_text(text, encoding="utf-8-sig")
            rows, columns = read_csv_summary(replay_path)
            result.update(
                {
                    "rows": rows,
                    "columns": len(columns),
                    "saved_file": str(replay_path),
                }
            )
            return {"ok": True, "successful_attempt": result, "attempts": results}
        result.pop("text", None)

    return {"ok": False, "attempts": results}


def replay_csv_fetch_once(page, url: str, headers: dict) -> dict:
    try:
        result = page.run_js(
            """
            return fetch(arguments[0], {
              credentials: "include",
              headers: arguments[1],
            }).then(async (response) => ({
              ok: response.ok,
              status: response.status,
              contentType: response.headers.get("content-type") || "",
              text: await response.text(),
            }));
            """,
            url,
            headers,
            timeout=30,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    return {
        "ok": bool(result.get("ok")) if isinstance(result, dict) else False,
        "status": result.get("status") if isinstance(result, dict) else None,
        "content_type": result.get("contentType") if isinstance(result, dict) else "",
        "text": result.get("text", "") if isinstance(result, dict) else "",
    }


def has_next_page(page) -> bool:
    try:
        return bool(
            page.run_js(
                """
                return (() => {
                  const btn = document.querySelector('[data-testid="btn-next-page"]');
                  if (!btn) return false;
                  const disabled = btn.disabled
                    || btn.getAttribute("aria-disabled") === "true"
                    || btn.className.includes("disabled")
                    || btn.className.includes("Mui-disabled");
                  return !disabled;
                })();
                """
            )
        )
    except Exception:
        return False


def click_next_page(page) -> bool:
    return bool(
        page.run_js(
            """
            const click = (el) => {
              if (!el) return false;
              el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
              el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
              el.click();
              return true;
            };
            const btn = document.querySelector('[data-testid="btn-next-page"]')
              || Array.from(document.querySelectorAll('button,a,[role="button"]')).find((node) => {
                const text = (node.innerText || node.textContent || "").replace(/\\s+/g, " ").trim();
                const aria = node.getAttribute("aria-label") || "";
                const rect = node.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0 && /next|下一页|后页|›|»|〉/i.test(`${text} ${aria}`);
              });
            if (!btn) return false;
            const disabled = btn.disabled
              || btn.getAttribute("aria-disabled") === "true"
              || String(btn.className || "").includes("disabled")
              || String(btn.className || "").includes("Mui-disabled");
            return disabled ? false : click(btn);
            """,
            as_expr=False,
        )
    )


def go_to_next_page(page, manual_timeout: int) -> bool:
    if not has_next_page(page):
        return False

    previous_range = current_range_text(page)
    reset_interaction_focus(page)
    if not click_next_page(page):
        return False

    deadline = time.monotonic() + manual_timeout
    next_log = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            page.wait_loading(timeout=1)
        except Exception:
            pass
        try:
            wait_for_ready(page, min(8, manual_timeout))
        except Exception:
            pass
        current_range = current_range_text(page)
        if current_range != previous_range:
            print(f"[page] range_changed {previous_range!r} -> {current_range!r}")
            return True
        if time.monotonic() >= next_log:
            print(f"[page] waiting_next current={current_range!r}")
            next_log = time.monotonic() + 5
        time.sleep(0.25)
    return current_range_text(page) != previous_range


def wait_range_changed(page, previous_range: str, manual_timeout: int) -> bool:
    deadline = time.monotonic() + manual_timeout
    next_log = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            page.wait_loading(timeout=1)
        except Exception:
            pass
        try:
            wait_for_ready(page, min(8, manual_timeout))
        except Exception:
            pass
        current_range = current_range_text(page)
        if current_range != previous_range:
            print(f"[page] range_changed {previous_range!r} -> {current_range!r}")
            return True
        if time.monotonic() >= next_log:
            print(f"[page] waiting_range_change current={current_range!r}")
            next_log = time.monotonic() + 5
        time.sleep(0.25)
    return current_range_text(page) != previous_range


def click_page_number(page, page_no: int) -> bool:
    return bool(
        page.run_js(
            """
            const target = String(arguments[0]);
            const click = (el) => {
              if (!el) return false;
              el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
              el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
              el.click();
              return true;
            };
            const nodes = Array.from(document.querySelectorAll('button,a,[role="button"]'));
            const button = nodes.find((node) => {
              const text = (node.innerText || node.textContent || "").replace(/\\s+/g, " ").trim();
              const value = node.getAttribute("value") || "";
              const testid = node.getAttribute("data-testid") || "";
              const rect = node.getBoundingClientRect();
              return rect.width > 0 && rect.height > 0
                && (text === target || value === target || testid === `btn-page-${target}`);
            });
            return click(button);
            """,
            page_no,
            as_expr=False,
        )
    )


def go_to_page(page, page_no: int, manual_timeout: int) -> bool:
    previous_range = current_range_text(page)
    timeout = min(manual_timeout, 12)
    reset_interaction_focus(page)
    try:
        if click_page_number(page, page_no):
            return wait_range_changed(page, previous_range, timeout)
    except Exception:
        pass

    locators = (
        f'css:[data-testid="btn-page-{page_no}"]',
        f'xpath://button[@value="{page_no}"]',
        f'xpath://button[normalize-space()="{page_no}"]',
    )

    for locator in locators:
        try:
            button = page.ele(locator, timeout=3)
            if not button:
                continue
            button.click_self()
            return wait_range_changed(page, previous_range, timeout)
        except Exception:
            pass

    return False


def go_to_first_remaining_page(page, manual_timeout: int) -> int | None:
    step_timeout = min(manual_timeout, 20)
    print("[page] jumping_to=5")
    if go_to_page(page, 5, step_timeout):
        time.sleep(1)
        print("[page] moving_next from=5")
        if go_to_next_page(page, step_timeout):
            return 6
        return None

    print("[page] jump_to=5 did not change range quickly; trying 3 -> 5 -> next")
    if go_to_page(page, 3, step_timeout):
        time.sleep(1)
        if go_to_page(page, 5, step_timeout):
            time.sleep(1)
            print("[page] moving_next from=5")
            if go_to_next_page(page, step_timeout):
                return 6

    print("[page] numeric jump fallback failed; falling back to next-page clicks")
    page_no = 1
    while page_no < 6:
        if not has_next_page(page):
            return None
        print(f"[page] moving_next from={page_no}")
        if not go_to_next_page(page, step_timeout):
            print("[page] next page click did not change the result range; stopping")
            return None
        page_no += 1
    return 6


def require_page_no(value: int | None, label: str) -> int:
    if not value:
        raise RuntimeError(f"failed to navigate to {label}")
    return value


def prepare_category_page(page, args: argparse.Namespace) -> None:
    wait_for_ready(page, args.manual_timeout)
    if args.rows_per_page == 100:
        changed = set_rows_per_page_100(page)
        print(f"[page-size] set_to_100={changed}")
        wait_for_ready(page, args.manual_timeout)
    else:
        print("[page-size] skipped, this demo only handles 100 rows per page")


def reload_category_page(page, args: argparse.Namespace) -> None:
    print("[recover] reloading category page")
    page.get(args.url, wait="complete", timeout=args.page_load_timeout)
    prepare_category_page(page, args)


def refresh_current_page(page, args: argparse.Namespace) -> None:
    print(f"[recover] refreshing current page range={current_range_text(page)!r}")
    close_browser_popups(page)
    try:
        page.refresh()
    except Exception as exc:
        print(f"[recover] api refresh failed; trying F5 error={exc!r}")
        page.actions.press(Keys.F5).perform()
    wait_for_ready(page, args.recovery_timeout)
    close_browser_popups(page)
    print(f"[recover] refreshed range={current_range_text(page)!r}")


def page_matches_expected_range(page, args: argparse.Namespace, page_no: int | None) -> bool:
    if not page_no or page_no <= 1:
        return True

    start, end = parse_range_text(current_range_text(page))
    if start is None:
        return False

    expected_start = (page_no - 1) * args.rows_per_page + 1
    expected_end = page_no * args.rows_per_page
    return start == expected_start and (end is None or end <= expected_end)


def navigate_to_page(page, args: argparse.Namespace, target_page: int | None) -> bool:
    if not target_page or target_page <= 1:
        return True

    print(f"[recover] navigating_to_page={target_page}")
    if target_page <= 5:
        return go_to_page(page, target_page, args.recovery_timeout)

    current = 1
    if go_to_page(page, 5, args.recovery_timeout):
        current = 5
    elif go_to_page(page, 3, args.recovery_timeout):
        current = 3
        if target_page >= 5 and go_to_page(page, 5, args.recovery_timeout):
            current = 5

    while current < target_page:
        if not has_next_page(page):
            return False
        print(f"[recover] moving_next from={current}")
        if not go_to_next_page(page, args.recovery_timeout):
            return False
        current += 1
        time.sleep(args.page_delay)
    return True


def recover_to_download_page(page, args: argparse.Namespace, page_no: int | None, scope: str) -> None:
    try:
        refresh_current_page(page, args)
        if scope != "current" or page_matches_expected_range(page, args, page_no):
            return
        print(
            "[recover] refreshed page range mismatch; "
            f"expected_page={page_no} current_range={current_range_text(page)!r}"
        )
    except Exception as exc:
        print(f"[recover] current refresh failed; falling back to category reload error={exc!r}")

    reload_category_page(page, args)
    if scope == "current":
        if not navigate_to_page(page, args, page_no):
            raise RuntimeError(f"failed to recover to page {page_no}")
    elif scope == "first500":
        return
    else:
        if not navigate_to_page(page, args, page_no):
            raise RuntimeError(f"failed to recover to page {page_no}")


def retry_action(
    label: str,
    args: argparse.Namespace,
    progress: dict,
    page,
    action,
    recover=None,
):
    last_error = None
    for attempt in range(1, args.max_retries + 1):
        try:
            if attempt > 1:
                print(f"[retry] label={label} attempt={attempt}/{args.max_retries}")
            return action()
        except Exception as exc:
            last_error = exc
            is_rate_limit = isinstance(exc, RateLimitedError)
            print(f"[retry] failed label={label} attempt={attempt}/{args.max_retries} error={exc!r}")
            record_failure(progress, args.progress_file, label, attempt, exc)
            if not is_rate_limit:
                try:
                    save_diagnostics(page, args.output_dir, f"retry_{safe_filename(label)}_{attempt}")
                except Exception:
                    pass
            else:
                retry_after = getattr(exc, "retry_after", None)
                delay = max(float(retry_after or 0), float(args.rate_limit_restart_delay))
                save_page_checkpoint(
                    progress,
                    args.progress_file,
                    page,
                    range_page_no(page, args),
                    reason="rate_limit_429",
                )
                print(f"[rate-limit] 429 received; restarting browser before retrying {label}")
                raise BrowserRestartRequested(f"rate_limit_429:{label}", delay=delay) from exc

            if attempt >= args.max_retries:
                break

            time.sleep(args.retry_delay * attempt)

            if recover:
                try:
                    recover()
                except Exception as recover_exc:
                    print(f"[recover] failed label={label} error={recover_exc!r}")
                    last_error = recover_exc

    raise RuntimeError(f"action failed after {args.max_retries} retries: {label}") from last_error


def sleep_with_progress(seconds: int | float, prefix: str = "[sleep]") -> None:
    end_time = time.monotonic() + seconds
    next_log = time.monotonic()
    while True:
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            return
        if time.monotonic() >= next_log:
            print(f"{prefix} remaining={int(remaining)}s")
            next_log = time.monotonic() + 30
        time.sleep(min(remaining, 1))


def download_with_resume(
    page,
    args: argparse.Namespace,
    progress: dict,
    page_no: int,
    total_pages: int | None,
    scope: str,
) -> tuple[Path, int, bool]:
    key = download_key(scope, page_no)
    target_path = build_target_path(
        args.output_dir,
        args.filename,
        page_no,
        total_pages,
        label=scope if scope != "current" else f"page_{page_no:03d}",
    )
    completed = completed_download(progress, key, target_path)
    if completed:
        path, rows = completed
        print(f"[resume] skip key={key} rows={rows} path={path}")
        mark_download_completed(
            progress,
            args.progress_file,
            key,
            page_no,
            scope,
            path,
            rows,
            current_range_text(page),
        )
        return path, rows, True

    def action():
        saved, rows = download_current_page(page, args, page_no, total_pages, scope=scope)
        mark_download_completed(
            progress,
            args.progress_file,
            key,
            page_no,
            scope,
            saved,
            rows,
            current_range_text(page),
        )
        if args.download_cooldown > 0:
            print(f"[cooldown] after_download={args.download_cooldown}s")
            time.sleep(args.download_cooldown)
        return saved, rows, False

    def recover():
        recover_to_download_page(page, args, page_no, scope)
        save_page_checkpoint(progress, args.progress_file, page, page_no, reason="recover")

    return retry_action(f"download_{key}", args, progress, page, action, recover=recover)


def remaining_pages_completed(progress: dict, args: argparse.Namespace, total_pages: int | None) -> bool:
    if not total_pages or total_pages < 6:
        return True

    for page_no in range(6, total_pages + 1):
        target_path = build_target_path(
            args.output_dir,
            args.filename,
            page_no,
            total_pages,
            label=f"page_{page_no:03d}",
        )
        if not completed_download(progress, download_key("current", page_no), target_path):
            return False
    return True


def iter_completed_remaining_pages(progress: dict, args: argparse.Namespace, total_pages: int | None):
    if not total_pages or total_pages < 6:
        return

    for page_no in range(6, total_pages + 1):
        target_path = build_target_path(
            args.output_dir,
            args.filename,
            page_no,
            total_pages,
            label=f"page_{page_no:03d}",
        )
        completed = completed_download(progress, download_key("current", page_no), target_path)
        if completed:
            yield completed


def go_to_next_page_with_retry(
    page,
    args: argparse.Namespace,
    progress: dict,
    current_page: int,
) -> bool:
    def action():
        wait_for_page_stable(page, args, current_page)
        print(f"[page] moving_next from={current_page}")
        if not go_to_next_page(page, args.recovery_timeout):
            raise RuntimeError("next page click did not change the result range")
        save_page_checkpoint(progress, args.progress_file, page, current_page + 1, reason="next_page")
        return True

    def recover():
        recover_to_download_page(page, args, current_page, "current")
        save_page_checkpoint(progress, args.progress_file, page, current_page, reason="recover")

    return retry_action(f"next_from_{current_page:03d}", args, progress, page, action, recover=recover)


def newest_download(download_dir: Path, before: set[Path]) -> Path | None:
    candidates = [
        path
        for path in download_dir.iterdir()
        if path.is_file()
        and path not in before
        and not path.name.endswith((".part", ".tmp", ".crdownload"))
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def wait_download_file(download_dir: Path, before: set[Path], timeout: int) -> Path:
    deadline = time.monotonic() + timeout
    last_size = -1
    stable_since = None
    last_path = None

    while time.monotonic() < deadline:
        path = newest_download(download_dir, before)
        if not path:
            time.sleep(0.2)
            continue

        size = path.stat().st_size
        if path != last_path or size != last_size:
            last_path = path
            last_size = size
            stable_since = time.monotonic()
        elif stable_since and time.monotonic() - stable_since >= 0.6 and size > 0:
            return path

        time.sleep(0.2)

    raise RuntimeError(f"等待下载文件超时：{timeout} 秒。")


def move_to_target(downloaded: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    if downloaded.resolve() == target.resolve():
        return target

    if target.exists():
        target.unlink()
    shutil.move(str(downloaded), str(target))
    return target


def build_browser(args: argparse.Namespace):
    options = FirefoxOptions()
    options.set_browser_path(str(args.firefox_path))
    options.set_user_dir(str(args.profile_dir))
    options.set_download_path(str(args.download_dir))
    options.set_pref("browser.download.alwaysOpenPanel", False)
    options.set_pref("browser.download.manager.showWhenStarting", False)
    options.set_pref("browser.download.manager.showAlertOnComplete", False)
    options.set_pref("browser.download.animateNotifications", False)
    options.set_window_size(args.width, args.height)
    options.set_load_mode("normal")
    options.set_timeouts(base=10, page_load=60, script=30)
    return Firefox(options)


def checkpoint_page_no(checkpoint: dict | None) -> int | None:
    if not checkpoint:
        return None
    try:
        page_no = int(checkpoint.get("page") or 0)
        return page_no if page_no > 0 else None
    except Exception:
        return None


def range_page_no(page, args: argparse.Namespace) -> int | None:
    start, _ = parse_range_text(current_range_text(page))
    if start is None or args.rows_per_page <= 0:
        return None
    return ((start - 1) // args.rows_per_page) + 1


def run_legacy(args: argparse.Namespace) -> int:
    if not args.firefox_path.is_file():
        raise SystemExit(f"Firefox 不存在：{args.firefox_path}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    args.download_dir.mkdir(parents=True, exist_ok=True)
    args.profile_dir.mkdir(parents=True, exist_ok=True)
    progress = load_progress(args)

    browser = build_browser(args)
    page = browser.latest_tab

    try:
        if args.download_mode == "listener":
            page.downloads.set_behavior("deny")
            print("[download-mode] listener: browser downloads denied; CSV response will be written by script")
        else:
            page.set_download_path(str(args.download_dir))
            page.downloads.set_behavior("allow", path=str(args.download_dir))
            page.downloads.start()

        print(f"[open] {args.url}")
        page.get(args.url, wait="complete", timeout=args.page_load_timeout)
        wait_for_ready(page, args.manual_timeout)

        if args.inspect_controls:
            save_diagnostics(page, args.output_dir, "inspect")
            return 0

        if args.inspect_page_size:
            opened = False
            for locator in (
                'css:[data-testid="per-page-selector"] [role="button"]',
                'css:[data-testid="per-page-selector"]',
                'xpath://div[@role="button" and contains(normalize-space(), "1 -")]',
            ):
                try:
                    picker = page.ele(locator, timeout=3)
                    if picker:
                        picker.click_self()
                        opened = True
                        break
                except Exception:
                    pass
            if not opened:
                page.run_js(
                    """
                    const el = document.querySelector('[data-testid="per-page-selector"] [role="button"], [data-testid="per-page-selector"]');
                    if (el) el.click();
                    """,
                    as_expr=False,
                )
            time.sleep(1)
            save_diagnostics(page, args.output_dir, "page_size_open")
            return 0

        if args.inspect_download_modal:
            if not open_download_modal(page):
                raise RuntimeError("没有找到 Digi-Key 下载表格按钮。")
            time.sleep(1)
            save_diagnostics(page, args.output_dir, "download_modal_open")
            return 0

        prepare_category_page(page, args)

        total = product_count(page)
        total_pages = expected_page_count(total, args.rows_per_page)
        if args.max_pages > 0:
            total_pages = min(total_pages or args.max_pages, args.max_pages)

        progress.update(
            {
                "url": args.url,
                "rows_per_page": args.rows_per_page,
                "product_count": total,
                "planned_pages": total_pages,
                "filename": args.filename,
            }
        )
        save_progress(progress, args.progress_file)

        print(f"[rows] visible_product_rows={visible_product_rows(page)}")
        print(f"[summary] product_count={total} page_range={current_range_text(page)!r} planned_pages={total_pages or 'until-last'}")

        if args.probe_download_api:
            probe_download_api(page, args, args.probe_scope)
            return 0

        saved_files: list[Path] = []
        saved_rows = 0
        download_count = 0

        if args.no_first_500:
            page_no = 1
        else:
            saved, rows, skipped = download_with_resume(page, args, progress, 1, total_pages, scope="first500")
            saved_files.append(saved)
            saved_rows += rows
            if not skipped:
                download_count += 1

            if not total or total <= 500:
                page_no = None
            elif remaining_pages_completed(progress, args, total_pages):
                print("[resume] all remaining pages already completed")
                for path, rows in iter_completed_remaining_pages(progress, args, total_pages):
                    saved_files.append(path)
                    saved_rows += rows
                page_no = None
            else:
                page_no = retry_action(
                    "jump_to_page_006",
                    args,
                    progress,
                    page,
                    lambda: require_page_no(go_to_first_remaining_page(page, args.recovery_timeout), "page 6"),
                    recover=lambda: recover_to_download_page(page, args, 1, "first500"),
                )
                time.sleep(args.page_delay)

        while page_no:
            if args.max_pages > 0 and download_count >= args.max_pages:
                break
            if (
                args.session_download_limit > 0
                and download_count >= args.session_download_limit
            ):
                save_session_checkpoint(
                    progress,
                    args.progress_file,
                    page,
                    page_no,
                    reason="session_download_limit",
                )
                break
            if total_pages and page_no > total_pages:
                break

            saved, rows, skipped = download_with_resume(page, args, progress, page_no, total_pages, scope="current")
            saved_files.append(saved)
            saved_rows += rows
            if not skipped:
                download_count += 1

            if total_pages and page_no >= total_pages:
                break
            if args.max_pages > 0 and download_count >= args.max_pages:
                break
            if not has_next_page(page):
                break

            if (
                args.session_download_limit > 0
                and download_count >= args.session_download_limit
            ):
                print(
                    "[session] download limit reached; moving to next page before checkpoint "
                    f"downloads={download_count}/{args.session_download_limit}"
                )
                if go_to_next_page_with_retry(page, args, progress, page_no):
                    page_no += 1
                    time.sleep(args.page_delay)
                save_session_checkpoint(
                    progress,
                    args.progress_file,
                    page,
                    page_no,
                    reason="session_download_limit",
                )
                break

            if not go_to_next_page_with_retry(page, args, progress, page_no):
                break
            page_no += 1
            time.sleep(args.page_delay)

        print(f"[done] files={len(saved_files)} rows={saved_rows}")
        print(f"[done] progress={args.progress_file}")
        for path in saved_files:
            print(f"[file] {path}")
    finally:
        try:
            page.downloads.stop()
        except Exception:
            pass
        if args.close:
            browser.quit()

    return 0


def run(args: argparse.Namespace) -> int:
    if not args.firefox_path.is_file():
        raise SystemExit(f"Firefox not found: {args.firefox_path}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    args.download_dir.mkdir(parents=True, exist_ok=True)
    args.profile_dir.mkdir(parents=True, exist_ok=True)
    progress = load_progress(args)

    saved_files: list[Path] = []
    saved_rows = 0
    total_download_count = 0
    restart_count = 0

    while True:
        restart_requested = False
        restart_delay = args.restart_delay
        browser = build_browser(args)
        page = browser.latest_tab

        try:
            if args.download_mode == "listener":
                page.downloads.set_behavior("deny")
                print("[download-mode] listener: browser downloads denied; CSV response will be written by script")
            else:
                page.set_download_path(str(args.download_dir))
                page.downloads.set_behavior("allow", path=str(args.download_dir))
                page.downloads.start()

            checkpoint = resume_checkpoint(progress, args)
            start_url = checkpoint.get("url") if checkpoint else args.url
            start_page_no = checkpoint_page_no(checkpoint)
            if checkpoint and start_url != args.url:
                print(f"[resume] opening checkpoint page={start_page_no} url={start_url}")
            else:
                print(f"[open] {start_url}")
            page.get(start_url, wait="complete", timeout=args.page_load_timeout)
            wait_for_ready(page, args.manual_timeout)

            if args.inspect_controls:
                save_diagnostics(page, args.output_dir, "inspect")
                return 0

            if args.inspect_page_size:
                opened = False
                for locator in (
                    'css:[data-testid="per-page-selector"] [role="button"]',
                    'css:[data-testid="per-page-selector"]',
                    'xpath://div[@role="button" and contains(normalize-space(), "1 -")]',
                ):
                    try:
                        picker = page.ele(locator, timeout=3)
                        if picker:
                            picker.click_self()
                            opened = True
                            break
                    except Exception:
                        pass
                if not opened:
                    page.run_js(
                        """
                        const el = document.querySelector('[data-testid="per-page-selector"] [role="button"], [data-testid="per-page-selector"]');
                        if (el) el.click();
                        """,
                        as_expr=False,
                    )
                time.sleep(1)
                save_diagnostics(page, args.output_dir, "page_size_open")
                return 0

            if args.inspect_download_modal:
                if not open_download_modal(page):
                    raise RuntimeError("download table button was not found")
                time.sleep(1)
                save_diagnostics(page, args.output_dir, "download_modal_open")
                return 0

            prepare_category_page(page, args)

            detected_page_no = range_page_no(page, args)
            if detected_page_no:
                start_page_no = detected_page_no
            elif not start_page_no:
                start_page_no = 1
            save_page_checkpoint(progress, args.progress_file, page, start_page_no, reason="open")

            total = product_count(page)
            total_pages = expected_page_count(total, args.rows_per_page)
            if args.max_pages > 0:
                total_pages = min(total_pages or args.max_pages, args.max_pages)

            progress.update(
                {
                    "url": args.url,
                    "rows_per_page": args.rows_per_page,
                    "product_count": total,
                    "planned_pages": total_pages,
                    "filename": args.filename,
                }
            )
            save_progress(progress, args.progress_file)

            print(f"[rows] visible_product_rows={visible_product_rows(page)}")
            print(f"[summary] product_count={total} page_range={current_range_text(page)!r} planned_pages={total_pages or 'until-last'}")

            if args.probe_download_api:
                probe_download_api(page, args, args.probe_scope)
                return 0

            session_download_count = 0

            if args.no_first_500:
                page_no = start_page_no or 1
            else:
                first500_path = build_target_path(
                    args.output_dir,
                    args.filename,
                    1,
                    total_pages,
                    label="first500",
                )
                first500_done = completed_download(progress, download_key("first500", 1), first500_path)
                if start_page_no and start_page_no >= 6 and first500_done:
                    page_no = start_page_no
                    print(f"[resume] continuing_from_page={page_no}")
                else:
                    saved, rows, skipped = download_with_resume(page, args, progress, 1, total_pages, scope="first500")
                    saved_files.append(saved)
                    saved_rows += rows
                    if not skipped:
                        total_download_count += 1
                        session_download_count += 1

                    if not total or total <= 500:
                        page_no = None
                    elif remaining_pages_completed(progress, args, total_pages):
                        print("[resume] all remaining pages already completed")
                        for path, rows in iter_completed_remaining_pages(progress, args, total_pages):
                            saved_files.append(path)
                            saved_rows += rows
                        page_no = None
                    else:
                        page_no = retry_action(
                            "jump_to_page_006",
                            args,
                            progress,
                            page,
                            lambda: require_page_no(go_to_first_remaining_page(page, args.recovery_timeout), "page 6"),
                            recover=lambda: recover_to_download_page(page, args, 1, "first500"),
                        )
                        save_page_checkpoint(progress, args.progress_file, page, page_no, reason="jump_to_remaining")
                        time.sleep(args.page_delay)

            while page_no:
                if args.max_pages > 0 and total_download_count >= args.max_pages:
                    break
                if total_pages and page_no > total_pages:
                    break

                saved, rows, skipped = download_with_resume(page, args, progress, page_no, total_pages, scope="current")
                saved_files.append(saved)
                saved_rows += rows
                save_page_checkpoint(progress, args.progress_file, page, page_no, reason="download_done")
                if not skipped:
                    total_download_count += 1
                    session_download_count += 1

                if total_pages and page_no >= total_pages:
                    break
                if args.max_pages > 0 and total_download_count >= args.max_pages:
                    break
                if not has_next_page(page):
                    break

                if (
                    args.session_download_limit > 0
                    and session_download_count >= args.session_download_limit
                ):
                    print(
                        "[session] download limit reached; moving to next page before restart "
                        f"downloads={session_download_count}/{args.session_download_limit}"
                    )
                    if go_to_next_page_with_retry(page, args, progress, page_no):
                        page_no += 1
                        time.sleep(args.page_delay)
                    save_session_checkpoint(
                        progress,
                        args.progress_file,
                        page,
                        page_no,
                        reason="session_download_limit",
                    )
                    restart_requested = True
                    break

                if not go_to_next_page_with_retry(page, args, progress, page_no):
                    break
                page_no += 1
                time.sleep(args.page_delay)

        except BrowserRestartRequested as exc:
            restart_requested = True
            restart_delay = max(float(args.restart_delay), float(exc.delay or 0))
            print(f"[session] browser restart requested reason={exc.reason}")

        finally:
            try:
                page.downloads.stop()
            except Exception:
                pass
            if args.close or restart_requested:
                browser.quit()

        if restart_requested:
            restart_count += 1
            print(f"[session] restarting browser count={restart_count}")
            if restart_delay > 0:
                sleep_with_progress(restart_delay, prefix="[restart]")
            continue
        break

    print(f"[done] files={len(saved_files)} rows={saved_rows}")
    print(f"[done] progress={args.progress_file}")
    for path in saved_files:
        print(f"[file] {path}")

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Use ruyipage + Firefox to open a Digi-Key category and download the product table CSV."
    )
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--firefox-path", type=Path, default=DEFAULT_FIREFOX_PATH)
    parser.add_argument("--profile-dir", type=Path, default=DEFAULT_PROFILE_DIR)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--download-dir", type=Path, default=DEFAULT_OUTPUT_DIR / "downloads")
    parser.add_argument("--filename", default="digikey_ruyipage_page_{page:03d}.csv")
    parser.add_argument("--rows-per-page", type=int, default=100)
    parser.add_argument("--download-mode", choices=("listener", "browser"), default="listener", help="listener captures the CSV response and writes it directly; browser uses Firefox's download manager.")
    parser.add_argument("--max-pages", type=int, default=0, help="Maximum CSV downloads to run. 0 means all planned downloads.")
    parser.add_argument("--session-download-limit", type=int, default=5, help="Restart Firefox after this many real downloads in one browser session; saves a checkpoint after moving to the next page when possible. 0 disables it.")
    parser.add_argument("--no-first-500", action="store_true", help="Disable the first-500 shortcut and download page by page.")
    parser.add_argument("--progress-file", type=Path, default=None, help="Progress JSON file. Defaults to output-dir/progress_<category-id>.json.")
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="Ignore existing progress and redownload missing pages.")
    parser.set_defaults(resume=True)
    parser.add_argument("--max-retries", type=int, default=5, help="Retries for each download/page action.")
    parser.add_argument("--retry-delay", type=float, default=2.0, help="Base delay before retry; multiplied by attempt number.")
    parser.add_argument("--download-cooldown", type=float, default=0.3, help="Delay after each successful CSV download. Increase this if the site starts returning 429.")
    parser.add_argument("--download-click-mode", choices=("auto", "js", "legacy"), default="auto", help="auto tries the fast JS download interaction first and falls back to the legacy click flow.")
    parser.add_argument("--download-modal-timeout", type=float, default=1.5, help="Seconds to wait for the download modal controls while using the fast JS interaction.")
    parser.add_argument("--download-modal-delay", type=float, default=0.05, help="Small delay before the legacy download interaction selects a modal option.")
    parser.add_argument("--rate-limit-delay", type=int, default=180, help="Legacy 429 cooldown option; current flow restarts Firefox and uses --rate-limit-restart-delay.")
    parser.add_argument("--rate-limit-restart-delay", type=float, default=30.0, help="Minimum delay after HTTP 429 before reopening Firefox and retrying the checkpoint page.")
    parser.add_argument("--recovery-timeout", type=int, default=90, help="Timeout used while recovering after a failed action.")
    parser.add_argument("--page-load-timeout", type=int, default=60, help="Timeout for opening/reloading a category page.")
    parser.add_argument("--probe-download-api", action="store_true", help="Download once and save a network probe report for CSV/API requests.")
    parser.add_argument("--probe-scope", choices=("current", "first250", "first500"), default="first500")
    parser.add_argument("--probe-wait", type=float, default=3.0, help="Seconds to keep listening after the probe download finishes.")
    parser.add_argument("--page-delay", type=float, default=0.5, help="Delay after moving to the next page.")
    parser.add_argument("--restart-delay", type=float, default=1.0, help="Delay after closing Firefox before starting the next browser session.")
    parser.add_argument("--stable-timeout", type=int, default=30, help="Max seconds to wait for table/range to become stable before an action.")
    parser.add_argument("--stable-quiet", type=float, default=0.5, help="Seconds the table/range must stay unchanged before an action.")
    parser.add_argument("--manual-timeout", type=int, default=300)
    parser.add_argument("--download-timeout", type=int, default=90)
    parser.add_argument("--width", type=int, default=1366)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--close", action="store_true", help="Close Firefox after the script finishes.")
    parser.add_argument("--inspect-controls", action="store_true", help="Only print/save page controls, then exit.")
    parser.add_argument("--inspect-page-size", action="store_true", help="Open the per-page dropdown, save controls, then exit.")
    parser.add_argument("--inspect-download-modal", action="store_true", help="Open the download modal, save controls, then exit.")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(run(parse_args()))

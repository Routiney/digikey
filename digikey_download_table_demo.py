import argparse
import csv
import json
import re
import time
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


DEFAULT_URL = "https://www.digikey.cn/zh/products/filter/%E6%9C%BA%E5%99%A8%E5%AE%89%E5%85%A8/%E6%9C%BA%E5%99%A8%E5%AE%89%E5%85%A8-%E5%9E%AB%E5%AD%90/1057"
DEFAULT_OUTPUT_DIR = Path("data/digikey_download_demo")
DEFAULT_USER_DATA_DIR = Path("data/digikey_browser_profile")
DEFAULT_COOKIE_FILE = Path("digikey/digikey-cookie.json")


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def detect_block_page(page) -> bool:
    try:
        text = page.locator("body").inner_text(timeout=5000).lower()
    except Exception:
        text = ""
    try:
        html = page.content().lower()
    except Exception:
        html = ""

    combined = f"{text}\n{html}"
    return any(
        marker in combined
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


def normalize_same_site(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.replace("_", "-").lower()
    if normalized in {"no-restriction", "none"}:
        return "None"
    if normalized == "lax":
        return "Lax"
    if normalized == "strict":
        return "Strict"
    return None


def load_cookie_file(path: Path) -> list[dict]:
    if not path or not path.is_file():
        return []

    raw = json.loads(path.read_text(encoding="utf-8"))
    raw_cookies = raw.get("cookies", []) if isinstance(raw, dict) else raw
    if not isinstance(raw_cookies, list):
        return []

    cookies = []
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value")
        domain = item.get("domain")
        if not name or value is None or not domain:
            continue

        cookie = {
            "name": str(name),
            "value": str(value),
            "domain": str(domain),
            "path": str(item.get("path") or "/"),
            "httpOnly": bool(item.get("httpOnly", False)),
            "secure": bool(item.get("secure", False)),
        }

        expires = item.get("expires", item.get("expirationDate"))
        if isinstance(expires, (int, float)) and expires > 0:
            cookie["expires"] = int(expires)

        same_site = normalize_same_site(item.get("sameSite"))
        if same_site:
            cookie["sameSite"] = same_site

        cookies.append(cookie)

    return cookies


def wait_for_results(page) -> None:
    page.wait_for_load_state("domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PlaywrightTimeoutError:
        pass

    selectors = [
        'a[href*="/products/detail/"]',
        'a[href*="/zh/products/detail/"]',
        'a[href*="/en/products/detail/"]',
        "table",
    ]
    for selector in selectors:
        try:
            page.wait_for_selector(selector, timeout=12000)
            return
        except PlaywrightTimeoutError:
            continue

    if detect_block_page(page):
        raise RuntimeError("Digi-Key 页面出现验证/拦截，请在可见浏览器里手动处理后重试。")
    raise RuntimeError("没有等到产品表格，页面结构可能变化或当前分类无产品。")


def handle_block_page(page, wait_on_block: bool, manual_block_timeout: int) -> None:
    if not detect_block_page(page):
        return
    if not wait_on_block:
        raise RuntimeError("Digi-Key 页面出现验证/拦截。可加 --wait-on-block 手动处理。")

    print("[block] 页面出现验证/拦截，请在打开的浏览器中手动处理；脚本会自动等待页面恢复。")
    deadline = time.monotonic() + manual_block_timeout
    while time.monotonic() < deadline:
        time.sleep(3)
        try:
            if not detect_block_page(page):
                break
        except Exception:
            pass
    else:
        raise RuntimeError(f"等待手动验证超时：{manual_block_timeout} 秒。")

    wait_for_results(page)


def option_texts(locator) -> list[str]:
    try:
        return [clean_text(text) for text in locator.locator("option").all_inner_texts()]
    except Exception:
        return []


def try_select_100(page) -> bool:
    select_locators = [
        page.locator('select[aria-label*="per page" i]'),
        page.locator('select[aria-label*="每页" i]'),
        page.locator('select[name*="page" i]'),
        page.locator('select[id*="page" i]'),
        page.locator("select"),
    ]

    for selects in select_locators:
        try:
            count = selects.count()
        except Exception:
            continue

        for index in range(count):
            select = selects.nth(index)
            texts = option_texts(select)
            if not any(re.search(r"\b100\b", text) for text in texts):
                continue

            for value in ("100", "1000"):
                try:
                    select.select_option(value=value, timeout=5000)
                    wait_for_results(page)
                    return True
                except Exception:
                    pass

            try:
                select.select_option(label=re.compile(r"\b100\b"), timeout=5000)
                wait_for_results(page)
                return True
            except Exception:
                pass

    return try_click_100(page)


def try_click_100(page) -> bool:
    candidates = [
        page.get_by_role("button", name=re.compile(r"^100$|100\s*/|100\s+每页|100\s+per", re.I)),
        page.get_by_role("link", name=re.compile(r"^100$|100\s*/|100\s+每页|100\s+per", re.I)),
        page.locator('button:has-text("100"), a:has-text("100"), [role="option"]:has-text("100")'),
    ]

    for locator in candidates:
        try:
            if locator.count() == 0:
                continue
            locator.first.click(timeout=5000)
            wait_for_results(page)
            return True
        except Exception:
            continue

    return False


def count_visible_product_rows(page) -> int:
    try:
        return int(
            page.evaluate(
                """
                () => {
                  const rows = Array.from(document.querySelectorAll("tr"));
                  return rows.filter((row) => row.querySelector('a[href*="/products/detail/"]')).length;
                }
                """
            )
        )
    except Exception:
        return 0


def click_download_table(page, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    candidates = [
        page.get_by_role("button", name=re.compile(r"Download Table|Download|CSV|下载表格|下载", re.I)),
        page.get_by_role("link", name=re.compile(r"Download Table|Download|CSV|下载表格|下载", re.I)),
        page.locator(
            '[aria-label*="Download" i], [title*="Download" i], '
            '[aria-label*="下载"], [title*="下载"], '
            'button:has-text("Download"), a:has-text("Download"), '
            'button:has-text("下载"), a:has-text("下载"), '
            'button:has-text("CSV"), a:has-text("CSV")'
        ),
    ]

    with page.expect_download(timeout=60000) as download_info:
        for locator in candidates:
            try:
                if locator.count() > 0:
                    locator.first.click(timeout=8000)
                    break
            except Exception:
                continue
        else:
            button = page.evaluate_handle(
                """
                () => {
                  const nodes = Array.from(document.querySelectorAll("a,button"));
                  return nodes.find((node) => {
                    const text = [
                      node.innerText,
                      node.textContent,
                      node.title,
                      node.getAttribute("aria-label"),
                      node.getAttribute("download"),
                    ].filter(Boolean).join(" ");
                    return /Download Table|Download|CSV|下载表格|下载/i.test(text);
                  }) || null;
                }
                """
            ).as_element()
            if not button:
                raise RuntimeError("没有找到下载表格按钮。")
            button.click(timeout=8000)

    download = download_info.value
    download.save_as(output_path)
    return output_path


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


def run(args: argparse.Namespace) -> int:
    args.output_dir.mkdir(parents=True, exist_ok=True)
    args.user_data_dir.mkdir(parents=True, exist_ok=True)

    output_path = args.output_dir / args.filename

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(args.user_data_dir),
            headless=args.headless,
            accept_downloads=True,
            locale=args.locale,
            timezone_id=args.timezone,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(30000)

        cookies = load_cookie_file(args.cookie_file)
        if cookies:
            context.add_cookies(cookies)
            print(f"[cookie] loaded={len(cookies)} from={args.cookie_file}")

        print(f"[open] {args.url}")
        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        handle_block_page(page, args.wait_on_block, args.manual_block_timeout)
        wait_for_results(page)

        if args.rows_per_page == 100:
            changed = try_select_100(page)
            print(f"[page-size] set_to_100={changed}")
            time.sleep(args.after_page_size_delay)
            handle_block_page(page, args.wait_on_block, args.manual_block_timeout)
        else:
            print("[page-size] skipped, this demo currently optimizes for 100 rows per page")

        visible_rows = count_visible_product_rows(page)
        print(f"[rows] visible_product_rows={visible_rows}")

        saved_path = click_download_table(page, output_path)
        csv_rows, columns = read_csv_summary(saved_path)
        print(f"[download] saved={saved_path}")
        print(f"[csv] rows={csv_rows} columns={len(columns)}")
        if columns:
            print("[csv] first_columns=" + ", ".join(columns[:8]))

        context.close()

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Open a Digi-Key category page, set 100 rows per page, and download the table CSV."
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="Digi-Key category/filter URL.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--filename", default="digikey_table_page_001.csv")
    parser.add_argument("--user-data-dir", type=Path, default=DEFAULT_USER_DATA_DIR)
    parser.add_argument("--cookie-file", type=Path, default=DEFAULT_COOKIE_FILE)
    parser.add_argument("--rows-per-page", type=int, default=100)
    parser.add_argument("--after-page-size-delay", type=float, default=2.0)
    parser.add_argument("--headless", action="store_true", help="Use headless browser. Visible browser is default.")
    parser.add_argument("--wait-on-block", action="store_true", help="Pause for manual verification if blocked.")
    parser.add_argument("--manual-block-timeout", type=int, default=300, help="Seconds to wait for manual verification.")
    parser.add_argument("--locale", default="zh-CN")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(run(parse_args()))

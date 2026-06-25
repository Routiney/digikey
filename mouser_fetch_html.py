import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


DEFAULT_URL = "https://www.mouser.cn/c/semiconductors/memory-ics/nand-flash/"
DEFAULT_OUTPUT_DIR = Path("data/html/mouser_pages")
DEFAULT_USER_DATA_DIR = Path("data/browser_profile")
DEFAULT_COOKIE_FILE = Path("cookie.json")
DEFAULT_MAX_PAGES = 200

BODY_BLOCK_MARKERS = (
    "访问暂时受限",
    "自动化工具浏览",
    "拒绝您访问此页面",
    "浏览器不支持cookie",
    "javascript被禁用",
    "please enable js and disable any ad blocker",
    "please enable js",
    "disable any ad blocker",
    "access denied",
)

HTML_BLOCK_MARKERS = (
    "title=\"datadome captcha\"",
    "title='datadome captcha'",
    "geo.captcha-delivery.com/captcha",
    "ct.captcha-delivery.com/c.js",
    "ct.captcha-delivery.com/i.js",
)


def build_page_url(url: str, page_no: int) -> str:
    if page_no <= 1:
        return url

    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["pg"] = str(page_no)
    return urlunparse(parsed._replace(query=urlencode(query)))


def resolve_cookie_file(path: Path) -> Path | None:
    if path.is_file():
        return path

    if path.is_dir():
        for name in ("cookie.json", "cookies.json"):
            candidate = path / name
            if candidate.is_file():
                return candidate

        matches = sorted(path.glob("*cookie*.json"))
        if matches:
            return matches[0]

    return None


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
    cookie_file = resolve_cookie_file(path)
    if not cookie_file:
        print(f"[cookie] not found, skip: {path}")
        return []

    raw = json.loads(cookie_file.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw_cookies = raw.get("cookies", [])
    elif isinstance(raw, list):
        raw_cookies = raw
    else:
        raise RuntimeError(f"Unsupported cookie format: {cookie_file}")

    cookies = []
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue

        name = item.get("name")
        value = item.get("value")
        domain = item.get("domain")
        path_value = item.get("path") or "/"
        if not name or value is None or not domain:
            continue

        cookie = {
            "name": str(name),
            "value": str(value),
            "domain": str(domain),
            "path": str(path_value),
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

    print(f"[cookie] loaded {len(cookies)} cookies from {cookie_file}")
    return cookies


def safe_page_content(page, retries: int = 5) -> str:
    for attempt in range(1, retries + 1):
        try:
            return page.content()
        except Exception as exc:
            if attempt == retries:
                raise
            print(f"[content] page is changing, retry {attempt}/{retries - 1}: {exc}")
            page.wait_for_timeout(1200)
    return ""


def get_body_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=3000)
    except Exception:
        return ""


def discover_total_pages(page) -> int | None:
    candidates = page.evaluate(
        """
        () => {
          const nums = [];
          const current = new URL(location.href);

          for (const a of Array.from(document.querySelectorAll('a[href]'))) {
            try {
              const url = new URL(a.getAttribute('href'), location.href);
              const pg = url.searchParams.get('pg') || url.searchParams.get('page');
              if (pg && /^\\d+$/.test(pg)) nums.push(Number(pg));
            } catch (_) {}
          }

          for (const el of Array.from(document.querySelectorAll('a,button,option,span,li'))) {
            const text = (el.textContent || '').trim();
            if (/^\\d+$/.test(text)) nums.push(Number(text));
          }

          return nums.filter((n) => Number.isFinite(n) && n > 0 && n < 100000);
        }
        """
    )
    if not candidates:
        return None

    total = max(int(value) for value in candidates)
    return total if total > 1 else None


def has_product_content(page) -> bool:
    try:
        product_links = page.locator('a[href*="/ProductDetail/"], a[href*="/productdetail/"]').count()
        if product_links > 0:
            return True
    except Exception:
        pass

    try:
        rows = page.locator("table tbody tr").count()
        return rows > 0
    except Exception:
        return False


def page_has_block_markers(html: str, body_text: str) -> bool:
    body_lower = body_text.lower()
    html_lower = html.lower()

    if any(marker.lower() in body_lower for marker in BODY_BLOCK_MARKERS):
        return True

    if any(marker.lower() in html_lower for marker in HTML_BLOCK_MARKERS):
        return True

    return "var dd=" in html_lower and "captcha-delivery.com" in html_lower


def wait_for_page_ready(
    page,
    wait_on_block: bool,
    manual_ready: bool,
    block_retry_limit: int,
) -> tuple[str, str, bool]:
    if manual_ready:
        input("[manual] Check the browser page. Press Enter to save current HTML...")
        html = safe_page_content(page)
        body_text = get_body_text(page)
        is_blocked = page_has_block_markers(html, body_text)
        if not is_blocked or not wait_on_block:
            return html, body_text, is_blocked

    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightTimeoutError:
        print("[warn] domcontentloaded timeout, continue.")

    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except PlaywrightTimeoutError:
        print("[warn] networkidle timeout, continue.")

    html = safe_page_content(page)
    body_text = get_body_text(page)
    is_blocked = page_has_block_markers(html, body_text)

    block_attempt = 0
    while is_blocked and wait_on_block:
        block_attempt += 1
        if block_retry_limit > 0 and block_attempt > block_retry_limit:
            print(f"[block] still blocked after {block_retry_limit} manual attempts.")
            break

        input(
            "[block] Human verification/access limit detected. "
            "Handle it in the browser, then press Enter to continue..."
        )

        try:
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        except PlaywrightTimeoutError:
            pass
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except PlaywrightTimeoutError:
            pass

        html = safe_page_content(page)
        body_text = get_body_text(page)
        is_blocked = page_has_block_markers(html, body_text)
        if is_blocked:
            print("[block] page is still blocked; waiting for another manual check.")
        else:
            print("[block] verification cleared; continue.")

    if not is_blocked:
        try:
            page.wait_for_selector(
                'a[href*="/ProductDetail/"], a[href*="/productdetail/"], table',
                timeout=10000,
            )
        except PlaywrightTimeoutError:
            print("[warn] Product table/link not detected. HTML will still be saved.")

    return html, body_text, is_blocked


def save_page_artifacts(
    page,
    output_dir: Path,
    page_no: int,
    response_status: int | None,
    html: str,
    body_text: str,
    is_blocked: bool,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)

    html_path = output_dir / f"page_{page_no:02d}.html"
    metadata_path = output_dir / f"page_{page_no:02d}.json"

    html_path.write_text(html, encoding="utf-8")

    metadata = {
        "page_no": page_no,
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "final_url": page.url,
        "title": page.title(),
        "response_status": response_status,
        "html_file": str(html_path),
        "is_block_page": is_blocked,
        "html_size_bytes": len(html.encode("utf-8")),
        "body_preview": body_text[:300],
    }
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[saved] page={page_no} block={is_blocked} html={html_path} meta={metadata_path}")


def fetch_html_pages(args: argparse.Namespace) -> None:
    args.output_dir.mkdir(parents=True, exist_ok=True)
    args.user_data_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(args.user_data_dir),
            headless=args.headless,
            locale="zh-CN",
            accept_downloads=True,
        )

        cookies = load_cookie_file(args.cookie_file)
        if cookies:
            context.add_cookies(cookies)

        page = context.pages[0] if context.pages else context.new_page()

        page_no = 1
        total_pages = args.pages if args.pages > 0 else None

        while True:
            if total_pages is None and page_no > args.max_pages:
                print(f"[stop] reached --max-pages={args.max_pages}")
                break

            if total_pages is not None and page_no > total_pages:
                break

            url = build_page_url(args.url, page_no)
            print(f"[fetch] page={page_no} url={url}")

            response = page.goto(url, wait_until="domcontentloaded", timeout=args.timeout * 1000)
            page.wait_for_timeout(args.settle_ms)

            html, body_text, is_blocked = wait_for_page_ready(
                page,
                wait_on_block=args.wait_on_block,
                manual_ready=args.manual_ready,
                block_retry_limit=args.block_retry_limit,
            )

            save_page_artifacts(
                page,
                args.output_dir,
                page_no,
                response.status if response else None,
                html,
                body_text,
                is_blocked,
            )

            if is_blocked and not args.save_block_pages:
                if args.cooldown_on_block > 0:
                    print(f"[cooldown] block detected, sleeping {args.cooldown_on_block}s before stopping.")
                    time.sleep(args.cooldown_on_block)
                raise RuntimeError("Block page detected. Saved current HTML and stopped.")

            if page_no == 1 and total_pages is None:
                total_pages = discover_total_pages(page)
                if total_pages:
                    print(f"[pages] discovered total_pages={total_pages}")
                else:
                    print(f"[pages] total pages not found; will continue until empty page or max_pages={args.max_pages}")

            if not is_blocked and not has_product_content(page):
                print(f"[stop] no product content detected on page={page_no}")
                break

            page_no += 1
            if total_pages is None or page_no <= total_pages:
                time.sleep(args.delay)

        context.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch Mouser category HTML pages to local files.")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--pages", type=int, default=0, help="0 means fetch all detected pages.")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--user-data-dir", type=Path, default=DEFAULT_USER_DATA_DIR)
    parser.add_argument("--cookie-file", type=Path, default=DEFAULT_COOKIE_FILE)
    parser.add_argument("--delay", type=float, default=3.0)
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--settle-ms", type=int, default=3000)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--wait-on-block", action="store_true")
    parser.add_argument("--block-retry-limit", type=int, default=0, help="0 means unlimited manual retries.")
    parser.add_argument("--cooldown-on-block", type=int, default=0)
    parser.add_argument("--manual-ready", action="store_true")
    parser.add_argument("--save-block-pages", action="store_true")
    args = parser.parse_args()

    if args.pages < 0:
        raise SystemExit("--pages must be >= 0")
    if args.max_pages < 1:
        raise SystemExit("--max-pages must be >= 1")
    if args.block_retry_limit < 0:
        raise SystemExit("--block-retry-limit must be >= 0")
    if args.cooldown_on_block < 0:
        raise SystemExit("--cooldown-on-block must be >= 0")

    return args


if __name__ == "__main__":
    fetch_html_pages(parse_args())

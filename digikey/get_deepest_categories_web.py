import argparse
import csv
import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


DEFAULT_START_URL = "https://www.digikey.cn/zh/products"
DEFAULT_OUTPUT_CSV = "digikey_deepest_categories_web.csv"
DEFAULT_OUTPUT_JSONL = "digikey_deepest_categories_web.jsonl"
DEFAULT_USER_DATA_DIR = Path("../data/digikey_browser_profile")
DEFAULT_COOKIE_FILE = Path("digikey-cookie.json")
DEFAULT_MAX_PARENT_CATEGORIES = 0


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    value = value.replace("\xa0", " ")
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def product_count_from_text(text: str) -> int | None:
    match = re.search(r"(\d[\d,]*)\s*(?:种货品|产品|products|items)?", text, flags=re.I)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def resolve_cookie_file(path: Path) -> Path | None:
    if path.is_file():
        return path

    if path.is_dir():
        for name in ("digikey-cookie.json", "cookie.json", "cookies.json"):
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


def normalize_url(base_url: str, href: str) -> str:
    return urljoin(base_url, href)


def wait_for_page(page) -> None:
    page.wait_for_load_state("domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PlaywrightTimeoutError:
        pass


def detect_block_page(page) -> bool:
    try:
        text = page.locator("body").inner_text(timeout=5000).lower()
    except Exception:
        text = ""
    return any(
        marker in text
        for marker in (
            "access denied",
            "currently blocked",
            "verify you are human",
            "captcha",
            "访问受限",
            "访问暂时受限",
        )
    )


def wait_on_block_if_needed(page, wait_on_block: bool) -> None:
    while detect_block_page(page):
        if not wait_on_block:
            raise RuntimeError("DigiKey page is blocked or showing verification.")
        input("[block] Please handle verification in the browser, then press Enter...")
        wait_for_page(page)


def extract_parent_categories(page, start_url: str) -> list[dict[str, str]]:
    rows = page.evaluate(
        """
        () => {
          const result = [];
          const seen = new Set();
          const links = Array.from(document.querySelectorAll('main a[data-testid^="category-link-"]'));
          for (const a of links) {
            const name = (a.textContent || '').trim().replace(/\\s+/g, ' ');
            const href = a.getAttribute('href') || '';
            if (!name || !href || seen.has(href)) continue;
            seen.add(href);
            result.push({ name, href });
          }
          return result;
        }
        """
    )

    return [
        {
            "name": clean_text(row["name"]),
            "url": normalize_url(start_url, row["href"]),
        }
        for row in rows
    ]


def extract_leaf_categories(page, page_url: str, parent_name: str, parent_url: str) -> list[dict[str, object]]:
    rows = page.evaluate(
        """
        () => {
          const clean = (text) => (text || '').replace(/\\s+/g, ' ').trim();
          const countFromText = (text) => {
            const m = clean(text).match(/(\\d[\\d,]*)\\s*(?:种货品|产品|products|items)?/i);
            return m ? Number(m[1].replace(/,/g, '')) : null;
          };
          const nameWithoutCount = (a) => {
            const clone = a.cloneNode(true);
            for (const span of Array.from(clone.querySelectorAll('span'))) span.remove();
            return clean(clone.textContent);
          };
          const abs = (href) => {
            try { return new URL(href, location.href).href; } catch (_) { return ''; }
          };

          const output = [];
          const containers = Array.from(document.querySelectorAll('main div[class*="categoryContainer"]'));

          for (const container of containers) {
            const level1Anchor = container.querySelector('a[data-testid^="parent-category-container-"]');
            if (!level1Anchor) continue;
            const level1Name = nameWithoutCount(level1Anchor);
            const level1Url = abs(level1Anchor.getAttribute('href') || '');
            const rootUl = Array.from(container.children).find((el) => el.tagName === 'UL');
            if (!rootUl) continue;

            for (const li of Array.from(rootUl.children).filter((el) => el.tagName === 'LI')) {
              const directAnchor = Array.from(li.children).find((el) => el.tagName === 'A');
              if (!directAnchor) continue;
              const nestedUl = Array.from(li.children).find((el) => el.tagName === 'UL');

              if (nestedUl) {
                const level2Name = nameWithoutCount(directAnchor);
                const level2Url = abs(directAnchor.getAttribute('href') || '');
                for (const childLi of Array.from(nestedUl.children).filter((el) => el.tagName === 'LI')) {
                  const childAnchor = Array.from(childLi.children).find((el) => el.tagName === 'A');
                  if (!childAnchor) continue;
                  output.push({
                    level1_name: level1Name,
                    level1_url: level1Url,
                    level2_name: level2Name,
                    level2_url: level2Url,
                    level3_name: nameWithoutCount(childAnchor),
                    level3_url: abs(childAnchor.getAttribute('href') || ''),
                    product_count: countFromText(childAnchor.textContent),
                    depth: 3,
                  });
                }
              } else {
                output.push({
                  level1_name: level1Name,
                  level1_url: level1Url,
                  level2_name: '',
                  level2_url: '',
                  level3_name: nameWithoutCount(directAnchor),
                  level3_url: abs(directAnchor.getAttribute('href') || ''),
                  product_count: countFromText(directAnchor.textContent),
                  depth: 2,
                });
              }
            }
          }

          return output;
        }
        """
    )

    normalized = []
    for row in rows:
        level1_name = clean_text(row.get("level1_name")) or parent_name
        level1_url = clean_text(row.get("level1_url")) or parent_url
        level2_name = clean_text(row.get("level2_name"))
        level3_name = clean_text(row.get("level3_name"))
        level3_url = clean_text(row.get("level3_url"))

        if not level3_name or not level3_url:
            continue

        full_path = (
            f"{level1_name} > {level2_name} > {level3_name}"
            if level2_name
            else f"{level1_name} > {level3_name}"
        )

        normalized.append({
            "level1_name": level1_name,
            "level1_url": level1_url,
            "level2_name": level2_name,
            "level2_url": clean_text(row.get("level2_url")),
            "level3_name": level3_name,
            "level3_url": level3_url,
            "product_count": row.get("product_count"),
            "depth": int(row.get("depth") or (3 if level2_name else 2)),
            "full_path": full_path,
            "source_page_url": page_url,
        })

    # If a category page has no nested category card, treat the parent itself as a leaf.
    if not normalized:
        normalized.append({
            "level1_name": parent_name,
            "level1_url": parent_url,
            "level2_name": "",
            "level2_url": "",
            "level3_name": parent_name,
            "level3_url": parent_url,
            "product_count": None,
            "depth": 1,
            "full_path": parent_name,
            "source_page_url": page_url,
        })

    return normalized


def dedupe_by_leaf_url(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    best = {}
    order = []
    for row in rows:
        url = str(row.get("level3_url") or "")
        if not url:
            continue
        score = (int(row.get("depth") or 0), len(str(row.get("full_path") or "")))
        if url not in best:
            best[url] = (score, row)
            order.append(url)
        elif score > best[url][0]:
            best[url] = (score, row)
    return [best[url][1] for url in order]


def save_csv(rows: list[dict[str, object]], path: str | Path) -> None:
    fields = [
        "level1_name",
        "level1_url",
        "level2_name",
        "level2_url",
        "level3_name",
        "level3_url",
        "product_count",
        "depth",
        "full_path",
        "source_page_url",
    ]
    with Path(path).open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def save_jsonl(rows: list[dict[str, object]], path: str | Path) -> None:
    with Path(path).open("w", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")


def crawl(args: argparse.Namespace) -> None:
    args.user_data_dir.mkdir(parents=True, exist_ok=True)

    all_rows = []
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(args.user_data_dir),
            headless=args.headless,
            locale="zh-CN",
        )
        cookies = load_cookie_file(args.cookie_file)
        if cookies:
            context.add_cookies(cookies)

        page = context.pages[0] if context.pages else context.new_page()

        print(f"[open] {args.start_url}")
        page.goto(args.start_url, wait_until="domcontentloaded", timeout=60000)
        wait_for_page(page)
        wait_on_block_if_needed(page, args.wait_on_block)

        parents = extract_parent_categories(page, args.start_url)
        if args.max_parent_categories > 0:
            parents = parents[:args.max_parent_categories]
        print(f"[parents] {len(parents)}")

        for index, parent in enumerate(parents, start=1):
            print(f"[{index}/{len(parents)}] {parent['name']} {parent['url']}")
            page.goto(parent["url"], wait_until="domcontentloaded", timeout=60000)
            wait_for_page(page)
            wait_on_block_if_needed(page, args.wait_on_block)

            rows = extract_leaf_categories(page, page.url, parent["name"], parent["url"])
            print(f"  leaves={len(rows)}")
            all_rows.extend(rows)
            time.sleep(args.delay)

        context.close()

    all_rows = dedupe_by_leaf_url(all_rows)
    print(f"[done] deepest categories={len(all_rows)}")
    save_csv(all_rows, args.output_csv)
    save_jsonl(all_rows, args.output_jsonl)
    print(f"CSV: {args.output_csv}")
    print(f"JSONL: {args.output_jsonl}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Open DigiKey category pages with Playwright and extract deepest category URLs from rendered cards."
    )
    parser.add_argument("--start-url", default=DEFAULT_START_URL)
    parser.add_argument("--output-csv", default=DEFAULT_OUTPUT_CSV)
    parser.add_argument("--output-jsonl", default=DEFAULT_OUTPUT_JSONL)
    parser.add_argument("--user-data-dir", type=Path, default=DEFAULT_USER_DATA_DIR)
    parser.add_argument("--cookie-file", type=Path, default=DEFAULT_COOKIE_FILE)
    parser.add_argument("--max-parent-categories", type=int, default=DEFAULT_MAX_PARENT_CATEGORIES)
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--wait-on-block", action="store_true")
    args = parser.parse_args()
    if args.max_parent_categories < 0:
        raise SystemExit("--max-parent-categories must be >= 0")
    return args


if __name__ == "__main__":
    crawl(parse_args())

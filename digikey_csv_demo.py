import argparse
import csv
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


DEFAULT_FIXED_INDUCTORS_URL = "https://www.digikey.com/en/products/filter/fixed-inductors/71"
DEFAULT_OUTPUT = Path("data/digikey_fixed_inductors_merged.csv")
DEFAULT_CSV_DIR = Path("data/digikey_csv")
DEFAULT_IMAGE_DIR = Path("data/digikey_image")
DEFAULT_USER_DATA_DIR = Path("data/digikey_browser_profile")

CATEGORY_COLUMNS = {
    "一级目录": "Passives",
    "二级目录": "Inductors, Coils, Chokes",
    "三级目录": "Fixed Inductors",
}

EXTRA_COLUMNS = ["一级目录", "二级目录", "三级目录", "image_urls", "image_files"]


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def normalize_key(value: str | None) -> str:
    value = clean_text(value).upper()
    return re.sub(r"[^A-Z0-9]+", "", value)


def safe_filename(value: str, fallback: str = "unknown") -> str:
    value = clean_text(value) or fallback
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    value = re.sub(r"_+", "_", value).strip(" ._")
    return value[:120] or fallback


def build_page_url(url: str, page_no: int) -> str:
    if page_no <= 1:
        return url

    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["page"] = str(page_no)
    return urlunparse(parsed._replace(query=urlencode(query)))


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
            "blocked",
            "cloudflare",
            "akamai",
            "datadome",
            "please enable js",
            "please enable javascript",
            "verify you are human",
            "checking your browser",
        )
    )


def handle_block_page(page, wait_on_block: bool) -> None:
    if not detect_block_page(page):
        return

    if not wait_on_block:
        raise RuntimeError("DigiKey 页面出现 CAPTCHA/Access Denied/风控拦截，脚本已停止。")

    print("[block] 页面出现验证或拦截。请在打开的浏览器里手动处理；如果是硬拦截，请停止测试。处理后回到终端按 Enter。")
    input()
    wait_for_product_table(page)


def wait_for_product_table(page) -> None:
    page.wait_for_load_state("domcontentloaded", timeout=45000)
    try:
        page.wait_for_selector('a[href*="/en/products/detail/"]', timeout=45000)
    except PlaywrightTimeoutError:
        if detect_block_page(page):
            raise RuntimeError("DigiKey 页面返回了验证/拦截内容，脚本已停止。")
        raise


def load_product_images(page) -> None:
    page.evaluate(
        """
        async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          const rows = Array.from(document.querySelectorAll("tr"))
            .filter((row) => row.querySelector('a[href*="/en/products/detail/"], img'));

          for (const row of rows) {
            row.scrollIntoView({ block: "center", inline: "nearest" });
            await wait(120);
          }

          window.scrollTo(0, 0);
          await wait(500);
        }
        """
    )


def click_download_csv(page, save_path: Path) -> Path:
    save_path.parent.mkdir(parents=True, exist_ok=True)

    candidates = [
        page.get_by_role("button", name=re.compile(r"Download Table|CSV|Download", re.I)),
        page.get_by_role("link", name=re.compile(r"Download Table|CSV|Download", re.I)),
        page.get_by_text(re.compile(r"Download Table", re.I)),
        page.locator('[aria-label*="Download"], [title*="Download"], button:has-text("Download"), a:has-text("Download")'),
    ]

    with page.expect_download(timeout=45000) as download_info:
        clicked = False
        for locator in candidates:
            try:
                if locator.count() > 0:
                    locator.first.click(timeout=7000)
                    clicked = True
                    break
            except Exception:
                continue

        if not clicked:
            element = page.evaluate_handle(
                """
                () => {
                  const nodes = Array.from(document.querySelectorAll("a,button"));
                  return nodes.find((node) => {
                    const text = [
                      node.innerText,
                      node.title,
                      node.getAttribute("aria-label"),
                      node.getAttribute("download"),
                    ].filter(Boolean).join(" ");
                    return /Download Table|CSV|Download/i.test(text);
                  });
                }
                """
            )
            button = element.as_element()
            if not button:
                raise RuntimeError("没有找到 DigiKey 的 Download Table/CSV 按钮。")
            button.click(timeout=7000)

    download = download_info.value
    download.save_as(save_path)
    return save_path


def read_csv_rows(csv_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    encodings = ["utf-8-sig", "utf-8", "gb18030", "utf-16"]
    last_error: Exception | None = None

    for encoding in encodings:
        try:
            with csv_path.open("r", encoding=encoding, newline="") as file:
                sample = file.read(4096)
                file.seek(0)
                dialect = csv.Sniffer().sniff(sample) if sample else csv.excel
                reader = csv.DictReader(file, dialect=dialect)
                rows = [{key: clean_text(value) for key, value in row.items()} for row in reader]
                return reader.fieldnames or [], rows
        except Exception as exc:
            last_error = exc

    raise RuntimeError(f"无法读取 CSV: {csv_path}") from last_error


def find_value(row: dict[str, str], include: tuple[str, ...], exclude: tuple[str, ...] = ()) -> str:
    for key, value in row.items():
        key_text = clean_text(key).lower()
        include_lower = tuple(token.lower() for token in include)
        exclude_lower = tuple(token.lower() for token in exclude)
        if all(token in key_text for token in include_lower) and not any(token in key_text for token in exclude_lower):
            return clean_text(value)
    return ""


def digikey_part_number(row: dict[str, str]) -> str:
    return (
        find_value(row, ("digikey", "part"))
        or find_value(row, ("digi-key", "part"))
        or find_value(row, ("dk", "part"))
    )


def manufacturer_part_number(row: dict[str, str]) -> str:
    return (
        find_value(row, ("mfr", "part"))
        or find_value(row, ("manufacturer", "part"))
        or find_value(row, ("part",), ("digikey", "digi-key", "dk"))
    )


def product_folder_key(row: dict[str, str]) -> str:
    return manufacturer_part_number(row) or digikey_part_number(row) or "unknown_product"


def extract_page_images(page) -> list[dict[str, object]]:
    return page.evaluate(
        """
        () => {
          const absUrl = (url) => {
            try { return new URL(url, location.href).href; } catch (_) { return ""; }
          };
          const placeholderRe = /placeholder|sprite|icon|flag|cart|logo|spinner|loading|blank|transparent|pixel|vikingcloud|visa|mastercard|paypal/i;
          const srcFromSrcset = (srcset) => {
            if (!srcset) return "";
            const candidates = srcset.split(",").map((item) => item.trim().split(/\\s+/)[0]).filter(Boolean);
            return candidates[candidates.length - 1] || "";
          };
          const imageUrl = (img) => {
            const candidates = [
              img.getAttribute("data-src"),
              img.getAttribute("data-original"),
              img.getAttribute("data-lazy-src"),
              srcFromSrcset(img.getAttribute("data-srcset")),
              srcFromSrcset(img.getAttribute("srcset")),
              img.currentSrc,
              img.src,
              img.getAttribute("src"),
            ].filter(Boolean);

            return candidates.find((url) => !placeholderRe.test(url)) || "";
          };

          const rows = Array.from(document.querySelectorAll("tr"));
          return rows.map((row) => {
            const text = row.innerText || "";
            const anchors = Array.from(row.querySelectorAll('a[href*="/en/products/detail/"]'));
            const keys = anchors.map((a) => (a.textContent || "").trim()).filter(Boolean);
            const images = Array.from(row.querySelectorAll("img")).map((img) => {
              const raw = imageUrl(img);
              const alt = img.getAttribute("alt") || "";
              return { url: absUrl(raw), alt, width: img.naturalWidth || 0, height: img.naturalHeight || 0 };
            }).filter((item) => {
              const joined = `${item.url} ${item.alt}`;
              if (!item.url) return false;
              if (placeholderRe.test(joined)) return false;
              if (item.width > 0 && item.height > 0 && item.width <= 8 && item.height <= 8) return false;
              return /digikey|dkc|image|product|photo|jpg|jpeg|png|webp/i.test(joined);
            });
            return { text, keys, images };
          }).filter((row) => row.images.length > 0);
        }
        """
    )


def index_images_by_key(page_images: list[dict[str, object]]) -> dict[str, list[str]]:
    image_map: dict[str, list[str]] = {}

    for item in page_images:
        images = item.get("images") or []
        urls = []
        for image in images:
            if isinstance(image, dict) and image.get("url"):
                urls.append(str(image["url"]))

        keys = item.get("keys") or []
        text = str(item.get("text") or "")
        all_keys = [str(key) for key in keys]
        all_keys.extend(re.findall(r"[A-Z0-9][A-Z0-9._/-]{3,}", text, flags=re.I))

        for key in all_keys:
            normalized = normalize_key(key)
            if normalized and urls:
                image_map.setdefault(normalized, [])
                for url in urls:
                    if url not in image_map[normalized]:
                        image_map[normalized].append(url)

    return image_map


def match_image_urls(row: dict[str, str], image_map: dict[str, list[str]], fallback_urls: list[str]) -> list[str]:
    keys = [
        manufacturer_part_number(row),
        digikey_part_number(row),
    ]
    for key in keys:
        normalized = normalize_key(key)
        if normalized in image_map:
            return image_map[normalized]
    return fallback_urls


def guess_image_extension(url: str, content_type: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return suffix
    if "png" in content_type:
        return ".png"
    if "webp" in content_type:
        return ".webp"
    if "gif" in content_type:
        return ".gif"
    return ".jpg"


def is_placeholder_image_url(url: str) -> bool:
    return bool(re.search(r"placeholder|spinner|loading|blank|transparent|pixel|logo|vikingcloud", url, flags=re.I))


def download_images(context, row: dict[str, str], image_urls: list[str], image_dir: Path) -> list[str]:
    if not image_urls:
        return []

    folder = image_dir / safe_filename(product_folder_key(row))
    folder.mkdir(parents=True, exist_ok=True)

    saved_paths: list[str] = []
    for index, image_url in enumerate(image_urls, start=1):
        if is_placeholder_image_url(image_url):
            print(f"[image skip] placeholder url={image_url}")
            continue

        try:
            response = context.request.get(image_url, timeout=30000)
            if not response.ok:
                print(f"[image skip] status={response.status} url={image_url}")
                continue

            content_type = response.headers.get("content-type", "")
            body = response.body()
            if len(body) < 512:
                print(f"[image skip] too small bytes={len(body)} url={image_url}")
                continue

            ext = guess_image_extension(image_url, content_type)
            file_path = folder / f"{index:02d}{ext}"
            file_path.write_bytes(body)
            saved_paths.append(str(file_path))
        except Exception as exc:
            print(f"[image error] {image_url} error={exc}")

    return saved_paths


def go_to_next_page(page, base_url: str, next_page_no: int) -> None:
    locators = [
        page.get_by_role("link", name=re.compile(r"Next|>", re.I)),
        page.get_by_role("button", name=re.compile(r"Next|>", re.I)),
        page.locator('a[aria-label*="Next"], button[aria-label*="Next"], a[title*="Next"], button[title*="Next"]'),
    ]

    for locator in locators:
        try:
            if locator.count() > 0:
                locator.first.click(timeout=7000)
                wait_for_product_table(page)
                return
        except Exception:
            continue

    page.goto(build_page_url(base_url, next_page_no), wait_until="domcontentloaded", timeout=60000)
    wait_for_product_table(page)


def write_merged_csv(rows: list[dict[str, str]], base_fields: list[str], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    all_fields = list(base_fields)
    for row in rows:
        for key in row:
            if key not in all_fields:
                all_fields.append(key)

    for column in EXTRA_COLUMNS:
        if column in all_fields:
            all_fields.remove(column)
        all_fields.append(column)

    with output_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=all_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def crawl_demo(args: argparse.Namespace) -> None:
    args.csv_dir.mkdir(parents=True, exist_ok=True)
    args.image_dir.mkdir(parents=True, exist_ok=True)
    args.user_data_dir.mkdir(parents=True, exist_ok=True)

    merged_rows: list[dict[str, str]] = []
    first_fields: list[str] = []
    seen_products: set[str] = set()

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(args.user_data_dir),
            headless=args.headless,
            accept_downloads=True,
            locale="en-US",
            timezone_id="America/Chicago",
        )
        page = context.pages[0] if context.pages else context.new_page()

        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        handle_block_page(page, args.wait_on_block)
        wait_for_product_table(page)

        for page_no in range(1, args.pages + 1):
            handle_block_page(page, args.wait_on_block)

            print(f"[page] {page_no} {page.url}")

            load_product_images(page)
            page_images = extract_page_images(page)
            image_map = index_images_by_key(page_images)
            fallback_image_lists = [
                [str(image["url"]) for image in item.get("images", []) if isinstance(image, dict) and image.get("url")]
                for item in page_images
            ]

            csv_path = args.csv_dir / f"digikey_page_{page_no:02d}.csv"
            click_download_csv(page, csv_path)
            fields, rows = read_csv_rows(csv_path)

            if fields and not first_fields:
                first_fields = fields

            for index, row in enumerate(rows):
                row.update(CATEGORY_COLUMNS)

                product_key = normalize_key(manufacturer_part_number(row) or digikey_part_number(row))
                if product_key and product_key in seen_products:
                    continue
                if product_key:
                    seen_products.add(product_key)

                fallback_urls = fallback_image_lists[index] if index < len(fallback_image_lists) else []
                image_urls = match_image_urls(row, image_map, fallback_urls)
                image_files = download_images(context, row, image_urls, args.image_dir)

                row["image_urls"] = json.dumps(image_urls, ensure_ascii=False)
                row["image_files"] = json.dumps(image_files, ensure_ascii=False)
                merged_rows.append(row)

            print(f"[csv] rows={len(rows)} saved={csv_path}")

            if page_no < args.pages:
                go_to_next_page(page, args.url, page_no + 1)
                time.sleep(args.delay)

        context.close()

    write_merged_csv(merged_rows, first_fields, args.output)
    print(f"Done. merged_rows={len(merged_rows)} output={args.output} images={args.image_dir}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DigiKey category CSV download demo.")
    parser.add_argument("--url", default=DEFAULT_FIXED_INDUCTORS_URL)
    parser.add_argument("--pages", type=int, default=1)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--csv-dir", type=Path, default=DEFAULT_CSV_DIR)
    parser.add_argument("--image-dir", type=Path, default=DEFAULT_IMAGE_DIR)
    parser.add_argument("--user-data-dir", type=Path, default=DEFAULT_USER_DATA_DIR)
    parser.add_argument("--delay", type=float, default=15.0)
    parser.add_argument("--headless", action="store_true", help="默认打开可见浏览器；加这个参数才使用无头模式。")
    parser.add_argument("--wait-on-block", action="store_true", help="遇到验证或拦截时暂停，等待你在可见浏览器中手动处理。")
    args = parser.parse_args()

    if args.pages < 1:
        raise SystemExit("--pages must be >= 1")
    if args.delay < 5:
        raise SystemExit("--delay must be >= 5 for this low-frequency demo")
    return args


if __name__ == "__main__":
    crawl_demo(parse_args())

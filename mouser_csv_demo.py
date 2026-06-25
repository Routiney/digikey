import argparse
import csv
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


DEFAULT_PIN_DIODE_URL = "https://www.mouser.cn/c/semiconductors/wireless-rf-semiconductors/pin-diodes/"
DEFAULT_OUTPUT = Path("data/pin_diodes_merged.csv")
DEFAULT_CSV_DIR = Path("data/csv")
DEFAULT_IMAGE_DIR = Path("data/image")
DEFAULT_USER_DATA_DIR = Path("data/browser_profile")

CATEGORY_COLUMNS = {
    "一级目录": "半导体",
    "二级目录": "无线和射频半导体",
    "三级目录": "PIN 二极管",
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
    query["pg"] = str(page_no)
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
        marker in text
        for marker in (
            "please enable js",
            "disable any ad blocker",
            "captcha",
            "datadome",
            "access denied",
            "访问暂时受限",
            "自动化工具",
            "拒绝您访问此页面",
            "浏览器不支持cookie",
            "javascript被禁用",
            "captcha-delivery.com",
            "datadome captcha",
        )
    ) or any(
        marker in combined
        for marker in (
            "geo.captcha-delivery.com",
            "ct.captcha-delivery.com",
            "var dd=",
            "datadome captcha",
        )
    )


def detect_access_restricted_page(page) -> bool:
    try:
        text = page.locator("body").inner_text(timeout=5000).lower()
    except Exception:
        text = ""

    return any(
        marker in text
        for marker in (
            "访问暂时受限",
            "自动化工具",
            "拒绝您访问此页面",
        )
    )


def handle_block_page(page, wait_on_block: bool) -> None:
    if not detect_block_page(page):
        return

    if detect_access_restricted_page(page):
        raise RuntimeError(
            "Mouser 返回“访问暂时受限”：站点认为当前浏览器正在使用自动化工具访问。"
            "这通常不是单独配置 cookie 能解决的问题；请降低访问频率、等待限制解除，"
            "或改用 Mouser 官方 API/手动导出。"
        )

    if not wait_on_block:
        raise RuntimeError("页面出现 DataDome/CAPTCHA 验证，脚本已停止。")

    print("[block] 页面出现验证，请在打开的浏览器里手动完成验证，然后回到终端按 Enter。")
    input()
    wait_for_product_table(page)


def wait_for_product_table(page) -> None:
    page.wait_for_load_state("domcontentloaded", timeout=30000)
    try:
        page.wait_for_selector('a[href*="/ProductDetail/"], a[href*="/productdetail/"]', timeout=30000)
    except PlaywrightTimeoutError:
        if detect_block_page(page):
            raise RuntimeError("页面返回了验证/拦截内容，脚本已停止。")
        raise


def click_download_csv(page, save_path: Path) -> Path:
    save_path.parent.mkdir(parents=True, exist_ok=True)

    candidates = [
        page.get_by_role("button", name=re.compile(r"下载表格|CSV|Download", re.I)),
        page.get_by_role("link", name=re.compile(r"下载表格|CSV|Download", re.I)),
        page.get_by_text(re.compile(r"下载表格|CSV|Download", re.I)),
    ]

    with page.expect_download(timeout=30000) as download_info:
        clicked = False
        for locator in candidates:
            try:
                if locator.count() > 0:
                    locator.first.click(timeout=5000)
                    clicked = True
                    break
            except Exception:
                continue

        if not clicked:
            element = page.evaluate_handle(
                """
                () => {
                  const nodes = Array.from(document.querySelectorAll('a,button'));
                  return nodes.find((node) => {
                    const text = [
                      node.innerText,
                      node.title,
                      node.getAttribute('aria-label'),
                      node.getAttribute('download'),
                    ].filter(Boolean).join(' ');
                    return /下载表格|CSV|Download/i.test(text);
                  });
                }
                """
            )
            button = element.as_element()
            if not button:
                raise RuntimeError("没有找到“下载表格 CSV”按钮。")
            button.click(timeout=5000)

    download = download_info.value
    download.save_as(save_path)
    return save_path


def read_csv_rows(csv_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    encodings = ["utf-8-sig", "gb18030", "utf-16"]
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

    raise RuntimeError(f"无法读取 CSV：{csv_path}") from last_error


def find_value(row: dict[str, str], include: tuple[str, ...], exclude: tuple[str, ...] = ()) -> str:
    for key, value in row.items():
        key_text = clean_text(key)
        if all(token in key_text for token in include) and not any(token in key_text for token in exclude):
            return clean_text(value)
    return ""


def mouser_part_number(row: dict[str, str]) -> str:
    return (
        find_value(row, ("Mouser", "零件编号"))
        or find_value(row, ("Mouser",))
        or find_value(row, ("零件编号",), ("制造商",))
    )


def manufacturer_part_number(row: dict[str, str]) -> str:
    return find_value(row, ("制造商", "零件编号"), ("Mouser",)) or find_value(row, ("制造商零件编号",))


def product_folder_key(row: dict[str, str]) -> str:
    return manufacturer_part_number(row) or mouser_part_number(row) or "unknown_product"


def load_product_images(page) -> None:
    page.evaluate(
        """
        async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          const rows = Array.from(document.querySelectorAll('tr'))
            .filter((row) => row.querySelector('a[href*="/ProductDetail/"], a[href*="/productdetail/"], img'));

          for (const row of rows) {
            row.scrollIntoView({ block: "center", inline: "nearest" });
            await wait(120);
          }

          window.scrollTo(0, 0);
          await wait(500);
        }
        """
    )


def extract_page_images(page) -> list[dict[str, object]]:
    return page.evaluate(
        """
        () => {
          const absUrl = (url) => {
            try { return new URL(url, location.href).href; } catch (_) { return ""; }
          };
          const placeholderRe = /skeleton|placeholder|sprite|icon|rohs|ecad|flag|cart|logo|spinner|loading|blank|transparent|pixel/i;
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
          const rows = Array.from(document.querySelectorAll('tr'));
          return rows.map((row) => {
            const text = row.innerText || "";
            const anchors = Array.from(row.querySelectorAll('a[href*="/ProductDetail/"], a[href*="/productdetail/"]'));
            const keys = anchors.map((a) => (a.textContent || "").trim()).filter(Boolean);
            const images = Array.from(row.querySelectorAll('img')).map((img) => {
              const raw = imageUrl(img);
              const alt = img.getAttribute('alt') || "";
              return { url: absUrl(raw), alt, width: img.naturalWidth || 0, height: img.naturalHeight || 0 };
            }).filter((item) => {
              const joined = `${item.url} ${item.alt}`;
              if (!item.url) return false;
              if (placeholderRe.test(joined)) return false;
              if (item.width > 0 && item.height > 0 && item.width <= 8 && item.height <= 8) return false;
              return /image|product|mouser|jpg|jpeg|png|webp/i.test(joined);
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
        all_keys.extend(re.findall(r"[A-Z0-9][A-Z0-9._/-]{4,}", text, flags=re.I))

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
        mouser_part_number(row),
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
    return bool(re.search(r"skeleton|placeholder|spinner|loading|blank|transparent|pixel", url, flags=re.I))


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
        page.get_by_role("link", name=re.compile(r"下一页|下一个|Next|>", re.I)),
        page.get_by_role("button", name=re.compile(r"下一页|下一个|Next|>", re.I)),
        page.locator('a[aria-label*="Next"], button[aria-label*="Next"], a[title*="Next"], button[title*="Next"]'),
    ]

    for locator in locators:
        try:
            if locator.count() > 0:
                locator.first.click(timeout=5000)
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
            locale="zh-CN",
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

            csv_path = args.csv_dir / f"pin_diodes_page_{page_no:02d}.csv"
            click_download_csv(page, csv_path)
            fields, rows = read_csv_rows(csv_path)

            if fields and not first_fields:
                first_fields = fields

            for index, row in enumerate(rows):
                row.update(CATEGORY_COLUMNS)

                product_key = normalize_key(mouser_part_number(row) or manufacturer_part_number(row))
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
    parser = argparse.ArgumentParser(description="Mouser PIN diode two-page CSV download demo.")
    parser.add_argument("--url", default=DEFAULT_PIN_DIODE_URL)
    parser.add_argument("--pages", type=int, default=2)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--csv-dir", type=Path, default=DEFAULT_CSV_DIR)
    parser.add_argument("--image-dir", type=Path, default=DEFAULT_IMAGE_DIR)
    parser.add_argument("--user-data-dir", type=Path, default=DEFAULT_USER_DATA_DIR)
    parser.add_argument("--delay", type=float, default=2.0)
    parser.add_argument("--headless", action="store_true", help="默认打开可见浏览器；加这个参数才使用无头模式。")
    parser.add_argument("--wait-on-block", action="store_true", help="遇到验证码时暂停，等待你在可见浏览器中手动处理。")
    args = parser.parse_args()

    if args.pages < 1:
        raise SystemExit("--pages must be >= 1")
    return args


if __name__ == "__main__":
    crawl_demo(parse_args())

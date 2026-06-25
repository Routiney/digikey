import argparse
import csv
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup


BASE_URL = "https://www.mouser.cn"
DEFAULT_CATEGORY_URL = "https://www.mouser.cn/c/passive-components/resistors/"
DEFAULT_OUTPUT = Path("data/mouser_products.csv")
DEFAULT_IMAGE_DIR = Path("data/mouser_images")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

CSV_FIELDS = [
    "product_name",
    "manufacturer",
    "model",
    "description",
    "stock",
    "price",
    "detail_url",
    "image_urls",
    "image_files",
]


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def safe_filename(value: str, fallback: str = "unknown") -> str:
    value = clean_text(value) or fallback
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    value = re.sub(r"_+", "_", value).strip(" ._")
    return value[:120] or fallback


def build_page_url(url: str, page: int, page_param: str) -> str:
    if page <= 1:
        return url

    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query[page_param] = str(page)
    return urlunparse(parsed._replace(query=urlencode(query)))


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    retries: int = 3,
    delay: float = 1.5,
    **kwargs: Any,
) -> requests.Response:
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            response = session.request(method, url, timeout=30, **kwargs)
            if response.status_code in {429, 500, 502, 503, 504} and attempt < retries:
                time.sleep(delay * attempt)
                continue
            return response
        except requests.RequestException as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(delay * attempt)

    raise RuntimeError(f"Request failed after {retries} attempts: {url}") from last_error


def is_block_page(response: requests.Response) -> bool:
    text = response.text[:2000].lower()
    return (
        response.status_code in {401, 403}
        and ("please enable js" in text or "datadome" in text or "disable any ad blocker" in text)
    )


def extract_product_links(soup: BeautifulSoup, base_url: str) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()

    for anchor in soup.select('a[href*="/ProductDetail/"], a[href*="/productdetail/"]'):
        href = anchor.get("href")
        if not href:
            continue

        url = urljoin(base_url, href.split("#", 1)[0])
        if url in seen:
            continue

        seen.add(url)
        links.append(url)

    return links


def value_after_label(soup: BeautifulSoup, labels: tuple[str, ...]) -> str:
    normalized_labels = tuple(label.lower() for label in labels)

    for element in soup.find_all(string=True):
        text = clean_text(str(element))
        if not text:
            continue

        lowered = text.lower().rstrip(":：")
        if not any(label in lowered for label in normalized_labels):
            continue

        parent = element.parent
        if not parent:
            continue

        row = parent.find_parent(["tr", "li", "div"])
        if row:
            row_text = clean_text(row.get_text(" ", strip=True))
            for label in labels:
                row_text = re.sub(re.escape(label) + r"\s*[:：]?\s*", "", row_text, flags=re.I)
            if row_text and row_text.lower() != lowered:
                return row_text

        sibling = parent.find_next_sibling()
        if sibling:
            sibling_text = clean_text(sibling.get_text(" ", strip=True))
            if sibling_text:
                return sibling_text

    return ""


def extract_meta(soup: BeautifulSoup, *names: str) -> str:
    for name in names:
        tag = soup.select_one(f'meta[name="{name}"], meta[property="{name}"]')
        if tag and tag.get("content"):
            return clean_text(tag["content"])
    return ""


def extract_detail_images(soup: BeautifulSoup, page_url: str) -> list[str]:
    image_urls: list[str] = []
    seen: set[str] = set()

    selectors = [
        'meta[property="og:image"]',
        'img[src*="/images/"]',
        'img[src*="/ProductImages/"]',
        'img[data-src*="/images/"]',
        'img[data-src*="/ProductImages/"]',
    ]

    for selector in selectors:
        for tag in soup.select(selector):
            src = tag.get("content") or tag.get("data-src") or tag.get("src")
            if not src:
                continue

            url = urljoin(page_url, src)
            if url in seen:
                continue

            seen.add(url)
            image_urls.append(url)

    return image_urls


def parse_detail_page(html: str, detail_url: str) -> dict[str, str]:
    soup = BeautifulSoup(html, "lxml")

    title = clean_text((soup.find("h1") or soup.find("title") or {}).get_text(" ", strip=True))
    manufacturer = value_after_label(soup, ("Manufacturer", "制造商", "Mfr."))
    model = value_after_label(
        soup,
        (
            "Manufacturer Part Number",
            "Mfr. Part #",
            "Mfr Part #",
            "制造商零件编号",
            "制造商编号",
        ),
    )
    description = value_after_label(soup, ("Description", "描述"))
    stock = value_after_label(soup, ("Availability", "库存", "可用性"))
    price = value_after_label(soup, ("Price", "价格", "单价"))

    if not description:
        description = extract_meta(soup, "description", "og:description")

    if not title:
        title = extract_meta(soup, "og:title")

    images = extract_detail_images(soup, detail_url)

    return {
        "product_name": title,
        "manufacturer": manufacturer,
        "model": model,
        "description": description,
        "stock": stock,
        "price": price,
        "detail_url": detail_url,
        "image_urls": json.dumps(images, ensure_ascii=False),
        "image_files": "",
    }


def normalize_api_image_urls(part: dict[str, Any]) -> list[str]:
    values = [
        part.get("ImagePath"),
        part.get("ImageUrl"),
        part.get("Images"),
        part.get("ProductImages"),
    ]
    urls: list[str] = []

    for value in values:
        if not value:
            continue
        if isinstance(value, str):
            urls.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    urls.append(item)
                elif isinstance(item, dict):
                    urls.extend(str(v) for v in item.values() if isinstance(v, str) and v.startswith("http"))

    return list(dict.fromkeys(urls))


def first_price(part: dict[str, Any]) -> str:
    price_breaks = part.get("PriceBreaks") or []
    if not price_breaks:
        return ""

    first = price_breaks[0]
    if isinstance(first, dict):
        quantity = first.get("Quantity") or first.get("quantity") or ""
        price = first.get("Price") or first.get("price") or ""
        return clean_text(f"{quantity}: {price}")

    return clean_text(str(first))


def parse_api_part(part: dict[str, Any]) -> dict[str, str]:
    image_urls = normalize_api_image_urls(part)

    return {
        "product_name": clean_text(part.get("Description") or part.get("ProductDescription")),
        "manufacturer": clean_text(part.get("Manufacturer")),
        "model": clean_text(part.get("ManufacturerPartNumber")),
        "description": clean_text(part.get("Description")),
        "stock": clean_text(part.get("Availability")),
        "price": first_price(part),
        "detail_url": clean_text(part.get("ProductDetailUrl")),
        "image_urls": json.dumps(image_urls, ensure_ascii=False),
        "image_files": "",
    }


def download_images(
    session: requests.Session,
    record: dict[str, str],
    image_dir: Path,
    delay: float,
) -> None:
    try:
        image_urls = json.loads(record.get("image_urls") or "[]")
    except json.JSONDecodeError:
        image_urls = []

    if not image_urls:
        return

    product_key = safe_filename(record.get("model") or record.get("product_name") or "product")
    product_dir = image_dir / product_key
    product_dir.mkdir(parents=True, exist_ok=True)

    saved_files: list[str] = []

    for index, image_url in enumerate(image_urls, start=1):
        try:
            response = request_with_retry(session, "GET", image_url, headers=HEADERS)
            if response.status_code >= 400:
                print(f"[image skip] status={response.status_code} url={image_url}")
                continue

            content_type = response.headers.get("Content-Type", "")
            ext = guess_image_extension(image_url, content_type)
            file_path = product_dir / f"{index:02d}{ext}"
            file_path.write_bytes(response.content)
            saved_files.append(str(file_path))
            time.sleep(delay)
        except Exception as exc:
            print(f"[image error] {image_url} error={exc}")

    record["image_files"] = json.dumps(saved_files, ensure_ascii=False)


def guess_image_extension(url: str, content_type: str) -> str:
    path = urlparse(url).path
    suffix = Path(path).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return suffix

    if "png" in content_type:
        return ".png"
    if "webp" in content_type:
        return ".webp"
    if "gif" in content_type:
        return ".gif"
    return ".jpg"


def write_csv(records: list[dict[str, str]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(records)


def crawl_html_category(args: argparse.Namespace) -> list[dict[str, str]]:
    session = requests.Session()
    session.headers.update(HEADERS)

    records: list[dict[str, str]] = []
    seen_detail_urls: set[str] = set()

    for page in range(1, args.pages + 1):
        page_url = build_page_url(args.category_url, page, args.page_param)
        print(f"[list] page={page} url={page_url}")

        response = request_with_retry(session, "GET", page_url, headers=HEADERS)
        if is_block_page(response):
            raise RuntimeError(
                "Mouser returned a JS/anti-bot challenge page. "
                "Use --mode api with an official Mouser API key, or run HTML mode only in an authorized environment."
            )
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "lxml")
        detail_urls = extract_product_links(soup, response.url)
        print(f"[list] found={len(detail_urls)}")

        for detail_url in detail_urls:
            if detail_url in seen_detail_urls:
                continue
            seen_detail_urls.add(detail_url)

            print(f"[detail] {detail_url}")
            detail_response = request_with_retry(session, "GET", detail_url, headers=HEADERS)
            if is_block_page(detail_response):
                raise RuntimeError(
                    "Mouser returned a JS/anti-bot challenge page while reading product details. "
                    "Use --mode api with an official Mouser API key."
                )
            detail_response.raise_for_status()

            record = parse_detail_page(detail_response.text, detail_response.url)
            download_images(session, record, args.image_dir, args.delay)
            records.append(record)
            time.sleep(args.delay)

        time.sleep(args.delay)

    return records


def crawl_api_keyword(args: argparse.Namespace) -> list[dict[str, str]]:
    api_key = args.api_key or os.getenv("MOUSER_API_KEY")
    if not api_key:
        raise RuntimeError("API mode requires --api-key or environment variable MOUSER_API_KEY.")

    session = requests.Session()
    session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})

    records: list[dict[str, str]] = []
    endpoint = f"https://api.mouser.com/api/v1/search/keyword?apiKey={api_key}"

    for page in range(1, args.pages + 1):
        starting_record = (page - 1) * args.records_per_page
        payload = {
            "SearchByKeywordRequest": {
                "keyword": args.keyword,
                "records": args.records_per_page,
                "startingRecord": starting_record,
                "searchOptions": "",
                "searchWithYourSignUpLanguage": "zh",
            }
        }

        print(f"[api] page={page} keyword={args.keyword!r} start={starting_record}")
        response = request_with_retry(session, "POST", endpoint, json=payload)
        response.raise_for_status()
        data = response.json()

        parts = data.get("SearchResults", {}).get("Parts", [])
        print(f"[api] found={len(parts)}")

        for part in parts:
            record = parse_api_part(part)
            download_images(session, record, args.image_dir, args.delay)
            records.append(record)

        time.sleep(max(args.delay, 2.0))

    return records


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Small Mouser product crawler POC. Default scope: first 2 pages only."
    )
    parser.add_argument("--mode", choices=("api", "html"), default="api")
    parser.add_argument("--pages", type=int, default=2)
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--image-dir", type=Path, default=DEFAULT_IMAGE_DIR)

    parser.add_argument("--api-key", default="")
    parser.add_argument("--keyword", default="resistor")
    parser.add_argument("--records-per-page", type=int, default=20)

    parser.add_argument("--category-url", default=DEFAULT_CATEGORY_URL)
    parser.add_argument("--page-param", default="pg")

    args = parser.parse_args()
    if args.pages < 1:
        raise SystemExit("--pages must be >= 1")
    if args.records_per_page < 1 or args.records_per_page > 50:
        raise SystemExit("--records-per-page must be between 1 and 50")
    return args


def main() -> None:
    args = parse_args()

    if args.mode == "api":
        records = crawl_api_keyword(args)
    else:
        records = crawl_html_category(args)

    write_csv(records, args.output)
    print(f"Done. rows={len(records)} csv={args.output} images={args.image_dir}")


if __name__ == "__main__":
    main()

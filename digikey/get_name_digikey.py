import argparse
import csv
import json
import re
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup


DEFAULT_HTML = "digikey.html"
DEFAULT_BASE_URL = "https://www.digikey.cn/zh/products"

ZERO_WIDTH_CHARS = [
    "\u200b",
    "\u200c",
    "\u200d",
    "\ufeff",
]

SKIP_NAMES = {
    "",
    "后退",
    "返回",
    "新产品",
    "查看全部",
    "View All",
    "Back",
    "New Products",
}


def clean_text(text: str | None) -> str:
    if not text:
        return ""

    for ch in ZERO_WIDTH_CHARS:
        text = text.replace(ch, "")

    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def read_html_safely(path: str | Path) -> str:
    raw = Path(path).read_bytes()
    if not raw:
        raise RuntimeError(f"HTML file is empty: {path}")

    for enc in ("utf-8", "utf-8-sig", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass

    return raw.decode("utf-8", errors="ignore")


def normalize_url(base_url: str, href: str | None) -> str:
    if not href:
        return ""
    return urljoin(base_url, href.strip())


def is_product_group_url(href: str | None) -> bool:
    return bool(
        href
        and (
            "/zh/products/category/" in href
            or "/zh/products/filter/" in href
        )
    )


def is_menu_url(href: str | None) -> bool:
    return bool(
        href
        and (
            "/zh/products/super-category/" in href
            or "/zh/products/category/" in href
            or "/zh/products/filter/" in href
        )
    )


def get_anchor_name(a_tag) -> str:
    return clean_text(a_tag.get_text(" ", strip=True))


def get_anchor_name_without_count(a_tag) -> str:
    clone = BeautifulSoup(str(a_tag), "lxml").find("a")
    if not clone:
        return get_anchor_name(a_tag)

    for span in clone.find_all("span"):
        text = clean_text(span.get_text(" ", strip=True))
        if "种货品" in text or re.search(r"\d[\d,]*", text):
            span.decompose()

    text = clean_text(clone.get_text(" ", strip=True))
    text = re.sub(r"\s*\d[\d,]*\s*(种货品|产品|products|items)\s*$", "", text, flags=re.I)
    return clean_text(text)


def direct_category_anchor(li_tag):
    for child in li_tag.find_all("a", href=True, recursive=False):
        name = get_anchor_name(child)
        if name in SKIP_NAMES:
            continue
        if is_menu_url(child.get("href")):
            return child

    for child in li_tag.find_all("a", href=True):
        if child.find_parent("li", class_="flymenu__item") is not li_tag:
            continue
        name = get_anchor_name(child)
        if name in SKIP_NAMES:
            continue
        if is_menu_url(child.get("href")):
            return child

    return None


def nearest_parent_category_li(li_tag):
    parent = li_tag.find_parent("li", class_="flymenu__item")
    while parent:
        if direct_category_anchor(parent):
            return parent
        parent = parent.find_parent("li", class_="flymenu__item")
    return None


def category_path(li_tag, base_url: str) -> list[dict]:
    path = []
    current = li_tag

    while current:
        anchor = direct_category_anchor(current)
        if anchor:
            name = get_anchor_name(anchor)
            href = normalize_url(base_url, anchor.get("href", ""))
            if name and name not in SKIP_NAMES:
                path.append({"name": name, "url": href})
        current = nearest_parent_category_li(current)

    return list(reversed(path))


def count_direct_category_children(li_tag) -> int:
    count = 0
    for child in li_tag.find_all("li", class_="flymenu__item"):
        if child.find_parent("li", class_="flymenu__item") is not li_tag:
            continue
        if direct_category_anchor(child):
            count += 1
    return count


def has_deeper_product_group(li_tag) -> bool:
    for child in li_tag.find_all("li", class_="flymenu__item"):
        if child is li_tag:
            continue
        anchor = direct_category_anchor(child)
        if not anchor:
            continue
        name = get_anchor_name(anchor)
        if name in SKIP_NAMES:
            continue
        return True
    return False


def parse_product_count(text: str) -> int | None:
    match = re.search(r"(\d[\d,]*)\s*(?:种货品|产品|products|items)?", text, flags=re.I)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def extract_count_near_anchor(a_tag) -> int | None:
    text = clean_text(a_tag.get_text(" ", strip=True))
    count = parse_product_count(text)
    if count is not None:
        return count

    li = a_tag.find_parent("li")
    if li:
        return parse_product_count(clean_text(li.get_text(" ", strip=True)))

    return None


def direct_child_lis(ul_tag) -> list:
    return [
        child
        for child in ul_tag.find_all("li", recursive=False)
    ]


def first_direct_anchor(tag):
    return tag.find("a", href=True, recursive=False)


def first_direct_ul(tag):
    return tag.find("ul", recursive=False)


def parse_main_category_containers(html: str, base_url: str) -> list[dict]:
    """Parse DigiKey's main product-index category cards.

    This is the structure shown in the screenshot:
    parent category card -> optional group category -> deepest leaf URL.
    Only leaf URLs are emitted.
    """
    soup = BeautifulSoup(html, "lxml")
    rows = []
    seen = set()

    parent_anchors = soup.select('main a[data-testid^="parent-category-container-"]')

    for parent_anchor in parent_anchors:
        container = parent_anchor.find_parent("div")
        if not container:
            continue

        level1_name = get_anchor_name_without_count(parent_anchor)
        level1_url = normalize_url(base_url, parent_anchor.get("href", ""))
        root_ul = container.find("ul", recursive=False)
        if not root_ul:
            continue

        for li in direct_child_lis(root_ul):
            anchor = first_direct_anchor(li)
            if not anchor:
                continue

            nested_ul = first_direct_ul(li)
            if nested_ul:
                level2_name = get_anchor_name_without_count(anchor)
                level2_url = normalize_url(base_url, anchor.get("href", ""))

                for child_li in direct_child_lis(nested_ul):
                    child_anchor = first_direct_anchor(child_li)
                    if not child_anchor:
                        continue

                    level3_name = get_anchor_name_without_count(child_anchor)
                    level3_url = normalize_url(base_url, child_anchor.get("href", ""))
                    if not level3_name or not level3_url:
                        continue

                    key = level3_url
                    if key in seen:
                        continue
                    seen.add(key)

                    rows.append({
                        "level1_name": level1_name,
                        "level1_url": level1_url,
                        "level2_name": level2_name,
                        "level2_url": level2_url,
                        "level3_name": level3_name,
                        "level3_url": level3_url,
                        "product_count": extract_count_near_anchor(child_anchor),
                        "is_leaf": True,
                        "depth": 3,
                        "full_path": f"{level1_name} > {level2_name} > {level3_name}",
                    })
            else:
                level3_name = get_anchor_name_without_count(anchor)
                level3_url = normalize_url(base_url, anchor.get("href", ""))
                if not level3_name or not level3_url:
                    continue

                key = level3_url
                if key in seen:
                    continue
                seen.add(key)

                rows.append({
                    "level1_name": level1_name,
                    "level1_url": level1_url,
                    "level2_name": "",
                    "level2_url": "",
                    "level3_name": level3_name,
                    "level3_url": level3_url,
                    "product_count": extract_count_near_anchor(anchor),
                    "is_leaf": True,
                    "depth": 2,
                    "full_path": f"{level1_name} > {level3_name}",
                })

    return rows


def parse_digikey_categories(html: str, base_url: str, leaves_only: bool = False):
    soup = BeautifulSoup(html, "lxml")
    rows = []
    seen = set()

    category_lis = []
    for li in soup.select("li.flymenu__item"):
        anchor = direct_category_anchor(li)
        if not anchor:
            continue
        category_lis.append((li, anchor))

    # Fallback for future markup changes: if the flyout menu classes disappear,
    # still extract category/filter links as direct one-level records.
    if not category_lis:
        for anchor in soup.select('a[href*="/zh/products/category/"], a[href*="/zh/products/filter/"]'):
            name = get_anchor_name(anchor)
            if name in SKIP_NAMES:
                continue

            url = normalize_url(base_url, anchor.get("href", ""))
            key = ("", "", name, url)
            if key in seen:
                continue
            seen.add(key)

            rows.append({
                "level1_name": name,
                "level1_url": url,
                "level2_name": "",
                "level2_url": "",
                "level3_name": "",
                "level3_url": "",
                "product_count": extract_count_near_anchor(anchor),
                "is_leaf": True,
                "depth": 1,
                "full_path": name,
            })
        return rows

    for li, anchor in category_lis:
        path = category_path(li, base_url)
        if not path:
            continue

        child_count = count_direct_category_children(li)
        is_leaf = child_count == 0
        if leaves_only and not is_leaf:
            continue

        depth = len(path)
        full_path = " > ".join(item["name"] for item in path)

        if depth == 1:
            level1 = path[0]
            level2 = {"name": "", "url": ""}
            level3 = {"name": "", "url": ""}
        elif depth == 2:
            level1 = path[0]
            level2 = {"name": "", "url": ""}
            level3 = path[1]
        else:
            level1 = path[0]
            level2 = path[1]
            level3 = path[-1]

        key = (level1["name"], level2["name"], level3["name"], level3["url"], full_path)
        if key in seen:
            continue
        seen.add(key)

        rows.append({
            "level1_name": level1["name"],
            "level1_url": level1["url"],
            "level2_name": level2["name"],
            "level2_url": level2["url"],
            "level3_name": level3["name"],
            "level3_url": level3["url"],
            "product_count": extract_count_near_anchor(anchor),
            "is_leaf": is_leaf,
            "depth": depth,
            "full_path": full_path,
        })

    return rows


def parse_digikey_category_links(html: str, base_url: str, include_parents: bool = False):
    """Extract only the deepest DigiKey category/filter URLs and infer parent paths."""
    soup = BeautifulSoup(html, "lxml")
    rows = []
    seen = set()

    for anchor in soup.select('a[href*="/zh/products/category/"], a[href*="/zh/products/filter/"]'):
        name = get_anchor_name(anchor)
        if name in SKIP_NAMES:
            continue

        url = normalize_url(base_url, anchor.get("href", ""))
        current_li = anchor.find_parent("li", class_="flymenu__item")
        path = category_path(current_li, base_url) if current_li else []

        if not path or path[-1]["url"] != url:
            path.append({"name": name, "url": url})

        deduped_path = []
        for item in path:
            if deduped_path and deduped_path[-1]["url"] == item["url"]:
                continue
            deduped_path.append(item)
        path = deduped_path

        depth = len(path)
        full_path = " > ".join(item["name"] for item in path)
        is_leaf = True
        if current_li:
            is_leaf = not has_deeper_product_group(current_li)

        if not include_parents and not is_leaf:
            continue

        if depth == 1:
            level1 = path[0]
            level2 = {"name": "", "url": ""}
            level3 = {"name": "", "url": ""}
        elif depth == 2:
            level1 = path[0]
            level2 = {"name": "", "url": ""}
            level3 = path[1]
        else:
            level1 = path[0]
            level2 = path[1]
            level3 = path[-1]

        key = (url, full_path)
        if key in seen:
            continue
        seen.add(key)

        rows.append({
            "level1_name": level1["name"],
            "level1_url": level1["url"],
            "level2_name": level2["name"],
            "level2_url": level2["url"],
            "level3_name": level3["name"],
            "level3_url": level3["url"],
            "product_count": extract_count_near_anchor(anchor),
            "is_leaf": is_leaf,
            "depth": depth,
            "full_path": full_path,
        })

    return dedupe_rows_by_url(rows)


def row_target_url(row: dict) -> str:
    return row.get("level3_url") or row.get("level2_url") or row.get("level1_url") or ""


def row_quality_score(row: dict) -> tuple:
    # Prefer paths that carry more parent context. Then prefer shorter URLs
    # because DigiKey sometimes repeats a category with long query strings.
    url = row_target_url(row)
    return (
        int(row.get("depth") or 0),
        1 if row.get("level2_name") else 0,
        -len(url),
    )


def dedupe_rows_by_url(rows: list[dict]) -> list[dict]:
    best_by_url = {}
    order = []

    for row in rows:
        url = row_target_url(row)
        if not url:
            continue

        if url not in best_by_url:
            best_by_url[url] = row
            order.append(url)
            continue

        if row_quality_score(row) > row_quality_score(best_by_url[url]):
            best_by_url[url] = row

    return [best_by_url[url] for url in order]


def save_csv(rows, output_csv: str | Path):
    fieldnames = [
        "level1_name",
        "level1_url",
        "level2_name",
        "level2_url",
        "level3_name",
        "level3_url",
        "product_count",
        "is_leaf",
        "depth",
        "full_path",
    ]

    with Path(output_csv).open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def save_jsonl(rows, output_jsonl: str | Path):
    with Path(output_jsonl).open("w", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")


def save_tree_json(rows, output_tree: str | Path):
    tree = {}

    for row in rows:
        l1 = row["level1_name"]
        l2 = row["level2_name"] if row["level2_name"] else "_DIRECT_"
        l3 = row["level3_name"]

        tree.setdefault(l1, {
            "url": row["level1_url"],
            "children": {},
        })

        if not l3:
            tree[l1]["is_leaf"] = row["is_leaf"]
            tree[l1]["product_count"] = row["product_count"]
            continue

        tree[l1]["children"].setdefault(l2, {
            "url": row["level2_url"],
            "children": [],
        })

        tree[l1]["children"][l2]["children"].append({
            "name": l3,
            "url": row["level3_url"],
            "product_count": row["product_count"],
            "is_leaf": row["is_leaf"],
            "depth": row["depth"],
            "full_path": row["full_path"],
        })

    with Path(output_tree).open("w", encoding="utf-8") as file:
        json.dump(tree, file, ensure_ascii=False, indent=2)


def print_debug_info(html: str):
    soup = BeautifulSoup(html, "lxml")
    all_category_links = soup.select('a[href*="/zh/products/category/"], a[href*="/zh/products/filter/"]')
    flymenu_items = soup.select("li.flymenu__item")
    direct_items = [li for li in flymenu_items if direct_category_anchor(li)]

    print("Debug info:")
    print(f"category links: {len(all_category_links)}")
    print(f"flymenu items: {len(flymenu_items)}")
    print(f"category flymenu items: {len(direct_items)}")

    print("\nFirst 20 category links:")
    for i, anchor in enumerate(all_category_links[:20], start=1):
        print(f"{i}. {get_anchor_name(anchor)} | {anchor.get('href', '')}")


def print_preview(rows, limit=30):
    print()
    print(f"Preview {min(limit, len(rows))} rows:")

    for i, row in enumerate(rows[:limit], start=1):
        print(
            f"{i}. {row['full_path']} | "
            f"leaf={row['is_leaf']} | "
            f"count={row['product_count']} | "
            f"url={row['level3_url'] or row['level1_url']}"
        )


def main():
    parser = argparse.ArgumentParser(
        description="Parse local DigiKey products HTML and extract category names, hierarchy, and URLs."
    )
    parser.add_argument("--html", default=DEFAULT_HTML, help="Local DigiKey HTML file path.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Base URL for relative category links.")
    parser.add_argument("--output-csv", default="digikey_categories.csv")
    parser.add_argument("--output-jsonl", default="digikey_categories.jsonl")
    parser.add_argument("--output-tree", default="digikey_categories_tree.json")
    parser.add_argument("--include-parents", action="store_true", help="Also output parent categories in flymenu fallback mode.")
    parser.add_argument("--force-flymenu", action="store_true", help="Parse the top flyout menu instead of main category cards.")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    print(f"Reading local HTML: {args.html}")
    html = read_html_safely(args.html)

    if args.debug:
        print_debug_info(html)
        print()

    print("Parsing DigiKey categories...")
    rows = []
    if not args.force_flymenu:
        rows = parse_main_category_containers(html=html, base_url=args.base_url)
        if rows:
            print("Parser mode: main category cards")

    if not rows:
        print("Parser mode: flyout menu fallback")
        rows = parse_digikey_category_links(
            html=html,
            base_url=args.base_url,
            include_parents=args.include_parents,
        )

    print(f"Extracted categories: {len(rows)}")

    save_csv(rows, args.output_csv)
    save_jsonl(rows, args.output_jsonl)
    save_tree_json(rows, args.output_tree)

    print()
    print("Output complete:")
    print(f"CSV:   {args.output_csv}")
    print(f"JSONL: {args.output_jsonl}")
    print(f"TREE:  {args.output_tree}")

    print_preview(rows)


if __name__ == "__main__":
    main()

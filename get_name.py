import argparse
import csv
import json
import re
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup


DEFAULT_BASE_URL = "https://www.mouser.cn/electronic-components/"


ZERO_WIDTH_CHARS = [
    "\u200b",  # zero width space
    "\u200c",
    "\u200d",
    "\ufeff",
]


def clean_text(text: str) -> str:
    """
    清洗文本：
    1. 去掉零宽字符
    2. 替换 HTML 不间断空格
    3. 合并连续空白
    """
    if not text:
        return ""

    for ch in ZERO_WIDTH_CHARS:
        text = text.replace(ch, "")

    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def read_html_safely(path: str) -> str:
    """
    自动尝试多种编码读取 HTML。
    """
    raw = Path(path).read_bytes()

    for enc in ["utf-8", "utf-8-sig", "gb18030", "gbk"]:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass

    return raw.decode("utf-8", errors="ignore")


def get_anchor_name_without_count(a_tag) -> str:
    """
    提取分类名称，不包含 stat-count 里的产品数量。

    例如：
    <a>
        PIN 二极管
        <span class="stat-count">(603 产品s)</span>
    </a>

    返回：
    PIN 二极管
    """
    parts = []

    for child in a_tag.contents:
        if getattr(child, "name", None):
            classes = child.get("class") or []
            if "stat-count" in classes:
                continue
            parts.append(child.get_text(" ", strip=True))
        else:
            parts.append(str(child))

    return clean_text(" ".join(parts))


def extract_product_count_from_anchor(a_tag):
    """
    从 <span class="stat-count"> 中提取产品数量。
    兼容：
    (603​ 产品s )
    (15,607​ 产品s )
    (603)
    """
    stat = a_tag.select_one(".stat-count")

    if stat:
        text = clean_text(stat.get_text(" ", strip=True))
    else:
        text = clean_text(a_tag.get_text(" ", strip=True))

    m = re.search(r"(\d[\d,]*)", text)
    if not m:
        return None

    return int(m.group(1).replace(",", ""))


def normalize_url(base_url: str, href: str) -> str:
    if not href:
        return ""
    return urljoin(base_url, href.strip())


def parse_mouser_categories(html: str, base_url: str, strict_third_only: bool = False):
    """
    解析 Mouser 分类。

    strict_third_only=False:
        提取所有 SearchResultsSubLevelCategory。
        如果页面中没有明确二级分类，则 level2 为空。
        适合尽可能完整拿到所有分类 URL。

    strict_third_only=True:
        只提取 h2 > h3 > a 这种明确三级结构。
        例如：
        半导体 > 无线和射频半导体 > PIN 二极管
    """
    soup = BeautifulSoup(html, "lxml")

    rows = []
    seen = set()

    panels = soup.select("main div.panel.light-grey-panel")

    for panel in panels:
        top_a = panel.select_one("a.SearchResultsTopLevelCategory")
        h2 = panel.select_one("h2.seoh2DefaultPage")

        if not top_a or not h2:
            continue

        level1_name = clean_text(h2.get_text(" ", strip=True))
        level1_url = normalize_url(base_url, top_a.get("href", ""))

        # 情况 1：明确三级结构
        # h2 一级分类 > subCategoryHeader 二级分类 > SearchResultsSubLevelCategory 三级分类
        sub_sections = panel.select("div.sub-category-section")

        if sub_sections:
            for sec in sub_sections:
                sub_a = sec.select_one("a.subCategoryHeader")
                if not sub_a:
                    continue

                level2_name = clean_text(sub_a.get_text(" ", strip=True))
                level2_url = normalize_url(base_url, sub_a.get("href", ""))

                leaf_links = sec.select("a.SearchResultsSubLevelCategory")

                for leaf_a in leaf_links:
                    level3_name = get_anchor_name_without_count(leaf_a)
                    level3_url = normalize_url(base_url, leaf_a.get("href", ""))
                    product_count = extract_product_count_from_anchor(leaf_a)

                    if not level3_name or not level3_url:
                        continue

                    key = (level1_name, level2_name, level3_name, level3_url)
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
                        "product_count": product_count,
                        "is_strict_level3": True,
                    })

        # 情况 2：没有明确二级分类
        # h2 一级分类 > SearchResultsSubLevelCategory 下级分类
        # 这些严格来说不是 h2 > h3 > a 的三级结构，但也是页面中可见的分类链接。
        else:
            if strict_third_only:
                continue

            leaf_links = panel.select("a.SearchResultsSubLevelCategory")

            for leaf_a in leaf_links:
                level3_name = get_anchor_name_without_count(leaf_a)
                level3_url = normalize_url(base_url, leaf_a.get("href", ""))
                product_count = extract_product_count_from_anchor(leaf_a)

                if not level3_name or not level3_url:
                    continue

                key = (level1_name, "", level3_name, level3_url)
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
                    "product_count": product_count,
                    "is_strict_level3": False,
                })

    return rows


def save_csv(rows, output_csv: str):
    fieldnames = [
        "level1_name",
        "level1_url",
        "level2_name",
        "level2_url",
        "level3_name",
        "level3_url",
        "product_count",
        "is_strict_level3",
    ]

    with open(output_csv, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def save_jsonl(rows, output_jsonl: str):
    with open(output_jsonl, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def save_tree_json(rows, output_tree: str):
    """
    保存树状结构。

    对于没有明确二级分类的记录，统一放到 "_DIRECT_" 下面。
    """
    tree = {}

    for row in rows:
        l1 = row["level1_name"]
        l2 = row["level2_name"] if row["level2_name"] else "_DIRECT_"

        tree.setdefault(l1, {
            "url": row["level1_url"],
            "children": {}
        })

        tree[l1]["children"].setdefault(l2, {
            "url": row["level2_url"],
            "children": []
        })

        tree[l1]["children"][l2]["children"].append({
            "name": row["level3_name"],
            "url": row["level3_url"],
            "product_count": row["product_count"],
            "is_strict_level3": row["is_strict_level3"],
        })

    with open(output_tree, "w", encoding="utf-8") as f:
        json.dump(tree, f, ensure_ascii=False, indent=2)


def print_debug_info(html: str):
    soup = BeautifulSoup(html, "lxml")

    panels = soup.select("main div.panel.light-grey-panel")
    leaf_links = soup.select("main a.SearchResultsSubLevelCategory")
    sub_headers = soup.select("main a.subCategoryHeader")
    top_headers = soup.select("main a.SearchResultsTopLevelCategory")

    print("调试信息：")
    print(f"一级分类 panel 数量: {len(panels)}")
    print(f"一级分类链接数量: {len(top_headers)}")
    print(f"二级分类 subCategoryHeader 数量: {len(sub_headers)}")
    print(f"下级分类 SearchResultsSubLevelCategory 数量: {len(leaf_links)}")

    print("\n前 10 个下级分类链接：")
    for i, a in enumerate(leaf_links[:10], start=1):
        name = get_anchor_name_without_count(a)
        count = extract_product_count_from_anchor(a)
        href = a.get("href", "")
        print(f"{i}. {name} | {count} | {href}")


def print_preview(rows, limit=30):
    print()
    print(f"前 {min(limit, len(rows))} 条预览：")

    for i, row in enumerate(rows[:limit], start=1):
        if row["level2_name"]:
            path = f"{row['level1_name']} > {row['level2_name']} > {row['level3_name']}"
        else:
            path = f"{row['level1_name']} > {row['level3_name']}"

        print(
            f"{i}. {path} | "
            f"{row['product_count']} | "
            f"{row['level3_url']}"
        )


def main():
    parser = argparse.ArgumentParser(
        description="解析本地 Mouser HTML，提取分类名称、层级和 URL"
    )

    parser.add_argument(
        "--html",
        required=True,
        help="本地 HTML 文件路径，例如 mouser1.html"
    )

    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="用于拼接相对链接的基础 URL"
    )

    parser.add_argument(
        "--output-csv",
        default="mouser_categories_fixed.csv",
        help="输出 CSV 文件"
    )

    parser.add_argument(
        "--output-jsonl",
        default="mouser_categories_fixed.jsonl",
        help="输出 JSONL 文件"
    )

    parser.add_argument(
        "--output-tree",
        default="mouser_categories_tree_fixed.json",
        help="输出树状 JSON 文件"
    )

    parser.add_argument(
        "--strict-third-only",
        action="store_true",
        help="只提取明确的 h2 > h3 > a 三级结构"
    )

    parser.add_argument(
        "--debug",
        action="store_true",
        help="打印调试信息"
    )

    args = parser.parse_args()

    print(f"正在读取本地 HTML: {args.html}")
    html = read_html_safely(args.html)

    if args.debug:
        print_debug_info(html)
        print()

    print("正在解析 Mouser 分类...")

    rows = parse_mouser_categories(
        html=html,
        base_url=args.base_url,
        strict_third_only=args.strict_third_only,
    )

    print(f"提取到分类数量: {len(rows)}")

    save_csv(rows, args.output_csv)
    save_jsonl(rows, args.output_jsonl)
    save_tree_json(rows, args.output_tree)

    print()
    print("输出完成：")
    print(f"CSV:   {args.output_csv}")
    print(f"JSONL: {args.output_jsonl}")
    print(f"TREE:  {args.output_tree}")

    print_preview(rows)


if __name__ == "__main__":
    main()
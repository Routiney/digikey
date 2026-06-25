from playwright.sync_api import sync_playwright

url = "https://www.digikey.cn/zh/products"

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()

    page.goto(url, wait_until="networkidle")

    html = page.content()

    with open("digikey.html", "w", encoding="utf-8") as f:
        f.write(html)

    browser.close()
import base64
import json
import os
import re
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ----------------------------
# Settings you can edit
# ----------------------------

CATALOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog.json")
BASE_URL = "https://evike.com"

# Which categories to sync daily (keys from CATEGORIES below)
# Example: Weapons + Tactical/Apparel
CATEGORY_KEYS_TO_SYNC = ["1", "3"]

# How many category pages to scan per category
MAX_PAGES_PER_CATEGORY = 3

# Small delay between product detail fetches (be nice, avoid bursts)
DETAIL_FETCH_DELAY_SEC = 0.5

CATEGORIES = {
    "1": {"k": "rifle", "l": "Airsoft Guns", "url": "https://evike.com/shop/21/"},
    "2": {"k": "parts", "l": "Parts & Accessories", "url": "https://evike.com/shop/28/"},
    "3": {"k": "tactical", "l": "Tactical & Apparel", "url": "https://evike.com/shop/30/"},
}

# Zyte API
ZYTE_API_URL = "https://api.zyte.com/v1/extract"
ZYTE_API_KEY = os.environ.get("ZYTE_API_KEY")  # set in GitHub Actions secret


# ----------------------------
# Helpers
# ----------------------------

def fetch_html(url: str) -> str:
    """Download rendered HTML using Zyte API."""
    if not ZYTE_API_KEY:
        raise RuntimeError("Missing ZYTE_API_KEY environment variable (set it in GitHub Actions secrets).")

    auth = base64.b64encode(f"{ZYTE_API_KEY}:".encode()).decode()
    r = requests.post(
        ZYTE_API_URL,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
        json={"url": url, "browserHtml": True},
        timeout=90,
    )
    r.raise_for_status()
    data = r.json()
    return data.get("browserHtml") or ""


def load_catalog():
    if os.path.exists(CATALOG_FILE):
        with open(CATALOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else data.get("categories", [])
    return []


def save_catalog(data):
    with open(CATALOG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _extract_jsonld_objects(soup: BeautifulSoup):
    """Return a list of dict/list objects decoded from JSON-LD scripts."""
    objs = []
    for tag in soup.select("script[type='application/ld+json']"):
        txt = (tag.string or "").strip()
        if not txt:
            continue
        try:
            loaded = json.loads(txt)
            objs.append(loaded)
        except Exception:
            # Some pages include invalid JSON-LD; ignore
            continue
    return objs


def _walk_json(obj):
    """Yield dict nodes when walking arbitrarily nested JSON."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_json(v)
    elif isinstance(obj, list):
        for it in obj:
            yield from _walk_json(it)


def _normalize_stock(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    if "instock" in v or "in stock" in v:
        return "In Stock"
    if "outofstock" in v or "out of stock" in v:
        return "Out of Stock"
    return None


# ----------------------------
# Scrapers
# ----------------------------

def scrape_category(start_url, max_pages=3):
    """Scan category listing pages and return {prod_id: basic_item}."""
    found = {}

    for page_num in range(1, max_pages + 1):
        url = f"{start_url}?page={page_num}"
        print(f"Fetching category page {page_num}: {url}")

        html = fetch_html(url)

print("HTML length:", len(html))
print("Found /products/ links:", html.count("/products/"))

soup = BeautifulSoup(html, "html.parser")
links = soup.select("a[href*='/products/']")
        if not html:
            print("  No HTML returned.")
            break

        soup = BeautifulSoup(html, "html.parser")
        links = soup.select("a[href*='/products/']")
        new_on_page = 0

        for a in links:
            href = a.get("href", "")
            parts = [part for part in href.split("/") if part]
            if "products" not in parts:
                continue
            idx = parts.index("products")
            if idx + 1 >= len(parts) or not parts[idx + 1].isdigit():
                continue

            prod_id = int(parts[idx + 1])
            name = a.get_text(" ", strip=True)
            # Skip non-product / category-like links that sometimes appear in grids
bad_names = {"airsoft rpgs"}
if name.strip().lower() in bad_names:
    continue
            if not name or len(name) < 4 or prod_id in found:
                continue

            price = 0.0
            img_url = ""
            card = a.find_parent(["div", "li", "article", "tr"])
            if card:
                m = re.search(r"\$\s*([\d,]+\.\d{2})", card.get_text(" ", strip=True))
                if m:
                    price = float(m.group(1).replace(",", ""))
                img = card.find("img")
                if img:
                    src = img.get("data-src") or img.get("src") or ""
                    if src and "blank" not in src.lower():
                        img_url = urljoin(BASE_URL, src)

            item = {
                "id": prod_id,
                "n": name,
                "p": price,
                "c": "#2b2e2a",
                "url": f"{BASE_URL}/products/{prod_id}/",
            }
            if img_url:
                item["image"] = img_url

            found[prod_id] = item
            new_on_page += 1

        print(f"  Found {new_on_page} products on page {page_num}.")
        if new_on_page == 0:
            break

        time.sleep(1.0)

    return found


def scrape_product_details(product_url: str) -> dict:
    """Fetch a product page and extract stock/photos/description/details (+ price if found)."""
    html = fetch_html(product_url)
    soup = BeautifulSoup(html, "html.parser")

    out = {
        "stock": None,        # "In Stock" / "Out of Stock"
        "photos": [],         # list[str]
        "description": None,  # str
        "details": {},        # dict[str,str]
        "p": None,            # optional float (overwrite if found)
    }

    # 1) Try JSON-LD (most reliable when present)
    jsonlds = _extract_jsonld_objects(soup)
    for root in jsonlds:
        for node in _walk_json(root):
            # Product node often has @type: Product
            t = node.get("@type")
            if isinstance(t, list):
                is_product = any(str(x).lower() == "product" for x in t)
            else:
                is_product = str(t).lower() == "product"

            if not is_product:
                continue

            # Description
            if not out["description"] and isinstance(node.get("description"), str):
                out["description"] = node["description"].strip()

            # Images
            img = node.get("image")
            if isinstance(img, str):
                out["photos"].append(img)
            elif isinstance(img, list):
                out["photos"].extend([x for x in img if isinstance(x, str)])

            # Offers (price + availability)
            offers = node.get("offers")
            for offers_node in _walk_json(offers):
                avail = offers_node.get("availability")
                s

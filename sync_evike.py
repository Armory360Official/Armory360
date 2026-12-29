import base64
import json
import os
import re
import time
from collections import deque
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ----------------------------
# CONFIG
# ----------------------------
BASE_URL = "https://evike.com"
CATALOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog.json")

ZYTE_API_URL = "https://zyte.com"
ZYTE_API_KEY = os.environ.get("ZYTE_API_KEY")

HUBS = [
    {"k": "weapons", "l": "Weapons / Airsoft Guns", "url": "https://evike.com"},
    {"k": "tactical", "l": "Tactical / Apparel", "url": "https://evike.com"},
]

# Safety limits to protect Zyte credits and GitHub Actions runtime
DISCOVERY_MAX_PAGES_PER_HUB = int(os.environ.get("DISCOVERY_MAX_PAGES_PER_HUB", "30"))
MAX_PAGINATION_PAGES_PER_CATEGORY = int(os.environ.get("MAX_PAGINATION_PAGES_PER_CATEGORY", "10"))
MAX_PRODUCTS_PER_HUB = int(os.environ.get("MAX_PRODUCTS_PER_HUB", "100"))
SLEEP_SECONDS = float(os.environ.get("SLEEP_SECONDS", "0.2"))


# ----------------------------
# Zyte API fetch
# ----------------------------
def fetch_html(url: str) -> str:
    if not ZYTE_API_KEY:
        raise RuntimeError("Missing ZYTE_API_KEY env var (add it as a GitHub Actions secret).")

    auth = base64.b64encode(f"{ZYTE_API_KEY}:".encode("utf-8")).decode("utf-8")
    r = requests.post(
        ZYTE_API_URL,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
        json={"url": url, "browserHtml": True},
        timeout=90,
    )
    r.raise_for_status()
    return (r.json().get("browserHtml") or "").strip()


# ----------------------------
# Helpers
# ----------------------------
def same_site(url: str) -> bool:
    try:
        return urlparse(url).netloc.lower().endswith("evike.com")
    except Exception:
        return False


def normalize_url(u: str) -> str:
    u = u.split("#", 1)[0]
    parsed = urlparse(u)
    if parsed.query:
        return u
    return u.rstrip("/") + "/"


def looks_like_category(url: str) -> bool:
    if "/products/" in url:
        return False
    parsed = urlparse(url)
    path = parsed.path.lower()
    query = parsed.query.lower()

    if "cpath=" in query:
        return True
    if path in ("/", ""):
        return False

    return any(
        seg in path
        for seg in ["/shop/", "/c/", "/airsoft-", "/tactical-", "/gear", "/apparel", "/guns", "/knives", "/grenades"]
    )


def extract_links(html: str, base: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        if not href:
            continue
        absu = urljoin(base, href)
        if not same_site(absu):
            continue
        out.append(normalize_url(absu))
    return out


def extract_product_ids_from_html(html: str) -> set[int]:
    ids = set()
    for m in re.finditer(r"/products/(\d{3,})/", html):
        try:
            ids.add(int(m.group(1)))
        except Exception:
            pass
    return ids


def extract_jsonld_objects(soup: BeautifulSoup) -> list[dict]:
    objs = []
    for tag in soup.select("script[type='application/ld+json']"):
        txt = (tag.get_text() or "").strip()
        if not txt:
            continue
        try:
            data = json.loads(txt)
            if isinstance(data, list):
                objs.extend([x for x in data if isinstance(x, dict)])
            elif isinstance(data, dict):
                objs.append(data)
        except Exception:
            continue
    return objs


def pick_product_jsonld(objs: list[dict]) -> dict | None:
    for o in objs:
        t = o.get("@type")
        if t == "Product" or (isinstance(t, list) and "Product" in t):
            return o
    for o in objs:
        graph = o.get("@graph")
        if isinstance(graph, list):
            for g in graph:
                if isinstance(g, dict):
                    t = g.get("@type")
                    if t == "Product" or (isinstance(t, list) and "Product" in t):
                        return g
    return None


def availability_to_stock(v: str | None) -> str | None:
    if not v:
        return None
    s = str(v).lower()
    if "instock" in s:
        return "In Stock"
    if "outofstock" in s or "preorder" in s or "pre-order" in s:
        return "Out of Stock"
    return None


# ----------------------------
# Crawl & Scrape
# ----------------------------
def discover_category_pages(hub_url: str) -> list[str]:
    seen = set()
    q = deque([normalize_url(hub_url)])
    categories = set()

    while q and len(seen) < DISCOVERY_MAX_PAGES_PER_HUB:
        url = q.popleft()
        if url in seen:
            continue
        seen.add(url)

        try:
            html = fetch_html(url)
        except Exception as e:
            print(f"Failed fetching discovery page {url}: {e}")
            continue

        if not html:
            continue

        if looks_like_category(url):
            categories.add(url)

        for link in extract_links(html, url):
            if link not in seen and looks_like_category(link):
                q.append(link)

        time.sleep(SLEEP_SECONDS)

    return sorted(categories)


def scrape_category_for_products(category_url: str) -> dict[int, dict]:
    found: dict[int, dict] = {}
    sep = "&" if "?" in category_url else "?"

    for page_num in range(1, MAX_PAGINATION_PAGES_PER_CATEGORY + 1):
        page_url = f"{category_url}{sep}page={page_num}"
        try:
            html = fetch_html(page_url)
        except Exception as e:
            print(f"Failed fetching category page {page_url}: {e}")
            break

        if not html:
            break

        ids = extract_product_ids_from_html(html)
        new_count = 0
        for pid in ids:
            if pid not in found:
                found[pid] = {
                    "id": pid,
                    "url": f"{BASE_URL}/products/{pid}/",
                }
                new_count += 1

        if new_count == 0:
            break

        time.sleep(SLEEP_SECONDS)

    return found


def scrape_product_details(pid: int, url: str) -> dict | None:
    try:
        html = fetch_html(url)
    except Exception as e:
        print(f"Failed fetching product {pid}: {e}")
        return None

    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    jsonld = pick_product_jsonld(extract_jsonld_objects(soup))

    name = None
    price = 0.0
    stock = None

    if jsonld:
        name = jsonld.get("name")
        offers = jsonld.get("offers")
        if isinstance(offers, list) and offers:
            offers = offers[0]
        if isinstance(offers, dict):
            raw_price = offers.get("price") or offers.get("lowPrice")
            try:
                price = float(raw_price)
            except (TypeError, ValueError):
                price = 0.0
            stock = availability_to_stock(offers.get("availability"))

    # Fallback title if JSON-LD is missing
    if not name:
        h1 = soup.select_one("h1")
        if h1:
            name = h1.get_text(strip=True)

    if not name:
        return None

    # Default color badge (green if in stock, dark gray otherwise)
    color = "#2e7d32" if stock == "In Stock" else "#2b2e2a"

    return {
        "id": pid,
        "n": name,
        "p": price,
        "c": color,
        "url": url,
    }


def main():
    # Load existing items to avoid re-fetching unchanged products if desired
    existing_items: dict[int, dict] = {}
    if os.path.exists(CATALOG_FILE):
        try:
            with open(CATALOG_FILE, "r", encoding="utf-8") as f:
                old_data = json.load(f)
                for group in old_data:
                    for item in group.get("i", []):
                        if "id" in item:
                            existing_items[int(item["id"])] = item
        except Exception as e:
            print(f"Could not read existing catalog.json: {e}")

    catalog_output = []

    for hub in HUBS:
        print(f"Discovering categories for {hub['l']}...")
        categories = discover_category_pages(hub["url"])
        print(f"Found {len(categories)} categories.")

        hub_products: dict[int, dict] = {}
        for cat_url in categories:
            if len(hub_products) >= MAX_PRODUCTS_PER_HUB:
                break
            found = scrape_category_for_products(cat_url)
            hub_products.update(found)

        items = []
        for pid, base_info in list(hub_products.items())[:MAX_PRODUCTS_PER_HUB]:
            print(f"Scraping product {pid}...")
            details = scrape_product_details(pid, base_info["url"])
            if details:
                items.append(details)
            elif pid in existing_items:
                items.append(existing_items[pid])
            time.sleep(SLEEP_SECONDS)

        catalog_output.append({
            "k": hub["k"],
            "l": hub["l"],
            "i": items,
        })

    with open(CATALOG_FILE, "w", encoding="utf-8") as f:
        json.dump(catalog_output, f, indent=2, ensure_ascii=False)
    print(f"Saved catalog to {CATALOG_FILE}")


if __name__ == "__main__":
    main()

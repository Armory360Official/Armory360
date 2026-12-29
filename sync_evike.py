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
BASE_URL = "https://www.evike.com"
CATALOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog.json")

ZYTE_API_URL = "https://api.zyte.com/v1/extract"
ZYTE_API_KEY = os.environ.get("ZYTE_API_KEY")  # set as GitHub Actions secret

# Hub pages you provided
HUBS = [
    {"k": "weapons", "l": "Weapons / Airsoft Guns", "url": "https://www.evike.com/airsoft-guns/"},
    {"k": "tactical", "l": "Tactical / Apparel", "url": "https://www.evike.com/airsoft-tactical-gear-apparel/"},
]

# Limits (keep sane so Actions doesn’t run forever)
DISCOVERY_MAX_PAGES_PER_HUB = int(os.environ.get("DISCOVERY_MAX_PAGES_PER_HUB", "200"))
MAX_PAGINATION_PAGES_PER_CATEGORY = int(os.environ.get("MAX_PAGINATION_PAGES_PER_CATEGORY", "50"))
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
    return u.rstrip("/") + "/"

def looks_like_category(url: str) -> bool:
    # We treat these as category-ish pages to crawl for products and more subcategories.
    # (Evike uses many patterns; keep it broad but exclude product pages.)
    if "/products/" in url:
        return False
    path = urlparse(url).path.lower()
    if path in ("/", ""):
        return False
    # common category patterns
    return any(seg in path for seg in ["/shop/", "/c/", "/airsoft-", "/tactical-", "/gear", "/apparel", "/guns", "/knives", "/grenades"])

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
    # Find /products/<id>/ occurrences anywhere in the HTML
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
    # Try to find Product schema
    for o in objs:
        t = o.get("@type")
        if t == "Product":
            return o
        if isinstance(t, list) and "Product" in t:
            return o
    # Sometimes it's nested in @graph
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
    # schema.org URLs often end with InStock / OutOfStock etc.
    if "instock" in s:
        return "In Stock"
    if "outofstock" in s:
        return "Out of Stock"
    if "preorder" in s or "pre-order" in s:
        return "Out of Stock"
    return None


# ----------------------------
# Crawl/discovery
# ----------------------------
def discover_category_pages(hub_url: str) -> list[str]:
    """
    BFS crawl starting at hub_url, collecting category-like pages.
    We stop after DISCOVERY_MAX_PAGES_PER_HUB pages to avoid infinite crawling.
    """
    seen = set()
    q = deque([normalize_url(hub_url)])
    categories = set()

    while q and len(seen) < DISCOVERY_MAX_PAGES_PER_HUB:
        url = q.popleft()
        if url in seen:
            continue
        seen.add(url)

        html = fetch_html(url)
        if not html:
            continue

        if looks_like_category(url):
            categories.add(url)

        for link in extract_links(html, url):
            if link in seen:
                continue
            if looks_like_category(link):
                q.append(link)

        time.sleep(SLEEP_SECONDS)

    return sorted(categories)

def scrape_category_for_products(category_url: str) -> dict[int, dict]:
    """
    Paginate category_url?page=1..N until a page yields 0 new product IDs.
    Returns a dict of product_id -> base item info (url only at this stage).
    """
    found: dict[int, dict] = {}
    for page_num in range(1, MAX_PAGINATION_PAGES_PER_CATEGORY + 1):
        page_url = f"{category_url}?page={page_num}"
        html = fetch_html(page_url)
        if not html:
            break

        ids = extract_product_ids_from_html(html)
        new = 0
        for pid in ids:
            if pid not in found:
                found[pid] = {
                    "id": pid,
                    "url": f"{BASE_URL}/products/{pid}/",
          

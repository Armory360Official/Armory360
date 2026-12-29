import base64
import json
import os
import re
import time
from collections import deque
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

BASE_DOMAIN = "evike.com"
BASE_URL = "https://evike.com"

CATALOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog.json")

ZYTE_API_URL = "https://api.zyte.com/v1/extract"
ZYTE_API_KEY = os.environ.get("ZYTE_API_KEY")

# Start from only the TOP category pages; the crawler discovers subpages automatically.
SEEDS = [
    {"k": "weapons", "l": "Weapons / Airsoft Guns", "url": "https://evike.com/shop/21/"},
    {"k": "tactical", "l": "Tactical / Apparel", "url": "https://evike.com/shop/30/"},
]

# Safety limits so you don't accidentally crawl forever.
MAX_LIST_PAGES_PER_CATEGORY = int(os.environ.get("MAX_LIST_PAGES_PER_CATEGORY", "400"))
MAX_PRODUCTS_PER_CATEGORY = int(os.environ.get("MAX_PRODUCTS_PER_CATEGORY", "20000"))
SLEEP_SECONDS = float(os.environ.get("SLEEP_SECONDS", "0.2"))


def fetch_html(url: str) -> str:
    if not ZYTE_API_KEY:
        raise RuntimeError("Missing ZYTE_API_KEY env var")

    auth = base64.b64encode(f"{ZYTE_API_KEY}:".encode("utf-8")).decode("utf-8")
    r = requests.post(
        ZYTE_API_URL,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
        json={"url": url, "browserHtml": True},
        timeout=90,
    )
    r.raise_for_status()
    return (r.json().get("browserHtml") or "")


def same_site(url: str) -> bool:
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return host == BASE_DOMAIN or host.endswith("." + BASE_DOMAIN)


def normalize_url(url: str) -> str:
    # Make absolute, drop fragments
    abs_url = urljoin(BASE_URL, url)
    abs_url, _frag = urldefrag(abs_url)
    return abs_url


def is_shop_page(url: str) -> bool:
    # Evike category/subcategory listing pages tend to be /shop/<...>/
    path = urlparse(url).path.lower()
    return path.startswith("/shop/")


def extract_links(soup: BeautifulSoup) -> list[str]:
    out = []
    for a in soup.select("a[href]"):
        href = a.get("href")
        if not href:
            continue
        u = normalize_url(href)
        if same_site(u):
            out.append(u)
    return out


def extract_product_ids_and_urls(soup: BeautifulSoup) -> dict[int, str]:
    found = {}
    for a in soup.select("a[href*='/products/']"):
        href = a.get("href") or ""
        u = normalize_url(href)
        parts = [p for p in urlparse(u).path.split("/") if p]
        if "products" in parts:
            i = parts.index("products")
            if i + 1 < len(parts) and parts[i + 1].isdigit():
                pid = int(parts[i + 1])
                found[pid] = f"{BASE_URL}/products/{pid}/"
    return found


def pick_stock_text(obj) -> str | None:
    """
    Convert schema.org availability into "In Stock"/"Out of Stock" if possible.
    """
    if not obj:
        return None
    s = str(obj).lower()
    if "instock" in s:
        return "In Stock"
    if "outofstock" in s:
        return "Out of Stock"
    return None


def first_jsonld_product(soup: BeautifulSoup) -> dict | None:
    scripts = soup.select("script[type='application/ld+json']")
    for sc in scripts:
        txt = sc.get_text(strip=True)
        if not txt:
            continue
        try:
            data = json.loads(txt)
        except Exception:
            continue

        # JSON-LD can be dict or list; and may contain @graph
        candidates = []
        if isinstance(data, dict):
            if "@graph" in data and isinstance(data["@graph"], list):
                candidates.extend(data["@graph"])
            else:
                candidates.append(data)
        elif isinstance(data, list):
            candidates.extend(data)

        for c in candidates:
            if isinstance(c, dict) and str(c.get("@type", "")).lower() == "product":
                return c
    return None


def scrape_product(product_url: str) -> dict:
    html = fetch_html(product_url)
    soup = BeautifulSoup(html, "html.parser")

    item = {}

    # Prefer JSON-LD (more stable than page selectors)
    prod = first_jsonld_product(soup)
    if prod:
        item["n"] = prod.get("name")
        item["description"] = prod.get("description")
        imgs = prod.get("image")
        if isinstance(imgs, str):
            item["photos"] = [imgs]
        elif isinstance(imgs, list):
            item["photos"] = [x for x in imgs if isinstance(x, str)]

        offers = prod.get("offers")
        if isinstance(offers, dict):
            # price
            price = offers.get("price")
            try:
                item["p"] = float(price)
            except Exception:
                pass
            # availability -> stock
            stock = pick_stock_text(offers.get("availability"))
            if stock:
                item["stock"] = stock

    # Fallbacks if JSON-LD was missing/incomplete
    if "n" not in item or not item.get("n"):
        h1 = soup.select_one("h1")
        if h1:
            item["n"] = h1.get_text(" ", strip=True)

    # Fallback stock detection by text (best-effort)
    if not item.get("stock"

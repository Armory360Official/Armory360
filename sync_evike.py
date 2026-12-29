import base64
import json
import os
import re
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ----------------------------
# Config
# ----------------------------
BASE_URL = "https://evike.com"
CATALOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog.json")

ZYTE_API_URL = "https://api.zyte.com/v1/extract"
ZYTE_API_KEY = os.environ.get("ZYTE_API_KEY")  # set in GitHub Actions secret

MAX_PAGES_PER_CATEGORY = int(os.environ.get("MAX_PAGES_PER_CATEGORY", "3"))
SLEEP_BETWEEN_PAGES_SECONDS = float(os.environ.get("SLEEP_BETWEEN_PAGES_SECONDS", "1.0"))

# Put ONLY the category pages that list products (pages that contain /products/<id>/ links).
# Replace the URLs below with the exact Evike category/subcategory URLs you want.
CATEGORIES_TO_SYNC = [
    # Weapons (examples - replace with your exact product-listing pages)
    {"k": "airsoft_guns", "l": "Airsoft Guns", "url": "PASTE_AIRSOFT_GUNS_PRODUCT_LISTING_URL_HERE"},
    {"k": "grenades", "l": "Grenades", "url": "PASTE_GRENADES_PRODUCT_LISTING_URL_HERE"},
    {"k": "knives", "l": "Knives", "url": "PASTE_KNIVES_PRODUCT_LISTING_URL_HERE"},

    # Tactical apparel subsets (examples - replace with your exact product-listing pages)
    {"k": "masks", "l": "Masks", "url": "PASTE_MASKS_PRODUCT_LISTING_URL_HERE"},
    {"k": "chest_rigs", "l": "Chest Rigs", "url": "PASTE_CHEST_RIGS_PRODUCT_LISTING_URL_HERE"},
    {"k": "belts", "l": "Belts", "url": "PASTE_BELTS_PRODUCT_LISTING_URL_HERE"},
]

# If Evike pages sometimes show non-product labels you want to ignore, add them here:
BAD_NAMES = {
    "airsoft rpgs",
}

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
    data = r.json()
    return data.get("browserHtml") or ""


# ----------------------------
# Catalog read/write
# ----------------------------
def load_catalog():
    if os.path.exists(CATALOG_FILE):
        with open(CATALOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # Your catalog.json is a list at the top level (like you pasted)
            if isinstance(data, list):
                return data
            # If it was ever stored as an object, still handle it
            if isinstance(data, dict) and isinstance(data.get("categories"), list):
                return data["categories"]
    return []

def save_catalog(categories_list):
    with open(CATALOG_FILE, "w", encoding="utf-8") as f:
        json.dump(categories_list, f, indent=2, ensure_ascii=False)


# ----------------------------
# Scraping
# ----------------------------
def scrape_category(start_url, max_pages=3):
    found = {}

    for page_num in range(1, max_pages + 1):
        url = f"{start_url}?page={page_num}"
        print(f"Fetching category page {page_num}: {url}")

        html = fetch_html(url)
        print("  HTML length:", len(html))
        print("  Found /products/ links:", html.count("/products/"))

        if not html:
            print("  Empty HTML returned; stopping this category.")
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
            if not name or len(name) < 4:
                continue
            if name.strip().lower() in BAD_NAMES:
                continue
            if prod_id in found:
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

        print(f"  New products found on page {page_num}: {new_on_page}")
        if new_on_page == 0:
            break

        time.sleep(SLEEP_BETWEEN_PAGES_SECONDS)

    return found


# ----------------------------
# Main (non-interactive)
# ----------------------------
def main():
    print("\n=== Evike Catalog Sync (Zyte API, Auto) ===")

    # Refuse to run if placeholders weren't replaced
    for cat in CATEGORIES_TO_SYNC:
        if not cat["url"].startswith("http"):
            raise RuntimeError(
                f"CATEGORIES_TO_SYNC has a placeholder URL for '{cat['l']}'. "
                f"Edit sync_evike.py and paste the real Evike category URL."
            )

    catalog = load_catalog()

    for cat in CATEGORIES_TO_SYNC:
        print(f"\n--- Syncing category: {cat['l']} ---")
        live_items = scrape_category(cat["url"], max_pages=MAX_PAGES_PER_CATEGORY)

        if not live_items:
            print("  0 items returned; leaving this category as-is.")
            continue

        existing = next((c for c in catalog if c.get("k") == cat["k"]), None)
        old_map = {item["id"]: item for item in (existing.get("i", []) if existing else [])}

        merged = []
        added = 0

        for prod_id, fresh in live_items.items():
            if prod_id in old_map:
                kept = old_map[prod_id]
                kept["n"] = fresh["n"]
                if fresh["p"] > 0:
                    kept["p"] = fresh["p"]
                if fresh.get("image"):
                    kept["image"] = fresh["image"]
                merged.append(kept)
            else:
                merged.append(fresh)
                added += 1

        removed = len(set(old_map.keys()) - set(live_items.keys()))

        if existing:
            existing["l"] = cat["l"]
            existing["i"] = merged
        else:
            catalog.append({"k": cat["k"], "l": cat["l"], "i": merged})

        save_catalog(catalog)
        print(f"  Active items: {len(merged)} | Added: {added} | Removed: {removed}")

    print(f"\nAll done. Saved: {CATALOG_FILE}")


if __name__ == "__main__":
    main()

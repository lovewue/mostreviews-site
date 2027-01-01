#!/usr/bin/env python3
"""
Build data/cache/feed_products.json from the Awin NOTHS product feed.

Why
---
Product thumbnails on the site come from the Awin feed, not from NOTHS product
pages. The feed is published to affiliates for promoting the products, so the
permission is clear, and the images are linked (Awin-hosted), never copied into
the repo — docs/ is already over GitHub Pages' 1 GB artifact limit.

Feed: Awin Create-a-Feed, advertiser Not On The High Street (programme 18484),
datafeed "Default" (37219), CSV, gzip. ~255k rows, ~130 MB compressed.
`merchant_product_id` is the NOTHS SKU — the same key Trendlist already uses.

Only the SKUs the site actually renders are kept (leaderboards, month pages,
theme picks), so the output stays small (a few hundred KB) however big the feed.

Source, in order:
  --feed PATH               a downloaded .csv.gz (or .csv)
  AWIN_FEED_URL env var     the Create-a-Feed "manual download URL"

The URL contains the Awin API key. It must only ever live in the
AWIN_FEED_URL GitHub secret — never in the repo, never in logs.

Safety, same idea as the rest of the pipeline: a feed that fails to download or
comes back implausibly small (< MIN_FEED_ROWS) changes nothing — the previous
lookup is kept and the script exits 0, so the site still builds.

A feed that is noticeably shorter than the last good one is treated the same
way. On 2 Dec 2026 a late scheduled build got a feed cut off at exactly
250,000 rows (the previous day's had 256,875); it passed the < 100k check and
63 products lost their image and picked up "Currently unavailable".

Products keep their last known image when they drop out of the feed. The feed
only lists in-stock products, so a sold-out product used to lose its picture
too. Carried-over entries are marked in_feed: false; render_site.py uses that
for the "Currently unavailable" tag and keeps them out of the gift picks.
Rendered products that have never been in the feed fall back to the main image
on their NOTHS product page (linked from NOTHS's CDN, never copied).
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
OUT_PATH = DATA_DIR / "cache" / "feed_products.json"

LEADERBOARD_DIR = DATA_DIR / "derived" / "leaderboards"
MONTHLY_DIR = DATA_DIR / "monthly"
THEMES_DIR = DATA_DIR / "derived" / "themes"
PICKS_PATH = DATA_DIR / "picks.json"

# The site renders top 100 (+ ties) on the leaderboards, top 50 (+ ties) on a
# month page, top 20 on the homepage. Keep a margin so ties and next month's
# movement are covered.
LEADERBOARD_DEPTH = 200
MONTH_DEPTH = 200

# The Default feed is ~255k rows. Anything far below that is a truncated
# download or an error page, not a real feed.
MIN_FEED_ROWS = 100_000

# Day to day the feed moves by a percent or two. A feed under this share of
# the last good one is a truncated download, not a smaller catalogue.
MIN_SHARE_OF_PREVIOUS = 0.97
# A row count that lands exactly on a round number is a cap being hit
# (2 Dec 2026: exactly 250,000).
SUSPECT_ROW_MULTIPLE = 50_000
# Set FEED_ACCEPT_SHORT=1 to accept a short feed on purpose (e.g. NOTHS really
# did shrink the catalogue).
ACCEPT_SHORT_ENV = "FEED_ACCEPT_SHORT"
# A short feed still updates every product it contains; products missing from
# it keep their previous entry untouched, because missing may only mean cut
# off. If a later feed (at least this many hours on) is short by about the same
# amount, the catalogue really has shrunk and that feed is accepted in full.
SHORT_CONFIRM_HOURS = 20

# Fallback images from NOTHS product pages, for rendered products that have
# never appeared in the feed. Capped per run; found images are kept, so the
# list shrinks to near nothing after the first run.
MAX_NOTHS_IMAGE_LOOKUPS = 200

LEGACY_IMAGE_HOST = "assets-notonthehighstreet-com.s3.eu-west-1.amazonaws.com"
CURRENT_IMAGE_HOST = "cdn.notonthehighstreet.com"

csv.field_size_limit(10**8)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _load(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def product_path(url: str) -> str:
    """'https://www.notonthehighstreet.com/wue/product/x?utm=..' -> 'wue/product/x'"""
    u = (url or "").split("?")[0].split("#")[0].strip()
    if "notonthehighstreet.com/" in u:
        u = u.split("notonthehighstreet.com/", 1)[1]
    return u.strip("/").lower()


# -----------------------------------------------------------------------------
# Brand pages (scripts/build_brand_pages.py)
# -----------------------------------------------------------------------------
# Brand pages show up to 12 products for each of ~3,400 trading brands: ~15k
# SKUs beyond the rest of the site. Full entries would add ~9 MB, so these go
# in a separate compact file: only the parts of the Awin thumbnail URL that
# vary, plus the price. ~2 MB. Rebuilt with the main lookup; kept unchanged
# when the feed fails.
BRAND_THUMBS_PATH = DATA_DIR / "cache" / "feed_brand_thumbs.json"
BRAND_STATS_PATH = DATA_DIR / "cache" / "brand_stats.json"
BRAND_PRODUCTS_PER_LIST = 12
AW_THUMB_PREFIX = (
    "https://images2.productserve.com/?w=200&h=200&bg=white&trim=5&t=letterbox"
    "&url=ssl%3Acdn.notonthehighstreet.com%2Ffs%2F"
)
AW_THUMB_MIDDLE = "&feedId=37219&k="


def wanted_brand_skus() -> set[str]:
    stats = (_load(BRAND_STATS_PATH) or {}).get("brands") or {}
    trading = {s for s, b in stats.items() if b.get("active") and (b.get("product_count") or 0) > 0}
    want: set[str] = set()
    for name in ("top_products_last_12_months.json", "top_products_all_time.json"):
        per_brand: dict[str, int] = {}
        for i in (_load(LEADERBOARD_DIR / name) or {}).get("items") or []:
            slug = i.get("seller_slug")
            if slug not in trading or not i.get("sku") or not (i.get("reviews") or 0):
                continue
            n = per_brand.get(slug, 0)
            if n >= BRAND_PRODUCTS_PER_LIST:
                continue
            per_brand[slug] = n + 1
            want.add(str(i["sku"]).strip())
    return want


def compact_thumb(entry: dict):
    """[kind, part, price]: kind 'a' = Awin thumb (part = '<path>|<k>'),
    'c' = NOTHS CDN original (part = path after /fs/)."""
    thumb = entry.get("thumb") or ""
    price = entry.get("price")
    if thumb.startswith(AW_THUMB_PREFIX) and AW_THUMB_MIDDLE in thumb:
        path, k = thumb[len(AW_THUMB_PREFIX):].split(AW_THUMB_MIDDLE, 1)
        return ["a", f"{path}|{k}", price]
    cdn = f"https://{CURRENT_IMAGE_HOST}/fs/"
    if thumb.startswith(cdn):
        return ["c", thumb[len(cdn):], price]
    return ["u", thumb, price]


def wanted_pick_paths() -> set[str]:
    """Product paths listed in data/picks.json (the homepage 'Featured by
    NOTHS' strip). Those products are looked up by URL, since picks.json holds
    the links from Awin's promo emails, not SKUs."""
    d = _load(PICKS_PATH) or {}
    return {product_path(i.get("url")) for i in d.get("items") or [] if i.get("url")}


_SKU_URLS: dict[str, str] = {}


def _note_url(item: dict, sku: str) -> None:
    url = (item.get("product_url") or item.get("url") or "").strip()
    if url and "notonthehighstreet.com/" in url and "/product/" in url:
        _SKU_URLS.setdefault(sku, url.split("?")[0])


def wanted_skus() -> set[str]:
    """Every SKU the site can render a row for. Also notes each SKU's NOTHS
    product URL (in _SKU_URLS) for the image fallback."""
    skus: set[str] = set()

    for path in LEADERBOARD_DIR.glob("top_products_*.json"):
        if "archive" in path.name:
            continue
        d = _load(path) or {}
        for item in (d.get("items") or [])[:LEADERBOARD_DEPTH]:
            if item.get("sku"):
                sku = str(item["sku"]).strip()
                skus.add(sku)
                _note_url(item, sku)

    for path in MONTHLY_DIR.glob("*/top_products.json"):
        d = _load(path) or {}
        items = d.get("items") or d.get("products") or []
        items = sorted(items, key=lambda x: -(x.get("review_count_month") or 0))
        for item in items[:MONTH_DEPTH]:
            if item.get("sku"):
                sku = str(item["sku"]).strip()
                skus.add(sku)
                _note_url(item, sku)

    for path in THEMES_DIR.glob("*.json"):
        d = _load(path) or {}
        for item in d.get("products") or []:
            if isinstance(item, dict) and item.get("sku"):
                sku = str(item["sku"]).strip()
                skus.add(sku)
                _note_url(item, sku)

    return skus


def short_feed_reason(rows: int, previous: dict) -> str | None:
    """Why this feed looks truncated, or None if it looks complete."""
    if os.environ.get(ACCEPT_SHORT_ENV, "").strip() in ("1", "true", "yes"):
        return None
    if rows % SUSPECT_ROW_MULTIPLE == 0:
        return f"exactly {rows:,} rows — looks like a cap was hit"
    prev_rows = int(previous.get("feed_rows") or 0)
    if prev_rows and rows < prev_rows * MIN_SHARE_OF_PREVIOUS:
        if short_feed_confirmed(rows, previous.get("short_feed") or {}):
            print(f"✅ {rows:,} rows matches the earlier short feed — accepting the smaller catalogue")
            return None
        return f"{rows:,} rows vs {prev_rows:,} last time (under {MIN_SHARE_OF_PREVIOUS:.0%})"
    return None


def short_feed_confirmed(rows: int, earlier: dict) -> bool:
    """True if an earlier short feed had about the same number of rows."""
    earlier_rows = int(earlier.get("rows") or 0)
    try:
        seen = datetime.fromisoformat(earlier.get("seen_at"))
    except (TypeError, ValueError):
        return False
    hours = (datetime.now(timezone.utc) - seen).total_seconds() / 3600
    return (
        hours >= SHORT_CONFIRM_HOURS
        and abs(rows - earlier_rows) <= earlier_rows * (1 - MIN_SHARE_OF_PREVIOUS)
    )


_OG_IMAGE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']'
    r'|<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']',
    re.I,
)


def noths_page_image(url: str, session) -> str | None:
    """Main product image from a NOTHS product page (og:image), or None."""
    try:
        r = session.get(url, timeout=15, allow_redirects=True)
    except Exception:  # noqa: BLE001
        return None
    if r.status_code != 200 or "/product/" not in (r.url or "").lower():
        return None
    m = _OG_IMAGE.search(r.text or "")
    img = (m.group(1) or m.group(2)) if m else ""
    img = img.replace("&amp;", "&").strip()
    if img.startswith("//"):
        img = "https:" + img
    if not img.startswith("http"):
        return None
    return img.replace(LEGACY_IMAGE_HOST, CURRENT_IMAGE_HOST)


PRODUCTS_CACHE_PATH = DATA_DIR / "cache" / "products_cache.json"


def _add_cache_urls() -> None:
    """Month pages carry no product URL; take it from the products cache."""
    d = _load(PRODUCTS_CACHE_PATH) or {}
    rows = d.get("products") if isinstance(d, dict) and "products" in d else d
    items = rows.items() if isinstance(rows, dict) else enumerate(rows or [])
    for key, rec in items:
        if isinstance(rec, dict) and (rec.get("sku") or isinstance(key, str)):
            _note_url(rec, str(rec.get("sku") or key).strip())


def noths_fallback_images(skus: list[str]) -> dict[str, dict]:
    """Lookup entries from NOTHS product pages for SKUs never seen in the feed."""
    _add_cache_urls()
    todo = [s for s in skus if s in _SKU_URLS][:MAX_NOTHS_IMAGE_LOOKUPS]
    if not todo:
        return {}
    try:
        import requests
    except ImportError:
        return {}
    session = requests.Session()
    session.headers["User-Agent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
    found: dict[str, dict] = {}
    for sku in todo:
        img = noths_page_image(_SKU_URLS[sku], session)
        if img:
            found[sku] = {
                "thumb": img,
                "image": img,
                "price": None,
                "currency": "GBP",
                "name": "",
                "url": _SKU_URLS[sku],
                "in_feed": False,
                "image_source": "noths",
            }
    print(f"   ↳ NOTHS page images: {len(found):,} found of {len(todo):,} tried "
          f"({len(skus):,} rendered SKUs have never been in the feed)")
    return found


def open_feed(feed_path: str | None, url: str | None = None, label: str = "feed"):
    """Return a text stream over the feed CSV, or None."""
    if feed_path:
        p = Path(feed_path)
        if not p.exists():
            print(f"⚠️  feed file not found: {p}")
            return None
        raw = open(p, "rb")
    else:
        url = (url if url is not None else os.environ.get("AWIN_FEED_URL", "")).strip()
        if not url:
            print(f"⚠️  {label}: no file and no URL — keeping existing data")
            return None
        try:
            import requests
        except ImportError:
            print("⚠️  requests not installed — keeping existing lookup")
            return None
        try:
            # Never print the URL: it carries the API key.
            r = requests.get(url, stream=True, timeout=(30, 600))
            if r.status_code != 200:
                print(f"⚠️  {label} download returned HTTP {r.status_code} — keeping existing data")
                return None
            tmp = tempfile.TemporaryFile()
            for chunk in r.iter_content(chunk_size=1 << 20):
                tmp.write(chunk)
            tmp.seek(0)
            raw = tmp
        except Exception as e:  # noqa: BLE001
            print(f"⚠️  {label} download failed ({type(e).__name__}) — keeping existing data")
            return None

    head = raw.read(2)
    raw.seek(0)
    stream = gzip.GzipFile(fileobj=raw) if head == b"\x1f\x8b" else raw
    return io.TextIOWrapper(stream, encoding="utf-8", newline="")


def clean_price(value: str):
    try:
        return round(float(value), 2) if value not in ("", None) else None
    except ValueError:
        return None


def row_to_entry(d: dict):
    """Feed row -> lookup entry, or None if not usable. Returns (entry, legacy_fixed)."""
    if (d.get("in_stock") or "1").strip() not in ("1", "yes", "true", "True"):
        return None, False
    thumb = (d.get("aw_image_url") or "").strip()
    image = (d.get("merchant_image_url") or "").strip()
    if not (thumb or image):
        return None, False
    # ~0.8% of the feed (2,141 of 255k on 1 Nov 2026 — older listings,
    # Wue's Friendship Knot Earrings among them) still carries NOTHS's
    # retired S3 image host. That host is dead, so Awin's resizer serves a
    # 70×70 "no image" placeholder, which is also why those products show no
    # picture in the Awin and NOTHS seller dashboards. The same path is live
    # on NOTHS's CDN. Awin's thumbnail URLs are signed, so the host can't be
    # swapped inside them; use the CDN original instead.
    legacy = LEGACY_IMAGE_HOST in image
    if legacy:
        image = image.replace(LEGACY_IMAGE_HOST, CURRENT_IMAGE_HOST)
        thumb = image
    return {
        "thumb": thumb,
        "image": image,
        "price": clean_price(d.get("search_price")),
        "currency": (d.get("currency") or "GBP").strip(),
        "name": (d.get("product_name") or "").strip(),
        "url": (d.get("merchant_deep_link") or "").strip(),
    }, legacy


# -----------------------------------------------------------------------------
# NOTHS "New, Best Selling & HC Products" feed (datafeed 100570)
# -----------------------------------------------------------------------------
# ~2,100 products NOTHS itself flags as bestsellers. Feeds the homepage
# "NOTHS bestsellers" tab. Its download URL is the main feed's URL with the
# datafeed id swapped, so no second secret is needed (AWIN_BESTSELLERS_URL
# overrides). We keep only the BESTSELLER_KEEP products with the most reviews
# in the last 12 months — NOTHS's list, ordered by our data.
MAIN_FEED_ID = "37219"
BESTSELLERS_FEED_ID = "100570"
BESTSELLER_KEEP = 24
MIN_BESTSELLER_ROWS = 200


def bestsellers_url() -> str:
    explicit = os.environ.get("AWIN_BESTSELLERS_URL", "").strip()
    if explicit:
        return explicit
    main = os.environ.get("AWIN_FEED_URL", "").strip()
    if f"/fid/{MAIN_FEED_ID}/" in main:
        return main.replace(f"/fid/{MAIN_FEED_ID}/", f"/fid/{BESTSELLERS_FEED_ID}/")
    return ""


def twelve_month_reviews() -> dict:
    d = _load(LEADERBOARD_DIR / "top_products_last_12_months.json") or {}
    return {str(i.get("sku")).strip(): (i.get("reviews") or 0) for i in d.get("items") or [] if i.get("sku")}


def build_bestsellers(feed_path: str | None):
    """[(sku, entry), ...] ordered by 12-month reviews, or None to keep the old list."""
    text = open_feed(feed_path, url=None if feed_path else bestsellers_url(), label="bestsellers feed")
    if text is None:
        return None
    reviews = twelve_month_reviews()
    rows = 0
    found = []
    try:
        for d in csv.DictReader(text):
            rows += 1
            sku = (d.get("merchant_product_id") or "").strip()
            if not reviews.get(sku):
                continue
            entry, _ = row_to_entry(d)
            if entry:
                found.append((reviews[sku], sku, entry))
    except Exception as e:  # noqa: BLE001
        print(f"⚠️  bestsellers feed could not be parsed ({type(e).__name__}) — keeping existing list")
        return None
    if rows < MIN_BESTSELLER_ROWS:
        print(f"⚠️  bestsellers feed has only {rows:,} rows — keeping existing list")
        return None
    found.sort(key=lambda x: (-x[0], x[1]))
    print(f"🏆 bestsellers feed: {rows:,} products, {len(found):,} with 12-month reviews, keeping top {BESTSELLER_KEEP}")
    return [(sku, entry) for _, sku, entry in found[:BESTSELLER_KEEP]]


def build(feed_path: str | None, bestsellers_path: str | None = None) -> int:
    skus = wanted_skus()
    pick_paths = wanted_pick_paths()
    brand_skus = wanted_brand_skus() - skus
    print(f"🔎 {len(skus):,} SKUs rendered by the site, {len(pick_paths)} featured picks, "
          f"{len(brand_skus):,} more for brand pages")

    text = open_feed(feed_path)
    if text is None:
        return 0

    products: dict[str, dict] = {}
    brand_thumbs: dict[str, list] = {}
    rows = 0
    legacy_fixed = 0
    try:
        reader = csv.DictReader(text)
        for d in reader:
            rows += 1
            sku = (d.get("merchant_product_id") or "").strip()
            if sku in brand_skus:
                entry, _ = row_to_entry(d)
                if entry:
                    brand_thumbs[sku] = compact_thumb(entry)
                continue
            if sku not in skus and (
                not pick_paths or product_path(d.get("merchant_deep_link")) not in pick_paths
            ):
                continue
            entry, legacy = row_to_entry(d)
            if not entry:
                continue
            legacy_fixed += legacy
            entry["in_feed"] = True
            products[sku] = entry
    except Exception as e:  # noqa: BLE001
        print(f"⚠️  feed could not be parsed ({type(e).__name__}) — keeping existing lookup")
        return 0

    if rows < MIN_FEED_ROWS:
        print(f"⚠️  feed has only {rows:,} rows (< {MIN_FEED_ROWS:,}) — looks truncated, keeping existing lookup")
        return 0

    previous = _load(OUT_PATH) or {}
    reason = short_feed_reason(rows, previous)
    if reason:
        print(f"⚠️  feed looks truncated: {reason} — updating the products it has, "
              f"keeping the rest as they were (set {ACCEPT_SHORT_ENV}=1 to accept it in full)")

    # Products that dropped out of the feed (sold out, or delisted) keep their
    # last known image, marked in_feed: false. Entries from before this field
    # existed were all straight from the feed.
    prev_products = previous.get("products") or {}
    carried = 0
    for sku in skus:
        if sku in products:
            continue
        old = prev_products.get(sku)
        if old and (old.get("thumb") or old.get("image")):
            entry = dict(old)
            if reason:
                products[sku] = entry
                carried += 1
                continue
            if entry.get("in_feed", True):
                entry["last_in_feed"] = previous.get("generated_at")
            entry["in_feed"] = False
            products[sku] = entry
            carried += 1

    # Newest SKUs first: they're the ones on this month's page. Oldest-first
    # spent the whole cap on long-delisted products from old months and never
    # reached November's (2 Dec 2026: cufflinks 1570628, jigsaw 1625828).
    never_seen = sorted(
        (s for s in skus if s not in products),
        key=lambda s: -int(s) if s.isdigit() else 0,
    )
    noths_images = noths_fallback_images(never_seen)
    if reason:
        # A cut-off feed can't show that a product is sold out. None means not
        # known, and render_site.py only tags False as "Currently unavailable"
        # (1 Jan 2027: 1580765 was tagged while on sale).
        for entry in noths_images.values():
            entry["in_feed"] = None
    products.update(noths_images)

    # Bestsellers: a failed or missing download keeps the previous list (and
    # its product entries), so the tab doesn't vanish because of one bad fetch.
    bestsellers = build_bestsellers(bestsellers_path)
    if bestsellers is None:
        bestseller_skus = [s for s in previous.get("bestsellers") or [] if s in prev_products]
        for s in bestseller_skus:
            products.setdefault(s, prev_products[s])
    else:
        bestseller_skus = [s for s, _ in bestsellers]
        for s, entry in bestsellers:
            entry["in_feed"] = True
            products.setdefault(s, entry)

    # Same rule for brand pages, and keep the last full row count so the next
    # feed is still compared with a complete one.
    short_feed = None
    if reason:
        for sku, thumb in (_load(BRAND_THUMBS_PATH) or {}).items():
            if sku in brand_skus:
                brand_thumbs.setdefault(sku, thumb)
        # Keep the first sighting's date while the size stays about the same,
        # so repeat builds on one day do not keep restarting the clock.
        earlier = previous.get("short_feed") or {}
        earlier_rows = int(earlier.get("rows") or 0)
        same = abs(rows - earlier_rows) <= earlier_rows * (1 - MIN_SHARE_OF_PREVIOUS)
        short_feed = earlier if earlier_rows and same else {"rows": rows, "seen_at": now_iso()}

    in_feed_count = sum(1 for e in products.values() if e.get("in_feed", True))
    payload = {
        "generated_at": now_iso(),
        "source": "awin:18484:37219",
        "feed_rows": previous.get("feed_rows") or rows if reason else rows,
        **({"short_feed": short_feed} if short_feed else {}),
        "skus_wanted": len(skus),
        "skus_matched": in_feed_count,
        "skus_carried_over": carried,
        "skus_noths_images": len(noths_images),
        "bestsellers": bestseller_skus,
        "products": dict(sorted(products.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0)),
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OUT_PATH)

    BRAND_THUMBS_PATH.write_text(
        json.dumps(dict(sorted(brand_thumbs.items())), ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    print(f"🖼️  {in_feed_count:,} of {len(skus):,} SKUs matched in a {rows:,}-row feed → {OUT_PATH.relative_to(PROJECT_ROOT)}")
    print(f"   ↳ {carried:,} not in this feed kept their previous entry")
    print(f"   ↳ brand pages: {len(brand_thumbs):,} of {len(brand_skus):,} extra SKUs → {BRAND_THUMBS_PATH.relative_to(PROJECT_ROOT)}")
    if legacy_fixed:
        print(f"   ↳ {legacy_fixed:,} used NOTHS's retired S3 image host — switched to the CDN original")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--feed", help="path to a downloaded feed (.csv.gz or .csv)")
    ap.add_argument("--bestsellers-feed", help="path to a downloaded bestsellers feed (datafeed 100570)")
    args = ap.parse_args()
    return build(args.feed, args.bestsellers_feed)


if __name__ == "__main__":
    sys.exit(main())

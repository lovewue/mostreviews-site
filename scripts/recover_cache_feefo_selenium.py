import json
import random
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait


# -----------------------------------------------------------------------------
# Project paths
# -----------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent

DATA_DIR = PROJECT_ROOT / "data"
CACHE_FILE = DATA_DIR / "cache" / "products_cache.json"
# NOTE: this used to point at PROJECT_ROOT / "partners_search.json", but the
# file lives in data/. The lookup silently loaded zero partners, so recovered
# products fell back to a title-cased slug instead of the real brand name.
PARTNERS_JSON = DATA_DIR / "partners_search.json"  # optional helper file
SITEMAP_PRODUCTS_FILE = DATA_DIR / "source" / "all_products_from_sitemap.json"
MONTHLY_ROOT = DATA_DIR / "monthly"
MONTHLY_INDEX_FILE = MONTHLY_ROOT / "index.json"


# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
FEEFO_PRODUCT_URL = (
    "https://www.feefo.com/en-US/reviews/notonthehighstreet-com/products/*"
    "?sku={sku}&displayFeedbackType=PRODUCT&timeFrame=ALL"
)

MAX_TO_PROCESS = 200          # capped per run — see queue ordering notes below
SAVE_EVERY = 10

# Give-up policy for products Feefo simply has no record of (long-dead SKUs).
# Without this, every permanently-unresolvable product is retried on every run,
# forever, and — because the queue used to be a plain sorted()[:200] — the same
# low-numbered dead SKUs consumed the whole cap every month while genuinely
# recoverable products further down the list were never reached.
MAX_RECOVERY_ATTEMPTS = 4     # after this many failed passes, back off
RETRY_AFTER_DAYS = 90         # ...and only re-check exhausted records this often
PAGE_WAIT_SECONDS = 15
PAGE_LOAD_TIMEOUT = 30        # must stay comfortably under Selenium's 120s client timeout
MAX_CONSECUTIVE_FAILURES = 15 # Feefo blocking us / Chrome wedged — stop wasting the job
HEADLESS = True
MIN_SLEEP = 1.0
MAX_SLEEP = 2.0

# If ChromeDriver is already on PATH, leave as None
CHROMEDRIVER_PATH = None


# -----------------------------------------------------------------------------
# General helpers
# -----------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_sku(raw) -> str:
    try:
        return str(int(float(raw))).strip()
    except Exception:
        return str(raw).strip()


def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = re.sub(r"\s+", " ", str(value)).strip()
    return value or None


def parse_iso_datetime(value: str | None):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def days_since(value: str | None) -> float:
    """Age in days of an ISO timestamp. Returns a large number if unknown."""
    parsed = parse_iso_datetime(value)
    if not parsed:
        return float("inf")
    return (datetime.now(timezone.utc) - parsed).total_seconds() / 86400


def clean_url(url: str | None) -> str | None:
    if not url:
        return None
    url = str(url).strip()
    if url.lower() in {"not found", "error", ""}:
        return None
    return url


def parse_seller_slug_from_product_url(url: str | None) -> str | None:
    url = clean_url(url)
    if not url:
        return None

    try:
        parsed = urlparse(url)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 3 and parts[1] == "product":
            return parts[0].lower()
    except Exception:
        return None

    return None


def is_placeholder(value) -> bool:
    if value is None:
        return True
    s = str(value).strip().lower()
    return s in {
        "",
        "unknown",
        "unknown brand",
        "unknown seller",
        "not found",
        "error",
        "none",
        "null",
    }


def is_error_page_name(value) -> bool:
    """
    True if a "product name" is really the heading of an error or block page.

    When Feefo's page does not load properly the <h1> is just the host name,
    and that was being cached as the product's name. On 1 Jan 2027 it happened
    to all 96 lookups in the run, and none counted as a failure.
    """
    s = str(value or "").strip().lower().replace("\u2019", "'")
    return s in {"www.feefo.com", "feefo.com"} or s.startswith("this site can't be reached")


def normalise_placeholder(value):
    if is_placeholder(value):
        return None
    return value


# -----------------------------------------------------------------------------
# Optional seller name lookup
# -----------------------------------------------------------------------------
def load_partner_lookup() -> dict:
    if PARTNERS_JSON.exists():
        try:
            with open(PARTNERS_JSON, "r", encoding="utf-8") as f:
                partners = json.load(f)

            lookup = {
                p["slug"]: p["name"]
                for p in partners
                if p.get("slug") and p.get("name")
            }

            print(f"📂 Loaded {len(lookup)} partners from {PARTNERS_JSON}")
            return lookup

        except Exception as e:
            print(f"⚠️ Could not load {PARTNERS_JSON}: {e}")

    return {}


partner_lookup = load_partner_lookup()
seller_name_cache = {}


def get_seller_name(slug: str | None, fallback: str | None = None) -> str | None:
    if not slug:
        return fallback

    if slug in seller_name_cache:
        return seller_name_cache[slug]

    if slug in partner_lookup:
        seller_name_cache[slug] = partner_lookup[slug]
        return partner_lookup[slug]

    name = slug.replace("-", " ").title()
    seller_name_cache[slug] = name
    return name


# -----------------------------------------------------------------------------
# Cache I/O
# -----------------------------------------------------------------------------
def load_cache() -> dict:
    if CACHE_FILE.exists():
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            items = json.load(f)

        cleaned = {}
        for r in items:
            sku = clean_sku(r.get("sku", ""))
            if not sku:
                continue

            r = {k: normalise_placeholder(v) for k, v in r.items()}
            r["sku"] = sku

            # Undo names saved from an error or block page. Feefo was never
            # really checked for these, so the attempts do not count either.
            if is_error_page_name(r.get("name")):
                r["name"] = None
                r["lookup_attempts"] = 0

            cleaned[sku] = r

        return cleaned

    return {}


def save_cache(cache_by_sku: dict) -> None:
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)

    items = list(cache_by_sku.values())
    items.sort(key=lambda r: r.get("sku", ""))

    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)


# -----------------------------------------------------------------------------
# Monthly helpers
# -----------------------------------------------------------------------------
def load_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_latest_month_skus() -> tuple[str | None, list[str]]:
    if not MONTHLY_INDEX_FILE.exists():
        print(f"⚠️ Monthly index not found: {MONTHLY_INDEX_FILE}")
        return None, []

    try:
        index_data = load_json(MONTHLY_INDEX_FILE)
        months = index_data.get("months", [])
        if not months:
            print("⚠️ No months found in monthly index")
            return None, []

        latest_entry = sorted(
            [m for m in months if isinstance(m, dict) and m.get("month")],
            key=lambda x: x["month"],
            reverse=True,
        )[0]

        latest_month = latest_entry["month"]

        json_file = latest_entry.get("json_file")
        if json_file:
            month_file = Path(json_file)
            if not month_file.is_absolute():
                month_file = PROJECT_ROOT / month_file
        else:
            month_file = MONTHLY_ROOT / latest_month / "top_products.json"

        if not month_file.exists():
            print(f"⚠️ Latest month file not found: {month_file}")
            return latest_month, []

        month_data = load_json(month_file)
        skus = []
        for item in month_data.get("items", []):
            sku = clean_sku(item.get("sku", ""))
            if sku:
                skus.append(sku)

        return latest_month, sorted(set(skus))

    except Exception as e:
        print(f"⚠️ Could not load latest month SKUs: {e}")
        return None, []


# -----------------------------------------------------------------------------
# Selenium setup
# -----------------------------------------------------------------------------
def make_driver() -> webdriver.Chrome:
    chrome_options = Options()

    if HEADLESS:
        chrome_options.add_argument("--headless=new")

    chrome_options.add_argument("--start-maximized")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--lang=en-GB")
    chrome_options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    if CHROMEDRIVER_PATH:
        service = Service(CHROMEDRIVER_PATH)
        driver = webdriver.Chrome(service=service, options=chrome_options)
    else:
        driver = webdriver.Chrome(options=chrome_options)

    # Without an explicit page load timeout, a hung page leaves driver.get()
    # blocking until Selenium's own HTTP client to chromedriver gives up at
    # 120s — which raises urllib3.ReadTimeoutError, NOT the WebDriverException
    # the callers catch. That killed the whole run on 2026-08-02. Cap the page
    # load well below the client timeout so we get a catchable TimeoutException.
    driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    driver.set_script_timeout(PAGE_LOAD_TIMEOUT)

    return driver


# -----------------------------------------------------------------------------
# Page helpers
# -----------------------------------------------------------------------------
def wait_for_feefo_page(driver: webdriver.Chrome) -> None:
    wait = WebDriverWait(driver, PAGE_WAIT_SECONDS)

    wait.until(lambda d: d.execute_script("return document.readyState") == "complete")
    wait.until(
        lambda d: (
            len(d.find_elements(By.TAG_NAME, "h1")) > 0
            or len(d.find_elements(By.TAG_NAME, "a")) > 0
        )
    )


def dismiss_cookie_or_popup_if_present(driver: webdriver.Chrome) -> None:
    candidate_xpaths = [
        "//button[contains(., 'Accept')]",
        "//button[contains(., 'I Accept')]",
        "//button[contains(., 'Allow all')]",
        "//button[contains(., 'OK')]",
        "//button[contains(., 'Got it')]",
    ]

    for xpath in candidate_xpaths:
        try:
            buttons = driver.find_elements(By.XPATH, xpath)
            if buttons:
                buttons[0].click()
                time.sleep(1)
                return
        except Exception:
            pass


def get_feefo_data_selenium(driver: webdriver.Chrome, sku: str) -> dict:
    url = FEEFO_PRODUCT_URL.format(sku=sku)

    try:
        driver.get(url)
        wait_for_feefo_page(driver)
        dismiss_cookie_or_popup_if_present(driver)

        product_name = None
        product_url = None
        seller_slug = None

        h1_elements = driver.find_elements(By.TAG_NAME, "h1")
        if h1_elements:
            product_name = clean_text(h1_elements[0].text)

        if is_error_page_name(product_name):
            print(f"   ↳ {sku}: Feefo page did not load properly")
            return {
                "status": "error",
                "source": "feefo_selenium",
                "name": None,
                "product_url": None,
                "seller_slug": None,
            }

        anchors = driver.find_elements(By.TAG_NAME, "a")
        for a in anchors:
            href = clean_url(a.get_attribute("href"))
            if href and "notonthehighstreet.com" in href and "/product/" in href:
                product_url = href
                break

        seller_slug = parse_seller_slug_from_product_url(product_url)

        if product_name or product_url or seller_slug:
            return {
                "status": "ok" if product_url else "partial",
                "source": "feefo_selenium",
                "name": product_name,
                "product_url": product_url,
                "seller_slug": seller_slug,
            }

        return {
            "status": "not_found",
            "source": "feefo_selenium",
            "name": None,
            "product_url": None,
            "seller_slug": None,
        }

    # Deliberately broad. Selenium leaks non-WebDriverException failures from
    # its HTTP transport (urllib3 ReadTimeoutError, ProtocolError, socket
    # errors) when chromedriver stops responding. Letting any of those escape
    # aborts the whole build, which is far worse than skipping one SKU — this
    # step is best-effort enrichment, not something worth failing a run over.
    except (TimeoutException, WebDriverException) as e:
        print(f"   ↳ {sku}: {type(e).__name__}")
        return {
            "status": "error",
            "source": "feefo_selenium",
            "name": None,
            "product_url": None,
            "seller_slug": None,
        }
    except Exception as e:
        print(f"   ↳ {sku}: unexpected {type(e).__name__}: {e}")
        return {
            "status": "error",
            "source": "feefo_selenium",
            "name": None,
            "product_url": None,
            "seller_slug": None,
        }


def is_product_live_selenium(driver: webdriver.Chrome, url: str | None) -> bool:
    url = clean_url(url)
    if not url:
        return False

    try:
        driver.get(url)
        WebDriverWait(driver, PAGE_WAIT_SECONDS).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )

        current_url = (driver.current_url or "").lower()
        return "/product/" in current_url

    except Exception:
        return False


# -----------------------------------------------------------------------------
# Merge logic
# -----------------------------------------------------------------------------
def merge_with_existing(existing: dict | None, fresh: dict) -> dict:
    existing = existing or {}
    existing = {k: normalise_placeholder(v) for k, v in existing.items()}

    merged = dict(existing)

    for key in ["name", "seller_slug", "seller_name", "product_url"]:
        if fresh.get(key):
            merged[key] = fresh[key]

    for key in [
        "available",
        "updated_at",
        "last_checked_at",
        "lookup_status",
        "lookup_method",
        "lookup_attempts",
        "sku",
    ]:
        if key in fresh:
            merged[key] = fresh[key]

    return merged


# -----------------------------------------------------------------------------
# Recovery helpers
# -----------------------------------------------------------------------------
def record_needs_recovery(record: dict | None) -> bool:
    """Does this record still have gaps worth trying to fill?"""
    if not record:
        return True

    return (
        is_placeholder(record.get("name"))
        or is_placeholder(record.get("seller_slug"))
        or is_placeholder(record.get("seller_name"))
    )


def is_due_for_recovery(record: dict | None) -> bool:
    """
    Whether an incomplete record should be attempted on this run.

    Records that have already failed MAX_RECOVERY_ATTEMPTS times are almost
    always products Feefo has no page for at all. They are backed off to once
    every RETRY_AFTER_DAYS instead of being retried every single month, so they
    stop crowding out recoverable products under the MAX_TO_PROCESS cap.
    """
    if not record:
        return True

    attempts = int(record.get("lookup_attempts", 0) or 0)
    if attempts < MAX_RECOVERY_ATTEMPTS:
        return True

    return days_since(record.get("last_checked_at") or record.get("updated_at")) >= RETRY_AFTER_DAYS


def recovery_priority(item: tuple[str, dict]) -> tuple:
    """
    Queue ordering for the capped recovery run.

    Previously this was a plain sorted(...)[:MAX_TO_PROCESS], i.e. the 200
    numerically-lowest SKUs every single run. Dead SKUs at the low end of the
    range therefore blocked the same 200 slots month after month and the
    backlog behind them never cleared.

    Now: fewest attempts first, then least-recently-checked. Fresh products get
    a go immediately, and repeatedly-failing ones rotate to the back.
    """
    sku, record = item
    record = record or {}

    attempts = int(record.get("lookup_attempts", 0) or 0)
    age = days_since(record.get("last_checked_at") or record.get("updated_at"))

    # Negative age so the oldest (largest age) sorts first.
    return (attempts, -age, sku)


def build_meta_with_selenium(
    driver: webdriver.Chrome,
    sku: str,
    existing: dict | None = None,
) -> dict:
    existing = existing or {}
    previous_attempts = int(existing.get("lookup_attempts", 0) or 0)

    feefo = get_feefo_data_selenium(driver, sku)

    if feefo["status"] in {"ok", "partial"} and (
        feefo.get("name") or feefo.get("product_url") or feefo.get("seller_slug")
    ):
        seller_slug = feefo.get("seller_slug")
        seller_name = get_seller_name(seller_slug)

        url = feefo.get("product_url")
        available = is_product_live_selenium(driver, url) if url else False

        if url and available:
            lookup_status = "recovered_via_feefo_selenium"
        elif url:
            lookup_status = "historical_feefo_match_selenium"
        else:
            lookup_status = "partial_feefo_selenium"

        timestamp = now_iso()
        fresh = {
            "sku": sku,
            "name": feefo.get("name"),
            "seller_slug": seller_slug,
            "seller_name": seller_name,
            "product_url": url,
            "available": available,
            "lookup_status": lookup_status,
            "lookup_method": "feefo_selenium",
            "lookup_attempts": previous_attempts + 1,
            "updated_at": timestamp,
            "last_checked_at": timestamp,
        }
        return merge_with_existing(existing, fresh)

    timestamp = now_iso()
    fresh = {
        "sku": sku,
        "available": existing.get("available", False),
        "lookup_status": "not_found_selenium",
        "lookup_method": "feefo_selenium",
        "lookup_attempts": previous_attempts + 1,
        "updated_at": timestamp,
        "last_checked_at": timestamp,
    }
    return merge_with_existing(existing, fresh)


# -----------------------------------------------------------------------------
# Names from Feefo's reviews API, for anything the page lookup missed
# -----------------------------------------------------------------------------
# Same public endpoint build_leaderboards.py uses. It gives a name, no seller.
FEEFO_REVIEWS_URL = "https://api.feefo.com/api/20/reviews/product"
MAX_API_NAMES = 300
MAX_CONSECUTIVE_API_ERRORS = 5


def fetch_name_from_feefo_api(sku: str) -> str | None:
    """Product title, or None if Feefo has none. Raises if Feefo won't answer."""
    params = {
        "merchant_identifier": "notonthehighstreet-com",
        "product_sku": sku,
        "page_size": 1,
        "since_period": "all",
    }
    for attempt in range(4):
        r = requests.get(FEEFO_REVIEWS_URL, params=params, timeout=20)
        if r.status_code == 429 or r.text.startswith("Rate"):
            time.sleep(3 * (attempt + 1))
            continue
        r.raise_for_status()
        for review in r.json().get("reviews") or []:
            for p in review.get("products") or []:
                title = clean_text((p.get("product") or {}).get("title"))
                if title:
                    return title
        return None
    raise RuntimeError("rate limited")


def fill_names_from_feefo_api() -> None:
    cache = load_cache()
    unnamed = sorted(
        (sku for sku, r in cache.items() if is_placeholder(r.get("name"))),
        key=lambda sku: str(cache[sku].get("last_seen_month") or ""),
        reverse=True,
    )[:MAX_API_NAMES]
    if not unnamed:
        return

    filled = errors = 0
    for sku in unnamed:
        try:
            name = fetch_name_from_feefo_api(sku)
            errors = 0
        except Exception as e:
            errors += 1
            print(f"   ↳ {sku}: Feefo API {type(e).__name__}: {e}")
            if errors >= MAX_CONSECUTIVE_API_ERRORS:
                print("🛑 Feefo API not answering, stopping early")
                break
            continue
        if name:
            cache[sku]["name"] = name
            cache[sku]["lookup_method"] = "feefo_api"
            cache[sku]["lookup_status"] = "partial_feefo_api"
            filled += 1
        time.sleep(0.7)

    if filled:
        save_cache(cache)
    print(f"🏷️ Names from Feefo API: {filled} of {len(unnamed)}")


# -----------------------------------------------------------------------------
# Last resort: seller from the saved NOTHS sitemap product list
# -----------------------------------------------------------------------------
# Feefo knows a delisted product's name but not its seller. The sitemap list
# holds /{seller}/product/{product-name} for everything on sale when it was
# saved, so a name that belongs to exactly one seller there identifies it.
# One-off listings are skipped: their names say nothing about who sold them.
ONE_OFF_LISTING_RE = re.compile(
    r"\b(custom|bespoke) (order|listing)\b|\badditional payment\b", re.IGNORECASE
)
MIN_MATCH_WORDS = 3


def name_key(value: str | None) -> str:
    """Reduce a product name or URL slug to one comparable form."""
    s = unicodedata.normalize("NFKD", str(value or ""))
    s = re.sub("['\u2018\u2019]", "", s).replace("&", "and")
    s = s.encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def fill_sellers_from_sitemap() -> None:
    cache = load_cache()

    wanted = {}
    for sku, record in cache.items():
        name = record.get("name")
        if is_placeholder(name) or not is_placeholder(record.get("seller_slug")):
            continue
        key = name_key(name)
        if ONE_OFF_LISTING_RE.search(name) or key.count("-") + 1 < MIN_MATCH_WORDS:
            continue
        wanted[sku] = key

    if not wanted:
        return
    if not SITEMAP_PRODUCTS_FILE.exists():
        print(f"⚠️ {SITEMAP_PRODUCTS_FILE.name} not found, skipping sitemap seller match")
        return

    keys = set(wanted.values())
    sellers_by_key = {}
    for product in load_json(SITEMAP_PRODUCTS_FILE):
        key = name_key(product.get("product_slug"))
        seller = product.get("seller_slug")
        if key in keys and seller:
            sellers_by_key.setdefault(key, set()).add(seller)

    filled = 0
    for sku, key in wanted.items():
        sellers = sellers_by_key.get(key, set())
        if len(sellers) != 1:
            continue
        slug = next(iter(sellers))
        record = cache[sku]
        record["seller_slug"] = slug
        record["seller_name"] = get_seller_name(slug)
        record["seller_source"] = "sitemap_name_match"
        filled += 1
        print(f"🗺️ {sku} – {record['name']} → {record['seller_name']} ({slug})")

    if filled:
        save_cache(cache)
    print(f"🗺️ Sellers matched from sitemap list: {filled} of {len(wanted)}")


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------
def main() -> None:
    print(f"Project root: {PROJECT_ROOT}")
    print(f"Cache file:   {CACHE_FILE}")
    print(f"Cache exists: {CACHE_FILE.exists()}")
    print()

    cache = load_cache()

    print(f"📦 Cache SKUs:         {len(cache)}")
    print()

    # NOTE: previously only checked the latest month's SKUs, missing anything
    # unresolved from earlier months. Now checks every SKU currently in the
    # cache, so the full backlog gets a chance at Feefo recovery each run.
    incomplete = [
        (sku, record)
        for sku, record in cache.items()
        if record_needs_recovery(record)
    ]

    due = [item for item in incomplete if is_due_for_recovery(item[1])]
    backed_off = len(incomplete) - len(due)

    due.sort(key=recovery_priority)
    to_process = [sku for sku, _ in due]

    if MAX_TO_PROCESS:
        to_process = to_process[:MAX_TO_PROCESS]

    print(f"🔧 Incomplete records: {len(incomplete)}")
    if backed_off:
        print(
            f"😴 Backed off:         {backed_off} "
            f"(≥{MAX_RECOVERY_ATTEMPTS} failed attempts, retried every {RETRY_AFTER_DAYS} days)"
        )
    print(f"🔧 SKUs to recover:    {len(to_process)}")

    remaining = len(due) - len(to_process)
    if remaining:
        print(f"⏭️ Deferred to next run: {remaining} (capped at {MAX_TO_PROCESS} per run)")
    print()

    if not to_process:
        print("✅ No unresolved SKUs found.")
        return

    driver = make_driver()
    consecutive_failures = 0

    try:
        for i, sku in enumerate(to_process, 1):
            existing = cache.get(sku, {})
            meta = build_meta_with_selenium(driver, sku, existing)
            cache[sku] = meta

            print(
                f"✅ {i}: cached {sku} – "
                f"{meta.get('name') or '[no name]'} "
                f"(slug={meta.get('seller_slug') or '[none]'}, "
                f"status={meta.get('lookup_status')}, "
                f"avail={meta.get('available')})"
            )

            # A long unbroken run of failures means Feefo is rate-limiting us or
            # Chrome has wedged — not that these particular SKUs are missing.
            # Pressing on just burns job minutes and inflates lookup_attempts on
            # products that were never actually checked.
            if meta.get("lookup_status") == "not_found_selenium":
                consecutive_failures += 1
            else:
                consecutive_failures = 0

            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                print()
                print(
                    f"🛑 {MAX_CONSECUTIVE_FAILURES} consecutive failures — "
                    f"stopping early after {i} of {len(to_process)}. "
                    f"Remaining SKUs will be retried on the next run."
                )
                break

            if i % SAVE_EVERY == 0:
                save_cache(cache)
                print(f"💾 Progress saved ({i} items)")

            time.sleep(random.uniform(MIN_SLEEP, MAX_SLEEP))

    finally:
        save_cache(cache)
        print()
        print(f"✅ Saved updated cache → {CACHE_FILE}")
        print("🏁 Selenium recovery complete.")
        try:
            driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    # This step is best-effort: it fills gaps NOTHS could not resolve. If it
    # fails outright the site should still build and publish from whatever the
    # cache already holds, so never propagate a non-zero exit to the workflow.
    try:
        main()
    except Exception as e:
        print()
        print(f"⚠️ Feefo recovery aborted: {type(e).__name__}: {e}")
        print("⚠️ Continuing — the build will use existing cached metadata.")

    # Separate from main() so they still run if Chrome or Feefo's site is down.
    # Names first: the seller match needs them.
    for step in (fill_names_from_feefo_api, fill_sellers_from_sitemap):
        try:
            step()
        except Exception as e:
            print(f"⚠️ {step.__name__} skipped: {type(e).__name__}: {e}")

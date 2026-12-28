"""
Find each brand's own website and Instagram account.

For every brand in brands.csv:
  1. Build likely web addresses from the shop name (brandname.co.uk, .com, .uk).
  2. Open the ones that exist and check the site really belongs to the brand.
  3. Read the Instagram link from the brand's own site.

Results go to results.csv. match is one of:
  confirmed  the name matches AND something else ties the site to the NOTHS shop
  likely     the name matches but nothing else proves it: check by eye
  not found  no address worked, or nothing that opened looked like the brand

Usage:
  python find_brand_links.py            the 100-brand test
  python find_brand_links.py --all      every brand in brands.csv
"""
import argparse, collections, csv, html, re, socket, time, unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests

UA = "BrandDirectoryBot/1.0 (small independent brand directory; one-off link check)"
TIMEOUT = (6, 15)
MAX_BYTES = 2_500_000
TLDS = (".co.uk", ".com", ".uk")
SUFFIXES = {"ltd", "limited", "llp", "plc", "company", "co", "uk"}
# Landing on one of these is a shopfront or profile, not the brand's own site.
NOT_OWN_SITE = ("notonthehighstreet.", "etsy.com", "amazon.", "ebay.", "facebook.com",
                "instagram.com", "linktr.ee", "folksy.com", "pinterest.", "google.")
PARKED = ("domain is for sale", "buy this domain", "domain for sale", "domain may be for sale",
          "this domain is parked", "parked free", "domain has expired", "sedoparking",
          "website coming soon", "hugedomains", "dan.com", "afternic", "this shop is unavailable",
          "sorry, this shop is currently unavailable", "account suspended",
          "default web page", "future home of something")
IG_RE = re.compile(r"(?:https?:)?(?:\\?/\\?/)(?:www\.|m\.)?instagram\.com\\?/(?:_u\\?/)?@?([A-Za-z0-9_.]{2,30})(?![A-Za-z0-9_.])", re.I)
IG_SKIP = {"p", "reel", "reels", "explore", "stories", "tv", "accounts", "share", "sharer", "about",
           "developer", "legal", "web", "direct", "embed.js", "static", "shopify", "wix",
           "squarespace", "wordpress", "your_profile", "username", "instagram"}
STOP = set("""a an and the of for with in on to by your you our my personalised personalized gift gifts set
card cards print prints birthday christmas mum dad mothers fathers day new baby handmade custom family friend
wedding anniversary home small large black white gold silver box name first year couple couples her him or
from choice any i love""".split())


def words(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"['’`]", "", s.replace("&", " and "))
    return re.findall(r"[a-z0-9]+", s)


def squash(s):
    return "".join(words(s))


def core_words(name):
    w = words(name)
    while len(w) > 1 and w[-1] in SUFFIXES:
        w = w[:-1]
    return w


def candidates(slug, name):
    """Likely addresses, best guess first."""
    bases = []

    def add(b):
        b = b.strip("-")
        if len(b) >= 3 and b not in bases:
            bases.append(b)

    core, full = core_words(name), words(name)
    add("".join(core))
    add("".join(full))
    add(re.sub(r"[^a-z0-9-]", "", slug.lower()))
    if len(core) > 1:
        add("-".join(core))
    if "and" in core[1:-1]:
        add("".join(w for w in core if w != "and"))
    if core and core[0] == "the" and len(core) > 2:
        add("".join(core[1:]))
    return [b + t for b in bases[:6] for t in TLDS]


def resolves(host):
    for h in (host, "www." + host):
        try:
            socket.getaddrinfo(h, 443)
            return h
        except (OSError, UnicodeError):
            pass
    return None


_robots = {}


def allowed(url):
    p = urlparse(url)
    root = f"{p.scheme}://{p.netloc}"
    if root not in _robots:
        rp = RobotFileParser()
        try:
            r = requests.get(root + "/robots.txt", headers={"User-Agent": UA}, timeout=TIMEOUT)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except requests.RequestException:
            rp.parse([])
        _robots[root] = rp
    return _robots[root].can_fetch(UA, url)


def fetch(url):
    """(final_url, html) or (None, reason)."""
    try:
        if not allowed(url):
            return None, "robots"
        with requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-GB,en"},
                          timeout=TIMEOUT, stream=True) as r:
            if r.status_code in (401, 403, 429, 503):
                return None, "blocked"
            if r.status_code != 200 or "html" not in r.headers.get("Content-Type", "").lower():
                return None, f"http {r.status_code}"
            body, start = b"", time.time()
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > MAX_BYTES or time.time() - start > 30:
                    break
            enc = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else "utf-8"
            return r.url, body.decode(enc, "replace")
    except (requests.RequestException, LookupError, UnicodeError):
        return None, "no answer"


def page_parts(doc):
    title = " ".join(re.findall(r"<title[^>]*>(.*?)</title>", doc, re.I | re.S)[:1])
    metas = []
    for tag in re.findall(r"<meta\b[^>]*>", doc, re.I):
        if re.search(r"og:site_name|og:title|application-name", tag, re.I):
            m = re.search(r'content\s*=\s*"([^"]*)"|content\s*=\s*\'([^\']*)\'', tag, re.I)
            if m:
                metas.append(m.group(1) or m.group(2) or "")
    text = re.sub(r"<(script|style|noscript)\b.*?</\1>", " ", doc, flags=re.I | re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return html.unescape(" ".join([title] + metas)), text


def instagram(doc, name, slug):
    found = collections.Counter()
    for h in IG_RE.findall(doc):
        h = h.strip(".").lower()
        if len(h) > 1 and h not in IG_SKIP:
            found[h] += 1
    if not found:
        return "", False
    keys = {squash(name), "".join(core_words(name)), re.sub(r"[^a-z0-9]", "", slug)}

    def looks_right(h):
        s = re.sub(r"[^a-z0-9]", "", h)
        return any(len(k) >= 4 and (k in s or (len(s) >= 5 and s in k)) for k in keys)

    best = max(found, key=lambda h: (looks_right(h), found[h]))
    return best, looks_right(best)


def product_evidence(products, text):
    """How many of the shop's own products share at least 2 distinctive words with one part of the site."""
    have = set(words(text))
    used, hits = set(), 0
    for p in products:
        k = {w for w in words(p) if len(w) > 3 and w not in STOP}
        common = k & have
        if len(common) >= 2 and len(common) >= 0.6 * len(k) and common - used:
            hits += 1
            used |= common
    return hits


def assess(row, url, doc):
    """Score one opened page against the NOTHS shop. Returns (match, evidence, score)."""
    head, text = page_parts(doc)
    low = (head + " " + text).lower()
    if len(text.strip()) < 3000 and any(p in low for p in PARKED):
        return "not found", ["parked or closed site"], 0
    core = "".join(core_words(row["name"]))
    # Whole words only, so "Jolly" does not match "Jollyes" and
    # "London Garden Trading" does not match a site called "Garden Trading".
    pattern = r"\b" + r"\s*".join(map(re.escape, core_words(row["name"]))) + r"\b" if core else r"$^"
    head_ok = bool(re.search(pattern, " ".join(words(head))))
    text_ok = bool(re.search(pattern, " ".join(words(text))))
    if not (head_ok or text_ok):
        return "not found", ["name not on the page"], 0

    ev, proof = [], 0
    ev.append("name in page title" if head_ok else "name on page")
    if "notonthehighstreet" in doc.lower() or "not on the high street" in low:
        ev.append("mentions NOTHS"); proof += 2
    products = [p for p in row.get("products", "").split(" | ") if p]
    hits = product_evidence(products, text)
    if hits >= 2:
        ev.append(f"{hits} matching products"); proof += 2
    elif hits == 1:
        ev.append("1 matching product"); proof += 1
    loc = row.get("location", "").strip().lower()
    if len(loc) > 3 and loc not in ("county", "england", "london") and re.search(r"\b" + re.escape(loc) + r"\b", low):
        ev.append("same location"); proof += 1
    uk = "£" in text or ".uk" in urlparse(url).netloc or "united kingdom" in low
    if uk:
        ev.append("UK site")
    match = "confirmed" if head_ok and uk and proof >= 2 else "likely"
    if not head_ok and proof < 2:
        return "not found", ["name only in passing"], 0
    if not uk and not proof:
        return "not found", ["same name, no sign it is the UK brand"], 0
    return match, ev, proof * 2 + head_ok + uk


def extra_pages(url, doc):
    """About and contact pages on the same site, for a second look when the homepage is not proof."""
    out, host = [], urlparse(url).netloc
    for h in re.findall(r'href\s*=\s*["\']([^"\'#]+)', doc, re.I):
        if re.search(r"about|contact|our-story|stockist|press", h, re.I):
            u = urljoin(url, html.unescape(h))
            if urlparse(u).netloc == host and u.startswith("http") and u not in out:
                out.append(u)
    return out[:3]


def check_brand(row):
    res = {k: row.get(k, "") for k in ("slug", "name", "noths_status", "lifetime_orders", "years_on_noths", "location")}
    res.update(match="not found", website="", instagram="", instagram_check="", evidence="", checked=date.today().isoformat())
    best, blocked, seen = None, [], set()
    for host in candidates(row["slug"], row["name"]):
        h = resolves(host)
        if not h:
            continue
        url, doc = fetch("https://" + h + "/")
        if not url and doc == "no answer":
            url, doc = fetch("http://" + h + "/")
        if not url:
            if doc in ("blocked", "robots"):
                blocked.append(host)
            continue
        site = urlparse(url).netloc.lower().removeprefix("www.")
        if site in seen or any(x in site for x in NOT_OWN_SITE):
            continue
        seen.add(site)
        match, ev, score = assess(row, url, doc)
        if match == "likely":
            for u in extra_pages(url, doc):
                u2, d2 = fetch(u)
                if u2:
                    doc += "\n" + d2
            match, ev, score = assess(row, url, doc)
        if match != "not found" and (best is None or (match == "confirmed", score) > (best[0] == "confirmed", best[2])):
            best = (match, ev, score, url, doc)
        if match == "confirmed" and score >= 6:
            break
    if best:
        match, ev, _, url, doc = best
        p = urlparse(url)
        res.update(match=match, website=f"{p.scheme}://{p.netloc}/", evidence="; ".join(ev))
        ig, ok = instagram(doc, row["name"], row["slug"])
        if ig:
            res["instagram"] = f"https://www.instagram.com/{ig}/"
            res["instagram_check"] = "name matches" if ok else "linked from site, different name"
    elif blocked:
        res["evidence"] = "site would not open for the script: " + ", ".join(blocked[:3])
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()
    with open("brands.csv", encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f) if a.all or r["pilot"] == "1"]
    print(f"{len(rows)} brands to check", flush=True)
    out = {}
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(check_brand, r): r for r in rows}
        for i, fut in enumerate(as_completed(futs), 1):
            r = futs[fut]
            try:
                out[r["slug"]] = fut.result()
            except Exception as e:  # one odd site must not lose the whole run
                out[r["slug"]] = {"slug": r["slug"], "name": r["name"], "match": "error", "evidence": type(e).__name__}
            if i % 25 == 0:
                print(f"  {i}/{len(rows)}", flush=True)
    cols = ["slug", "name", "noths_status", "lifetime_orders", "years_on_noths", "location", "match",
            "website", "instagram", "instagram_check", "evidence", "checked"]
    with open("results.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, cols, restval="")
        w.writeheader()
        w.writerows(out[r["slug"]] for r in rows)
    n = collections.Counter(x["match"] for x in out.values())
    ig = sum(bool(x.get("instagram")) for x in out.values())
    lines = [f"## Brand links: {len(rows)} checked", ""] + [f"- {k}: {n[k]}" for k in ("confirmed", "likely", "not found", "error") if n[k]]
    lines.append(f"- with Instagram: {ig}")
    with open("summary.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()

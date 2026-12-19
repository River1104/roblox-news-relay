"""
Roblox Newsroom -> Discord webhook relay.
Runs on GitHub Actions cron: free, no server, no trial, PC can be off.

v3:
- Crawls every newsroom page (?page=N&pageSize=50) instead of just the front page.
- One-time backfill of the CURRENT MONTH's articles, oldest -> newest, all of them.
- Ongoing: every newly published article gets posted (no 4-post cap); if there
  are more than MAX_POSTS_PER_RUN, the rest drain on the next 30-min run.
- Discord 429 / retry_after handled, so bulk posting doesn't drop messages.
- State lives in seen.json (committed by the workflow), so no duplicates ever.
"""

import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

VERSION = 3
WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]
BASE = "https://corp.roblox.com"
NEWSROOM = os.getenv("NEWS_URL", BASE + "/newsroom").rstrip("/")
FEED_URL = os.getenv("FEED_URL", "").strip()  # optional RSS/Atom override
STATE = Path("seen.json")
HEARTBEAT = Path("last_run.txt")

PAGE_SIZE = int(os.getenv("PAGE_SIZE", "50"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "12"))
MAX_FILTER_PAGES = int(os.getenv("MAX_FILTER_PAGES", "3"))
FILTERS = [f.strip() for f in os.getenv(
    "NEWS_FILTERS",
    "news,engineering,community,product,safety-civility,careers,research,education,brands",
).split(",") if f.strip()]
MAX_POSTS_PER_RUN = int(os.getenv("MAX_POSTS_PER_RUN", "60"))
POST_GAP = float(os.getenv("POST_GAP", "0.7"))
FETCH_GAP = float(os.getenv("FETCH_GAP", "0.1"))

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; RobloxNewsRelay/1.0)"}
MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
FALLBACK_IMAGE = "https://www.roblox.com/favicon.ico"
CATEGORIES = [
    "Safety + Civility", "Engineering", "Community", "Careers", "Research",
    "Education", "Brands", "Product", "News",
]


# ---------------------------------------------------------------- state ----
def load_state() -> tuple[dict, bool]:
    """Return (state, is_first_run_of_this_version)."""
    blank = {"version": VERSION, "ids": set(), "known": set(), "backfill_month": None}
    if not STATE.exists():
        return blank, True
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return blank, True
    if isinstance(data, list):            # v1/v2 seen.json
        return blank, True                 # channel was cleared -> start clean
    if isinstance(data, dict):
        state = {
            "version": VERSION,
            "ids": set(data.get("ids", [])),
            "known": set(data.get("known", data.get("ids", []))),
            "backfill_month": data.get("backfill_month"),
        }
        return state, data.get("version") != VERSION
    return blank, True


def save_state(state: dict) -> None:
    payload = {
        "version": VERSION,
        "ids": sorted(state["ids"])[-2000:],
        "known": sorted(state["known"])[-3000:],
        "backfill_month": state["backfill_month"],
    }
    STATE.write_text(json.dumps(payload, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- fetch -----
def get(session: requests.Session, url: str) -> str:
    r = session.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return r.text


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def parse_date(text: str) -> datetime | None:
    if not text:
        return None
    text = text.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(re.sub(r"\s+", " ", text), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def from_html(body: str) -> list[dict]:
    soup = BeautifulSoup(body, "html.parser")
    out, seen = [], set()

    for a in soup.find_all("a", href=True):
        url = urljoin(NEWSROOM + "/", a["href"])
        if "/newsroom/" not in url or url in seen or "?" in url:
            continue
        if url.rstrip("/").endswith("/newsroom"):
            continue

        title = re.sub(r"\bRead more\b", "", a.get_text(" ", strip=True), flags=re.I).strip(" |–-")
        parent = a.find_parent(["article", "div", "li"]) or a.parent
        heading = parent.find(["h1", "h2", "h3", "h4"]) if parent else None
        if heading and len(heading.get_text(strip=True)) > 8:
            title = heading.get_text(" ", strip=True)
        if not title or len(title) < 8 or title.lower() in ("newsroom", "all news"):
            continue

        blob = parent.get_text(" ", strip=True) if parent else ""
        category = next((c for c in CATEGORIES if blob.startswith(c)), "")
        summary, when = "", None
        m = re.search(rf"{MONTHS}\s+\d{{1,2}},?\s+20\d{{2}}", blob)
        if m:
            when = parse_date(m.group(0))
            summary = clean(blob.replace(title, "", 1))[:280]

        image = None
        if parent:
            img = parent.find("img")
            if img:
                image = img.get("src") or img.get("data-src")
                if image and image.startswith("/"):
                    image = urljoin(BASE, image)

        seen.add(url)
        out.append({
            "id": url, "title": title[:256], "url": url,
            "summary": summary, "image": image, "when": when, "category": category,
        })
    return out


def from_feed(body: str) -> list[dict]:
    soup = BeautifulSoup(body, "xml")
    out = []
    for node in soup.find_all(["item", "entry"])[:100]:
        def txt(tag):
            el = node.find(tag)
            return clean(el.get_text()) if el else ""
        url = txt("link")
        if not url:
            link = node.find("link", href=True)
            url = link["href"] if link else ""
        if not url:
            continue
        out.append({
            "id": txt("guid") or url, "title": txt("title") or "Untitled", "url": url,
            "summary": txt("description") or txt("summary"), "image": None,
            "when": parse_date(txt("pubDate") or txt("published") or txt("updated")),
            "category": "",
        })
    return out


def crawl(session: requests.Session) -> list[dict]:
    """Walk every newsroom page; stop when pages stop yielding new links."""
    found: dict[str, dict] = {}
    order: list[str] = []

    if FEED_URL:
        groups = [("feed", [FEED_URL], True)]
    else:
        groups = [("newsroom", [NEWSROOM] + [
            f"{NEWSROOM}?page={p}&pageSize={PAGE_SIZE}" for p in range(1, MAX_PAGES + 1)
        ], False)]
        for flt in FILTERS:
            groups.append((f"filter={flt}", [
                f"{NEWSROOM}?filter={flt}&page={p}&pageSize={PAGE_SIZE}"
                for p in range(1, MAX_FILTER_PAGES + 1)
            ], False))

    for group, urls, is_feed in groups:
        empty = 0
        for url in urls:
            try:
                body = get(session, url)
            except requests.RequestException as exc:
                print(f"[warn] crawl {group} failed: {exc}")
                break
            items = from_feed(body) if is_feed else from_html(body)
            added = 0
            for item in items:
                if item["id"] not in found:
                    found[item["id"]] = item
                    order.append(item["id"])
                    added += 1
            if added:
                print(f"[crawl] {group}: {len(items)} links, {added} new (total {len(order)})")
            empty = empty + 1 if added == 0 else 0
            if empty >= 2:
                break
            if FETCH_GAP:
                time.sleep(FETCH_GAP)

    return [found[k] for k in order]


def article_meta(session: requests.Session, item: dict) -> dict:
    """Per-article og:image / description / publish date, with fallbacks."""
    meta = {
        "image": item.get("image"),
        "description": item.get("summary") or None,
        "when": item.get("when"),
        "category": item.get("category", ""),
    }
    try:
        soup = BeautifulSoup(get(session, item["url"]), "html.parser")
    except requests.RequestException as exc:
        print(f"[warn] article fetch failed {item['url']}: {exc}")
        return meta

    def tag(value: str) -> str | None:
        el = (soup.find("meta", attrs={"property": value})
              or soup.find("meta", attrs={"name": value}))
        return (el.get("content") or "").strip() or None if el else None

    img = tag("og:image") or tag("twitter:image")
    if img:
        cand = urljoin(item["url"], img)
        if cand.startswith("http"):
            meta["image"] = cand
    desc = tag("og:description") or tag("description")
    if desc:
        meta["description"] = clean(desc)[:280]
    published = tag("article:published_time") or tag("date") or tag("publish_date")
    if published:
        meta["when"] = parse_date(published) or meta["when"]

    for script in soup.find_all("script", type="application/ld+json")[:5]:
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        for obj in (data if isinstance(data, list) else [data]):
            if isinstance(obj, dict) and obj.get("datePublished"):
                meta["when"] = parse_date(obj["datePublished"]) or meta["when"]
                break
    if not meta["when"]:
        t = soup.find("time")
        if t and (t.get("datetime") or t.get_text(strip=True)):
            meta["when"] = parse_date(t.get("datetime") or t.get_text(strip=True))
    if not meta["when"]:
        m = re.search(r"/(20\d{2})/(\d{1,2})(?:/(\d{1,2}))?/", item["url"])
        if m:
            try:
                meta["when"] = datetime(int(m.group(1)), int(m.group(2)),
                                       int(m.group(3) or 1), tzinfo=timezone.utc)
            except ValueError:
                pass
    return meta


# ---------------------------------------------------------------- post -----
def embed(item: dict, meta: dict) -> dict:
    e = {
        "title": item["title"],
        "url": item["url"],
        "color": 15158332,
        "author": {"name": "Roblox Newsroom", "url": NEWSROOM},
        "footer": {"text": "Roblox Newsroom" + (f" • {meta['category']}" if meta["category"] else "")},
    }
    desc = meta["description"]
    if desc:
        e["description"] = desc[:280] + ("…" if len(desc) > 280 else "")
    image = meta["image"] or FALLBACK_IMAGE
    if image.startswith("http"):
        e["image"] = {"url": image}
        e["thumbnail"] = {"url": FALLBACK_IMAGE}
    if meta["when"]:
        e["timestamp"] = meta["when"].isoformat()
    return e


def post(session: requests.Session, item: dict, meta: dict) -> None:
    url = WEBHOOK + ("&wait=true" if "?" in WEBHOOK else "?wait=true")
    for attempt in range(6):
        try:
            r = session.post(url, json={"embeds": [embed(item, meta)]},
                             headers={"Content-Type": "application/json"}, timeout=25)
            if r.status_code == 429:
                try:
                    wait = float(r.json().get("retry_after", 2))
                except ValueError:
                    wait = float(r.headers.get("Retry-After", 2))
                print(f"[rate] 429, sleeping {wait:.1f}s")
                time.sleep(wait + 0.3)
                continue
            r.raise_for_status()
            return
        except requests.RequestException as exc:
            if attempt == 5:
                raise
            print(f"[warn] post retry {attempt + 1}: {exc}")
            time.sleep(2 * (attempt + 1))


def month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


# ---------------------------------------------------------------- main -----
def main() -> None:
    HEARTBEAT.write_text(datetime.now(timezone.utc).isoformat() + "\n", encoding="utf-8")
    state, first_run = load_state()
    if first_run:
        print("[init] new relay version: clearing post history for a clean channel")
        state["ids"] = set()
        state["known"] = set()
        state["backfill_month"] = None
    save_state(state)

    session = requests.Session()
    items = crawl(session)
    if not items:
        print("[warn] no articles parsed — page layout may have changed")
        return

    now = datetime.now(timezone.utc)
    key = now.strftime("%Y-%m")
    backfill = state["backfill_month"] != key
    if backfill:
        print(f"[backfill] collecting {key} articles (from {month_start(now).date()} to now)")

    # On backfill: only URLs not already posted. Afterwards: only URLs that
    # have NEVER appeared in any crawl (so discovering an old archive page
    # later can never flood the channel with old news).
    candidates = [i for i in items if i["id"] not in state["ids"]] if backfill \
        else [i for i in items if i["id"] not in state["known"]]

    queue, skipped_old = [], 0
    for item in candidates[:150 if backfill else MAX_POSTS_PER_RUN]:
        meta = article_meta(session, item)
        if not backfill and meta["when"] and meta["when"] < month_start(now):
            state["known"].add(item["id"])   # old article: remember, don't post
            skipped_old += 1
        else:
            queue.append((item, meta))
        time.sleep(FETCH_GAP)
    if backfill:
        queue = [(i, m) for i, m in queue if m["when"] and m["when"] >= month_start(now)]
        queue.sort(key=lambda pair: pair[1]["when"])   # oldest -> newest
        # Whole crawled archive becomes the baseline.
        state["known"].update(i["id"] for i in items)
        print(f"[backfill] {len(queue)} articles dated this month; "
              f"baseline of {len(state['known'])} archived articles")
    elif len(candidates) > MAX_POSTS_PER_RUN:
        print(f"[info] {len(candidates) - MAX_POSTS_PER_RUN} more queued for the next run")
    if skipped_old:
        print(f"[info] skipped {skipped_old} older articles surfaced by archive pages")

    if not queue:
        print("[ok] nothing new" if not backfill else "[ok] backfill complete, nothing to post")
        if backfill:
            state["backfill_month"] = key
        save_state(state)
        return

    posted = 0
    for item, meta in queue:
        try:
            post(session, item, meta)
            state["ids"].add(item["id"])
            state["known"].add(item["id"])
            save_state(state)
            posted += 1
            print(f"[ok] posted ({posted}/{len(queue)}): {item['title']}")
            time.sleep(POST_GAP)
        except requests.RequestException as exc:
            print(f"[error] giving up on this post: {exc}")
            break

    if backfill and posted == len(queue):
        state["backfill_month"] = key
    save_state(state)
    print(f"[done] {posted} posted, {len(state['ids'])} posted / "
          f"{len(state['known'])} known articles")


if __name__ == "__main__":
    main()

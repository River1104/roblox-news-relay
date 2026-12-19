"""
Fetch Roblox newsroom posts and send NEW ones to a Discord webhook.
Designed to run on a GitHub Actions cron — free, no server, no trial.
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

WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]
NEWSROOM = os.getenv("NEWS_URL", "https://corp.roblox.com/newsroom")
FEED_URL = os.getenv("FEED_URL", "").strip()  # optional RSS/Atom fallback
STATE = Path("seen.json")
HEARTBEAT = Path("last_run.txt")
MAX_PER_RUN = int(os.getenv("MAX_PER_RUN", "4"))
BACKFILL = os.getenv("BACKFILL", "false").lower() in ("1", "true", "yes")

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; RobloxNewsRelay/1.0)"}
MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"


def load_seen() -> set[str]:
    if STATE.exists():
        try:
            return set(json.loads(STATE.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            pass
    return set()


def save_seen(seen: set[str]) -> None:
    STATE.write_text(json.dumps(sorted(seen)[-1000:]), encoding="utf-8")


def get(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return r.text


def clean(text: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


def from_html(body: str) -> list[dict]:
    soup = BeautifulSoup(body, "html.parser")
    out, urls = [], set()

    for a in soup.find_all("a", href=True):
        url = urljoin(NEWSROOM, a["href"])
        if "/newsroom/" not in url or url in urls:
            continue
        if url.rstrip("/").endswith("/newsroom") or "?" in url:
            continue

        title = a.get_text(" ", strip=True)
        title = re.sub(r"\bRead more\b", "", title, flags=re.I).strip(" |–-")
        if not title or len(title) < 8 or title.lower() in ("newsroom", "all news"):
            continue
        # Prefer the nearest heading when link text is a jumble of category + title
        parent = a.find_parent(["article", "div", "li"]) or a.parent
        heading = parent.find(["h1", "h2", "h3", "h4"]) if parent else None
        if heading and heading.get_text(strip=True) and len(heading.get_text(strip=True)) > 8:
            title = heading.get_text(" ", strip=True)

        urls.add(url)
        image = None
        if parent:
            img = parent.find("img")
            if img:
                image = img.get("src") or img.get("data-src")
                if image and image.startswith("/"):
                    image = urljoin(NEWSROOM, image)

        summary, when = "", None
        if parent:
            blob = parent.get_text(" ", strip=True)
            m = re.search(rf"{MONTHS}\s+\d{{1,2}},?\s+20\d{{2}}", blob)
            if m:
                summary = clean(blob.replace(title, "", 1))[:280]
                try:
                    when = datetime.strptime(
                        re.sub(r"\s+", " ", m.group(0)).replace(",", ""), "%b %d %Y"
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    pass

        out.append({
            "id": url,
            "title": title[:256],
            "url": url,
            "summary": summary,
            "image": image,
            "when": when,
        })
    return out


def from_feed(body: str) -> list[dict]:
    soup = BeautifulSoup(body, "xml")
    out = []
    for node in soup.find_all(["item", "entry"])[:30]:
        def txt(tag):
            el = node.find(tag)
            return clean(el.get_text()) if el else ""
        url = txt("link")
        if not url:
            link = node.find("link", href=True)
            url = link["href"] if link else ""
        if not url:
            continue
        out.append({"id": txt("guid") or url, "title": txt("title") or "Untitled",
                    "url": url, "summary": txt("description") or txt("summary"),
                    "image": None, "when": None})
    return out


def embed(item: dict) -> dict:
    e = {
        "title": item["title"],
        "url": item["url"],
        "color": 15158332,
        "footer": {"text": "Roblox Newsroom"},
    }
    if item["summary"]:
        e["description"] = item["summary"][:280] + ("…" if len(item["summary"]) > 280 else "")
    if item["image"] and item["image"].startswith("http"):
        e["image"] = {"url": item["image"]}
    if item["when"]:
        e["timestamp"] = item["when"].isoformat()
    return e


def post(item: dict) -> None:
    r = requests.post(
        WEBHOOK + ("&wait=true" if "?" in WEBHOOK else "?wait=true"),
        json={"embeds": [embed(item)]},
        headers={"Content-Type": "application/json"},
        timeout=25,
    )
    r.raise_for_status()


def main() -> None:
    HEARTBEAT.write_text(datetime.now(timezone.utc).isoformat() + "\n", encoding="utf-8")
    seen = load_seen()

    try:
        items = from_feed(get(FEED_URL)) if FEED_URL else from_html(get(NEWSROOM))
    except requests.RequestException as exc:
        print(f"[warn] fetch failed: {exc}")
        return

    if not items:
        print("[warn] no articles parsed — page layout may have changed")
        return

    fresh = [i for i in items if i["id"] not in seen]
    if not fresh:
        print("[ok] nothing new")
        return

    if not STATE.exists() and not BACKFILL:
        seen.update(i["id"] for i in items)
        save_seen(seen)
        print(f"[init] seeded {len(items)} existing posts; only new ones will post")
        return

    for item in reversed(fresh[:MAX_PER_RUN]):
        try:
            post(item)
            seen.add(item["id"])
            print(f"[ok] posted: {item['title']}")
            time.sleep(1)
        except requests.RequestException as exc:
            print(f"[error] webhook post failed: {exc}")
            break
    save_seen(seen)


if __name__ == "__main__":
    main()

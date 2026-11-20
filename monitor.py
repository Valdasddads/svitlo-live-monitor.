#!/usr/bin/env python3
"""
SVITLO.LIVE BACKGROUND MONITOR
Independent emergency-alert monitor for Kostopil / Rivne oblast.
Runs from GitHub Actions and sends alerts to a private ntfy topic.
"""

from __future__ import annotations

import json
import os
import re
import sys
import hashlib
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

STATE_FILE = Path("state.json")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
CHANNEL_URL = "https://t.me/s/Voiennyi_Kostopil"
SOURCES = [
    ("Rivneoblenergo", "https://www.roe.vsei.ua/news/"),
    ("Rivne OVA", "https://www.rv.gov.ua/"),
]
MAX_AGE_HOURS = 12
TIMEOUT = 25
UA = "Mozilla/5.0 (compatible; SVITLO-LIVE-Monitor/1.0; +https://github.com/)"

RESTORE_WORDS = (
    "відновлено", "відновили", "повернули світло", "заживили",
    "усунули", "ліквідовано", "електропостачання віднов",
)
ACTIVE_WORDS = (
    "аварійн", "аварійне відключення", "аварий", "відключенн",
    "знеструм", "без електроенергі", "відсутнє електропостачання",
    "пошкодження мереж", "припинено електропостачання",
)
CITY_WORDS = ("костопіль", "костополь", "костопільська громада", "костопольский")
REGION_WORDS = ("рівненська область", "рівненщин", "рівненський район", "рівненської області")

session = requests.Session()
session.headers.update({"User-Agent": UA})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"seen": [], "active": {}, "last_run": None}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state is not an object")
        data.setdefault("seen", [])
        data.setdefault("active", {})
        return data
    except Exception:
        return {"seen": [], "active": {}, "last_run": None}


def save_state(state: dict) -> None:
    state["seen"] = list(dict.fromkeys(state.get("seen", [])))[-500:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def classify(text: str) -> Optional[str]:
    t = re.sub(r"\s+", " ", text.lower())
    # Restoration is checked first so phrases like "ліквідація аварії" don't
    # accidentally become a fresh active outage.
    if any(word in t for word in RESTORE_WORDS):
        return "restored"
    if any(word in t for word in ACTIVE_WORDS):
        return "active"
    return None


def scope_of(text: str) -> Optional[str]:
    t = text.lower()
    if any(word in t for word in CITY_WORDS):
        return "city"
    if any(word in t for word in REGION_WORDS):
        return "region"
    return None


def stable_id(source: str, url: str, text: str) -> str:
    raw = f"{source}|{url}|{text[:500]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def fetch(url: str) -> str:
    response = session.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    response.encoding = response.apparent_encoding or response.encoding
    return response.text


def collect_telegram() -> list[dict]:
    html = fetch(CHANNEL_URL)
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for wrap in soup.select(".tgme_widget_message_wrap"):
        body = wrap.select_one(".tgme_widget_message_text")
        if not body:
            continue
        text = body.get_text(" ", strip=True)
        kind = classify(text)
        scope = scope_of(text)
        if not kind or not scope:
            continue

        time_el = wrap.select_one("time[datetime]")
        published = parse_dt(time_el.get("datetime") if time_el else None)
        if published and utcnow() - published > timedelta(hours=MAX_AGE_HOURS):
            continue

        post = wrap.get("data-post", "")
        link = f"https://t.me/{post}" if post else CHANNEL_URL
        found.append({
            "id": stable_id("Telegram", link, text),
            "source": "Telegram · Воєнний Костопіль",
            "url": link,
            "text": text[:1200],
            "kind": kind,
            "scope": scope,
            "published": published.isoformat() if published else None,
        })
    return found


def extract_date(container) -> Optional[datetime]:
    for el in container.select("time[datetime], time, .date, .news-date, .post-date, .entry-date"):
        value = el.get("datetime") or el.get_text(" ", strip=True)
        dt = parse_dt(value)
        if dt:
            return dt
        # Common Ukrainian date formats: 20.11.2026, 20/11/2026
        m = re.search(r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b", value or "")
        if m:
            try:
                return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)), tzinfo=timezone.utc)
            except ValueError:
                pass
    return None


def collect_news(source_name: str, page_url: str) -> list[dict]:
    html = fetch(page_url)
    soup = BeautifulSoup(html, "html.parser")
    candidates = soup.select("article, .news-item, .post, .entry, .news, .article")
    if not candidates:
        candidates = [soup]
    found = []
    for item in candidates[:80]:
        text = item.get_text(" ", strip=True)
        if len(text) < 45:
            continue
        kind = classify(text)
        scope = scope_of(text)
        if not kind or not scope:
            continue
        published = extract_date(item)
        # On a news listing, ignore entries whose date is absent or stale.
        # This avoids treating old archive text as a new outage.
        if not published or utcnow() - published > timedelta(hours=MAX_AGE_HOURS):
            continue
        a = item.select_one("a[href]")
        link = urljoin(page_url, a.get("href")) if a else page_url
        found.append({
            "id": stable_id(source_name, link, text),
            "source": source_name,
            "url": link,
            "text": text[:1200],
            "kind": kind,
            "scope": scope,
            "published": published.isoformat(),
        })
    return found


def send_ntfy(event: dict) -> None:
    if not NTFY_TOPIC:
        raise RuntimeError("Missing NTFY_TOPIC GitHub secret")
    if event["kind"] == "active":
        title = "АВАРІЙНЕ ВІДКЛЮЧЕННЯ"
        priority = "high"
        tags = "warning,rotating_light"
        prefix = "Немає підтвердження відновлення."
    else:
        title = "ПОВІДОМЛЕННЯ ПРО ВІДНОВЛЕННЯ"
        priority = "default"
        tags = "white_check_mark,green_heart"
        prefix = "Надійшло повідомлення про відновлення."
    area = "Костопіль" if event["scope"] == "city" else "Рівненщина"
    message = f"{prefix}\n{area}\nДжерело: {event['source']}\n\n{event['text'][:900]}\n\n{event['url']}"
    response = session.post(
        f"{NTFY_SERVER}/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": priority,
            "Tags": tags,
            "Click": event["url"],
        },
        timeout=TIMEOUT,
    )
    response.raise_for_status()


def main() -> int:
    state = load_state()
    seen = set(state.get("seen", []))
    events: list[dict] = []
    errors = []

    collectors = [
        ("Telegram", collect_telegram),
        ("Rivneoblenergo", lambda: collect_news(*SOURCES[0])),
        ("Rivne OVA", lambda: collect_news(*SOURCES[1])),
    ]
    for name, collector in collectors:
        try:
            events.extend(collector())
            print(f"[OK] {name}")
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
            print(f"[WARN] {errors[-1]}")

    # Send oldest first, city alerts before region-wide alerts at equal time.
    events.sort(key=lambda e: (
        e.get("published") or "",
        0 if e["scope"] == "city" else 1,
    ))

    sent = 0
    active = state.setdefault("active", {})
    for event in events:
        if event["id"] in seen:
            continue
        key = event["scope"]
        previous = active.get(key)
        # Avoid repeated "active" alerts while the same area is already active.
        if event["kind"] == "active" and previous == "active":
            seen.add(event["id"])
            continue
        try:
            send_ntfy(event)
            sent += 1
            seen.add(event["id"])
            active[key] = event["kind"]
            print(f"[SENT] {event['kind']} / {key} / {event['source']}")
        except Exception as exc:
            print(f"[ERROR] ntfy send failed: {exc}")
            # Don't mark as seen; next scheduled run can retry.

    state["seen"] = list(seen)[-500:]
    state["last_run"] = utcnow().isoformat()
    save_state(state)

    print(f"Finished. Events found: {len(events)}; notifications sent: {sent}; source errors: {len(errors)}")
    # A source outage shouldn't stop the next scheduled run. But report failure
    # if every source failed, so GitHub Actions shows a red run.
    if len(errors) == len(collectors):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

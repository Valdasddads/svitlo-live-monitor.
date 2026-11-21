
#!/usr/bin/env python3
"""
SVITLO.LIVE BACKGROUND MONITOR 3.1
Emergency alerts + planned electricity schedule notifications.
Kostopil / Rivne oblast / Queue 2.1
GitHub Actions + ntfy.sh
"""

from __future__ import annotations

import json
import os
import re
import sys
import hashlib
from datetime import datetime, timedelta, timezone, date
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup


# =========================================================
# CONFIGURATION
# =========================================================

STATE_FILE = Path("state.json")

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get(
    "NTFY_SERVER", "https://ntfy.sh"
).rstrip("/")

CHANNEL_URL = "https://t.me/s/Voiennyi_Kostopil"

SOURCES = [
    ("Rivneoblenergo", "https://www.roe.vsei.ua/news/"),
    ("Rivne OVA", "https://www.rv.gov.ua/"),
]

API_URL = "https://dtek-api.svitlo-proxy.workers.dev/"
REGION = "rivnenska-oblast"
QUEUE = "2.1"

TIMEZONE = ZoneInfo("Europe/Kyiv")

MAX_AGE_HOURS = 12
TIMEOUT = 25

SCHEDULE_PRE_ALERT_MINUTES = (30, 15, 5)

# Retry window for notifications if a previous send failed.
SCHEDULE_RETRY_MINUTES = 20

UA = (
    "Mozilla/5.0 (compatible; SVITLO-LIVE-Monitor/3.1; "
    "+https://github.com/)"
)

RESTORE_WORDS = (
    "відновлено",
    "відновили",
    "повернули світло",
    "заживили",
    "усунули",
    "ліквідовано",
    "електропостачання віднов",
)

ACTIVE_WORDS = (
    "аварійн",
    "аварійне відключення",
    "аварий",
    "відключенн",
    "знеструм",
    "без електроенергі",
    "відсутнє електропостачання",
    "пошкодження мереж",
    "припинено електропостачання",
)

CITY_WORDS = (
    "костопіль",
    "костополь",
    "костопільська громада",
    "костопольский",
)

REGION_WORDS = (
    "рівненська область",
    "рівненщин",
    "рівненський район",
    "рівненської області",
)

session = requests.Session()
session.headers.update({"User-Agent": UA})


# =========================================================
# TIME AND STATE
# =========================================================

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def localnow() -> datetime:
    return datetime.now(TIMEZONE)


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
    default = {
        "seen": [],
        "active": {},
        "last_run": None,
        "schedule_seen": [],
        "source_status": {},
        "daily_stats": {},
        "daily_summary_sent": None,
    }

    if not STATE_FILE.exists():
        return default

    try:
        data = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

        if not isinstance(data, dict):
            return default

        data.setdefault("seen", [])
        data.setdefault("active", {})
        data.setdefault("last_run", None)
        data.setdefault("schedule_seen", [])

        return data

    except Exception as exc:
        print(f"[WARN] State loading failed: {exc}")
        return default


def save_state(state: dict) -> None:
    state["seen"] = list(
        dict.fromkeys(state.get("seen", []))
    )[-500:]

    state["schedule_seen"] = list(
        dict.fromkeys(state.get("schedule_seen", []))
    )[-500:]

    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# =========================================================
# EMERGENCY DETECTION
# =========================================================

def classify(text: str) -> Optional[str]:
    t = re.sub(r"\s+", " ", text.lower())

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

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:24]


def fetch(url: str) -> str:
    response = session.get(url, timeout=TIMEOUT)
    response.raise_for_status()

    response.encoding = (
        response.apparent_encoding or response.encoding
    )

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

        published = parse_dt(
            time_el.get("datetime") if time_el else None
        )

        if published and utcnow() - published > timedelta(
            hours=MAX_AGE_HOURS
        ):
            continue

        post = wrap.get("data-post", "")

        link = (
            f"https://t.me/{post}"
            if post else CHANNEL_URL
        )

        found.append({
            "id": stable_id("Telegram", link, text),
            "source": "Telegram · Воєнний Костопіль",
            "url": link,
            "text": text[:1200],
            "kind": kind,
            "scope": scope,
            "published": (
                published.isoformat() if published else None
            ),
        })

    return found


def extract_date(container) -> Optional[datetime]:
    selectors = (
        "time[datetime], time, .date, .news-date, "
        ".post-date, .entry-date"
    )

    for el in container.select(selectors):
        value = (
            el.get("datetime")
            or el.get_text(" ", strip=True)
        )

        dt = parse_dt(value)

        if dt:
            return dt

        match = re.search(
            r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b",
            value or "",
        )

        if match:
            try:
                return datetime(
                    int(match.group(3)),
                    int(match.group(2)),
                    int(match.group(1)),
                    tzinfo=timezone.utc,
                )
            except ValueError:
                pass

    return None


def collect_news(
    source_name: str,
    page_url: str
) -> list[dict]:

    html = fetch(page_url)
    soup = BeautifulSoup(html, "html.parser")

    candidates = soup.select(
        "article, .news-item, .post, .entry, .news, .article"
    )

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

        if not published:
            continue

        if utcnow() - published > timedelta(
            hours=MAX_AGE_HOURS
        ):
            continue

        link_el = item.select_one("a[href]")

        link = (
            urljoin(page_url, link_el.get("href"))
            if link_el else page_url
        )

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


# =========================================================
# NTFY SENDER
# =========================================================

def post_ntfy(
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "",
    click_url: str = "",
) -> None:

    if not NTFY_TOPIC:
        raise RuntimeError(
            "Missing NTFY_TOPIC GitHub secret"
        )

    # HTTP header values must be ASCII-safe.
    # Ukrainian text stays in the UTF-8 message body.
    if not title.isascii():
        raise ValueError(
            "ntfy Title header must contain ASCII characters"
        )

    headers = {
        "Title": title,
        "Priority": priority,
    }

    if tags:
        headers["Tags"] = tags

    if click_url:
        headers["Click"] = click_url

    response = session.post(
        f"{NTFY_SERVER}/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers=headers,
        timeout=TIMEOUT,
    )

    response.raise_for_status()


def notify_source_status(name: str, failed: bool, detail: str = "") -> None:
    """Send one ntfy alert when a source changes between healthy and failed."""
    title = "MONITOR SOURCE ERROR" if failed else "MONITOR SOURCE RECOVERED"
    priority = "high" if failed else "default"
    tags = "warning,rotating_light" if failed else "white_check_mark"
    status = "перестало відповідати" if failed else "знову працює"
    message = f"Джерело: {name}\nСтатус: {status}"
    if detail:
        message += f"\nДеталі: {detail[:700]}"
    post_ntfy(title, message, priority=priority, tags=tags)


def write_dashboard_data(state: dict) -> None:
    """Publish a small, public-safe JSON snapshot for the static dashboard."""
    public_state = {
        "updated_at": utcnow().isoformat(),
        "last_run": state.get("last_run"),
        "active": state.get("active", {}),
        "source_status": state.get("source_status", {}),
        "daily_stats": state.get("daily_stats", {}),
        "schedule_updated_at": state.get("schedule_updated_at"),
        "schedule_transitions": state.get("schedule_transitions", []),
        "region": "Костопіль / Рівненська область",
        "queue": QUEUE,
        "timezone": "Europe/Kyiv",
    }
    output = Path("docs/status.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(public_state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def send_daily_summary(stats: dict, errors: list[str]) -> None:
    title = "SVITLO.LIVE DAILY REPORT"
    message = (
        f"Щоденний звіт SVITLO.LIVE\n"
        f"Дата: {localnow().strftime('%d.%m.%Y')}\n"
        f"Аварійних подій виявлено: {stats.get('emergency_events', 0)}\n"
        f"Аварійних сповіщень: {stats.get('emergency_notifications', 0)}\n"
        f"Сповіщень графіка: {stats.get('schedule_notifications', 0)}\n"
        f"Помилок джерел за день: {stats.get('source_errors', 0)}\n"
        f"Останній запуск: {localnow().strftime('%H:%M:%S')} (Київ)"
    )
    if errors:
        message += "\n\nОстанні помилки:\n" + "\n".join(errors[-5:])
    post_ntfy(title, message, priority="default", tags="bar_chart,calendar")


# =========================================================
# EMERGENCY NOTIFICATIONS
# =========================================================

def send_ntfy(event: dict) -> None:

    if event["kind"] == "active":
        title = "EMERGENCY POWER OUTAGE"
        priority = "high"
        tags = "warning,rotating_light"
        prefix = "Немає підтвердження відновлення."

    else:
        title = "POWER RESTORATION REPORTED"
        priority = "default"
        tags = "white_check_mark,green_heart"
        prefix = "Надійшло повідомлення про відновлення."

    area = (
        "Костопіль"
        if event["scope"] == "city"
        else "Рівненщина"
    )

    message = (
        f"{prefix}\n"
        f"{area}\n"
        f"Джерело: {event['source']}\n\n"
        f"{event['text'][:900]}\n\n"
        f"{event['url']}"
    )

    post_ntfy(
        title=title,
        message=message,
        priority=priority,
        tags=tags,
        click_url=event["url"],
    )


# =========================================================
# SCHEDULE API
# =========================================================

def unwrap_api(data):
    for _ in range(8):

        if isinstance(data, str):
            try:
                data = json.loads(data)
                continue
            except Exception:
                break

        if not isinstance(data, dict):
            break

        if isinstance(data.get("regions"), list):
            return data

        next_data = None

        for key in ("body", "data", "result"):
            if key in data:
                next_data = data[key]
                break

        if next_data is None:
            break

        data = next_data

    if (
        isinstance(data, dict)
        and isinstance(data.get("regions"), list)
    ):
        return data

    raise ValueError(
        "Could not find regions in schedule API response"
    )


def fetch_schedule_api() -> dict:
    response = session.get(
        API_URL,
        timeout=TIMEOUT,
    )

    response.raise_for_status()

    try:
        raw = response.json()
    except Exception:
        raw = response.text

    data = unwrap_api(raw)

    region = next(
        (
            item for item in data.get("regions", [])
            if item.get("cpu") == REGION
        ),
        None,
    )

    if not region:
        raise ValueError(
            f"Region not found: {REGION}"
        )

    schedules = region.get("schedule", {})

    queue_schedule = schedules.get(QUEUE)

    if not isinstance(queue_schedule, dict):
        raise ValueError(
            f"Queue not found: {QUEUE}"
        )

    return {
        "data": data,
        "schedule": queue_schedule,
    }


def get_schedule_days(queue_schedule: dict) -> dict:
    today = localnow().date()

    dates = [
        today + timedelta(days=offset)
        for offset in range(7)
    ]

    result = {}

    for day in dates:
        key = day.isoformat()
        slots = queue_schedule.get(key)

        if isinstance(slots, dict):
            result[key] = slots

    return result


def slot_value(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def build_schedule_transitions(
    days: dict
) -> list[dict]:

    transitions = []

    for day_string, slots in sorted(days.items()):

        try:
            day = date.fromisoformat(day_string)
        except ValueError:
            continue

        parsed_slots = []

        for key, value in slots.items():

            match = re.fullmatch(
                r"(\d{2}):(\d{2})",
                str(key),
            )

            if not match:
                continue

            hour = int(match.group(1))
            minute = int(match.group(2))

            if hour > 23 or minute not in (0, 30):
                continue

            parsed_slots.append((
                hour * 60 + minute,
                slot_value(value),
            ))

        parsed_slots.sort(
            key=lambda item: item[0]
        )

        for index in range(1, len(parsed_slots)):

            previous_minutes, previous_value = (
                parsed_slots[index - 1]
            )

            current_minutes, current_value = (
                parsed_slots[index]
            )

            if current_minutes - previous_minutes != 30:
                continue

            if previous_value not in (1, 2):
                continue

            if current_value not in (1, 2):
                continue

            if previous_value == current_value:
                continue

            hour = current_minutes // 60
            minute = current_minutes % 60

            boundary = datetime(
                day.year,
                day.month,
                day.day,
                hour,
                minute,
                tzinfo=TIMEZONE,
            )

            transitions.append({
                "time": boundary,
                "new_value": current_value,
                "old_value": previous_value,
                "day": day_string,
            })

    return transitions


def schedule_event_id(
    transition: dict,
    stage: str
) -> str:

    raw = (
        f"{QUEUE}|{transition['day']}|"
        f"{transition['time'].isoformat()}|"
        f"{transition['new_value']}|{stage}"
    )

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:24]


# =========================================================
# PLANNED SCHEDULE NOTIFICATIONS
# =========================================================

def send_schedule_notification(
    transition: dict,
    stage: str,
) -> None:

    turning_on = transition["new_value"] == 1

    clock = transition["time"].strftime("%H:%M")
    day = transition["time"].strftime("%d.%m.%Y")

    if turning_on:
        action = "POWER ON"
        tags = "white_check_mark,green_heart"
        expected = (
            "За графіком електропостачання має відновитися."
        )

    else:
        action = "POWER OFF"
        tags = "warning,red_circle"
        expected = (
            "За графіком має розпочатися відключення."
        )

    priority = (
        "high"
        if stage.startswith("pre")
        else "default"
    )

    if stage.startswith("pre"):

        minutes = int(stage[3:])
        title = f"IN {minutes} MINUTES: {action}"

        message = (
            f"Нагадування для черги {QUEUE}\n\n"
            f"{expected}\n"
            f"Запланований час: {clock}\n"
            f"Дата: {day}\n"
            f"Регіон: Рівненська область\n\n"
            f"Це плановий графік, а не підтвердження "
            f"фактичного перемикання."
        )

    else:

        title = f"SCHEDULE: {action}"

        message = (
            f"Настав запланований час зміни "
            f"електропостачання.\n\n"
            f"{expected}\n"
            f"Час: {clock}\n"
            f"Дата: {day}\n"
            f"Регіон: Рівненська область\n"
            f"Черга: {QUEUE}\n\n"
            f"Фактична поява або зникнення світла "
            f"може відрізнятися від графіка."
        )

    post_ntfy(
        title=title,
        message=message,
        priority=priority,
        tags=tags,
    )


def process_schedule(
    state: dict,
    now: datetime
) -> int:

    print("[SCHEDULE] Downloading schedule...")

    result = fetch_schedule_api()

    days = get_schedule_days(
        result["schedule"]
    )

    if not days:
        raise ValueError(
            f"No schedule data for today/tomorrow, queue {QUEUE}"
        )

    print(
        f"[SCHEDULE] Region: {REGION}; "
        f"queue: {QUEUE}; "
        f"dates: {', '.join(days.keys())}"
    )

    transitions = build_schedule_transitions(days)
    state["schedule_transitions"] = [
        {
            "time": item["time"].isoformat(),
            "new_value": item["new_value"],
            "old_value": item["old_value"],
            "day": item["day"],
        }
        for item in transitions
    ]
    state["schedule_updated_at"] = now.isoformat()

    if not transitions:
        print(
            "[SCHEDULE] No confirmed transitions found."
        )
        return 0

    schedule_seen = set(
        state.get("schedule_seen", [])
    )

    sent = 0

    for transition in transitions:

        boundary = transition["time"]

        stages = [
            *[
                (
                    f"pre{minutes}",
                    boundary - timedelta(minutes=minutes),
                )
                for minutes in SCHEDULE_PRE_ALERT_MINUTES
            ],
            ("start", boundary),
        ]

        for stage, due_time in stages:

            event_id = schedule_event_id(
                transition,
                stage,
            )

            if event_id in schedule_seen:
                continue

            # Retry window: if a send failed or a GitHub run
            # was delayed, the event can still be delivered.
            earliest = now - timedelta(
                minutes=SCHEDULE_RETRY_MINUTES
            )

            if not (earliest < due_time <= now):
                continue

            try:

                send_schedule_notification(
                    transition,
                    stage,
                )

                # Mark as sent only after successful HTTP response.
                schedule_seen.add(event_id)
                sent += 1

                print(
                    f"[SCHEDULE SENT] {stage} / "
                    f"{boundary.strftime('%d.%m %H:%M')} / "
                    f"value={transition['new_value']}"
                )

            except Exception as exc:

                print(
                    f"[SCHEDULE ERROR] "
                    f"{stage} / "
                    f"{boundary.strftime('%d.%m %H:%M')} / "
                    f"{exc}"
                )

    state["schedule_seen"] = list(
        schedule_seen
    )[-500:]

    print(
        f"[SCHEDULE] Transitions found: {len(transitions)}; "
        f"notifications sent: {sent}"
    )

    return sent


# =========================================================
# MAIN
# =========================================================

def main() -> int:

    state = load_state()

    seen = set(
        state.get("seen", [])
    )

    events: list[dict] = []
    errors = []
    source_status = state.setdefault("source_status", {})
    today_key = localnow().date().isoformat()
    stats = state.setdefault("daily_stats", {})
    if stats.get("date") != today_key:
        stats.clear()
        stats.update({
            "date": today_key,
            "emergency_events": 0,
            "emergency_notifications": 0,
            "schedule_notifications": 0,
            "source_errors": 0,
        })

    collectors = [
        ("Telegram", collect_telegram),
        (
            "Rivneoblenergo",
            lambda: collect_news(*SOURCES[0]),
        ),
        (
            "Rivne OVA",
            lambda: collect_news(*SOURCES[1]),
        ),
    ]

    for name, collector in collectors:

        try:

            collected = collector()
            events.extend(collected)
            if source_status.get(name) == "error":
                try:
                    notify_source_status(name, False)
                except Exception as notify_exc:
                    print(f"[WARN] Recovery notification failed for {name}: {notify_exc}")
            source_status[name] = "ok"

            print(
                f"[OK] {name}: {len(collected)} events"
            )

        except Exception as exc:

            errors.append(
                f"{name}: {type(exc).__name__}: {exc}"
            )
            stats["source_errors"] = stats.get("source_errors", 0) + 1
            if source_status.get(name) != "error":
                try:
                    notify_source_status(name, True, errors[-1])
                except Exception as notify_exc:
                    print(f"[WARN] Error notification failed for {name}: {notify_exc}")
            source_status[name] = "error"

            print(
                f"[WARN] {errors[-1]}"
            )

    # Emergency events: oldest first, city before region.
    events.sort(
        key=lambda event: (
            event.get("published") or "",
            0 if event["scope"] == "city" else 1,
        )
    )

    sent_emergency = 0
    stats["emergency_events"] = len(events)

    active = state.setdefault(
        "active",
        {}
    )

    for event in events:

        if event["id"] in seen:
            continue

        key = event["scope"]
        previous = active.get(key)

        if (
            event["kind"] == "active"
            and previous == "active"
        ):
            seen.add(event["id"])
            continue

        try:

            send_ntfy(event)

            sent_emergency += 1
            stats["emergency_notifications"] = stats.get("emergency_notifications", 0) + 1
            seen.add(event["id"])
            active[key] = event["kind"]

            print(
                f"[SENT] Emergency {event['kind']} / "
                f"{key} / {event['source']}"
            )

        except Exception as exc:

            print(
                f"[ERROR] Emergency ntfy send failed: {exc}"
            )

    state["seen"] = list(seen)[-500:]

    # Planned schedule monitoring.
    try:

        sent_schedule = process_schedule(
            state,
            localnow(),
        )
        stats["schedule_notifications"] = stats.get("schedule_notifications", 0) + sent_schedule
        if source_status.get("Schedule API") == "error":
            try:
                notify_source_status("Schedule API", False)
            except Exception as notify_exc:
                print(f"[WARN] Recovery notification failed for Schedule API: {notify_exc}")
        source_status["Schedule API"] = "ok"

    except Exception as exc:

        errors.append(
            f"Schedule API: {type(exc).__name__}: {exc}"
        )
        stats["source_errors"] = stats.get("source_errors", 0) + 1
        if source_status.get("Schedule API") != "error":
            try:
                notify_source_status("Schedule API", True, errors[-1])
            except Exception as notify_exc:
                print(f"[WARN] Error notification failed for Schedule API: {notify_exc}")
        source_status["Schedule API"] = "error"

        print(
            f"[SCHEDULE WARN] {errors[-1]}"
        )

        sent_schedule = 0

    state["last_run"] = utcnow().isoformat()

    # Send one daily report after 21:00 Kyiv time.
    if localnow().hour >= 21 and state.get("daily_summary_sent") != today_key:
        try:
            send_daily_summary(stats, errors)
            state["daily_summary_sent"] = today_key
            print("[REPORT] Daily summary sent.")
        except Exception as exc:
            print(f"[REPORT WARN] Daily summary failed: {exc}")

    save_state(state)
    try:
        write_dashboard_data(state)
        print("[DASHBOARD] Public status snapshot updated.")
    except Exception as exc:
        print(f"[DASHBOARD WARN] Could not write dashboard data: {exc}")

    print("")
    print("========================================")
    print("SVITLO.LIVE MONITOR 3.1 FINISHED")
    print(f"Emergency events found: {len(events)}")
    print(
        f"Emergency notifications sent: {sent_emergency}"
    )
    print(
        f"Schedule notifications sent: {sent_schedule}"
    )
    print(f"Source/API errors: {len(errors)}")
    print("========================================")

    # Fail only if all emergency sources and schedule API failed.
    if len(errors) == len(collectors) + 1:
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())

"""BookMyShow notifier for Avengers: Doomsday at Rakki Cinemas.

Checks the BookMyShow venue API for 17, 18 and 19 December 2026.
A new session on any of those dates triggers an email, regardless of its time.
Preferred time windows are included as a label in the notification only.
"""

import json
import os
import re
import sys
from datetime import datetime
from html import escape
from pathlib import Path

import requests

# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------
VENUE_CODE = os.getenv("BMS_VENUE_CODE", "RAKK").strip()
REGION_CODE = os.getenv("BMS_REGION_CODE", "CHEN").strip()
REGION_SLUG = os.getenv("BMS_REGION_SLUG", "chennai").strip()
TARGET_DATES = [
    value.strip()
    for value in os.getenv(
        "BMS_TARGET_DATES", "20261217,20261218,20261219"
    ).split(",")
    if value.strip()
]
MOVIE_KEYWORDS = ("avengers", "doomsday")
VENUE_NAME = "Rakki Cinemas - OMR, Kelambakkam"
STATE_FILE = Path(os.getenv("BMS_STATE_FILE", "bms_state.json"))
WATCH_ID = "avengers_doomsday_rakki_dec2026_v1"

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
RESEND_TO_EMAIL = os.getenv("RESEND_TO_EMAIL", "").strip()
RESEND_FROM_EMAIL = os.getenv(
    "RESEND_FROM_EMAIL", "onboarding@resend.dev"
).strip()

API_URL = "https://in.bookmyshow.com/api/v3/mobile/showtimes/byvenue"
BOOKING_URL = (
    "https://in.bookmyshow.com/cinemas/chennai/"
    "rakki-cinemas-omr-kelambakkam/buytickets/RAKK"
)

# Windows are only labels. They NEVER filter out a show.
PREFERRED_WINDOWS = {
    "20261217": (15 * 60, 19 * 60, "3:00 PM–7:00 PM"),
    "20261218": (15 * 60, 19 * 60, "3:00 PM–7:00 PM"),
    "20261219": (20 * 60, 23 * 60, "8:00 PM–11:00 PM"),
}

AVAILABILITY = {
    "0": "Sold out",
    "1": "Almost full",
    "2": "Filling fast",
    "3": "Available",
}


def date_label(date_code: str) -> str:
    try:
        return datetime.strptime(date_code, "%Y%m%d").strftime("%a, %d %b %Y")
    except ValueError:
        return date_code


def parse_time_minutes(show_time: str, show_time_code: str = ""):
    """Return minutes after midnight, supporting display times and HHMM codes."""
    value = str(show_time or "").strip().upper()
    if value:
        for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M", "%H:%M:%S"):
            try:
                parsed = datetime.strptime(value, fmt)
                return parsed.hour * 60 + parsed.minute
            except ValueError:
                pass
        match = re.search(r"\b(\d{1,2}):(\d{2})\s*(AM|PM)?\b", value)
        if match:
            hour, minute = int(match.group(1)), int(match.group(2))
            suffix = match.group(3)
            if suffix == "PM" and hour != 12:
                hour += 12
            elif suffix == "AM" and hour == 12:
                hour = 0
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour * 60 + minute

    code = re.sub(r"\D", "", str(show_time_code or ""))
    if len(code) in (3, 4):
        code = code.zfill(4)
        hour, minute = int(code[:2]), int(code[2:])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute
    return None


def preferred_window_label(date_code: str, minutes):
    window = PREFERRED_WINDOWS.get(date_code)
    if not window:
        return "Outside configured dates"
    start, end, label = window
    if minutes is None:
        return f"Time could not be checked (preferred: {label})"
    if start <= minutes <= end:
        return f"Within preferred window ({label})"
    return f"Outside preferred window ({label})"


def fetch_venue_date(session: requests.Session, date_code: str):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://in.bookmyshow.com/",
        "x-app-code": "WEB",
        "x-region-code": REGION_CODE,
        "x-region-slug": REGION_SLUG,
    }
    params = {
        "dateCode": date_code,
        "venueCode": VENUE_CODE,
        "regionCode": REGION_CODE,
    }
    response = session.get(API_URL, params=params, headers=headers, timeout=25)
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(
            f"BookMyShow returned non-JSON content for {date_code}"
        ) from exc
    if not isinstance(payload, dict) or "ShowDetails" not in payload:
        raise RuntimeError(f"Unexpected BookMyShow response for {date_code}")
    return payload


def is_target_movie(event_title: str, child_name: str) -> bool:
    combined = f"{event_title} {child_name}".lower()
    return all(word in combined for word in MOVIE_KEYWORDS)


def normalize_categories(showtime: dict):
    categories = []
    for category in showtime.get("Categories") or []:
        categories.append({
            "name": str(category.get("PriceDesc") or category.get("CategoryName") or "Ticket"),
            "price": str(category.get("CurPrice") or category.get("Price") or ""),
            "status": str(category.get("AvailStatus") or showtime.get("AvailStatus") or ""),
        })
    if not categories:
        status = str(showtime.get("AvailStatus") or "")
        categories.append({"name": "Tickets", "price": "", "status": status})
    return categories


def extract_target_shows(payload: dict, requested_date: str):
    """Extract only Avengers: Doomsday sessions for the exact requested date."""
    found = []
    details = payload.get("ShowDetails") or []
    returned_dates = [str(item.get("Date") or "") for item in details]

    for detail in details:
        detail_date = str(detail.get("Date") or "")
        # The API may fall back to today's date for an unavailable future date.
        # Never mislabel those fallback sessions as the requested future date.
        if detail_date != requested_date:
            continue

        for event in detail.get("Event") or []:
            event_title = str(event.get("EventTitle") or "")
            for child in event.get("ChildEvents") or []:
                child_name = str(child.get("EventName") or "")
                if not is_target_movie(event_title, child_name):
                    continue

                event_code = str(child.get("EventCode") or event.get("EventCode") or "")
                language = str(child.get("EventLanguage") or "")
                for showtime in child.get("ShowTimes") or []:
                    show_date_time = str(showtime.get("ShowDateTime") or "")
                    # If a full datetime is supplied, confirm its date too.
                    embedded_date = re.sub(r"\D", "", show_date_time)[:8]
                    if len(embedded_date) == 8 and embedded_date != requested_date:
                        continue

                    display_time = str(showtime.get("ShowTime") or "").strip()
                    time_code = str(showtime.get("ShowTimeCode") or "").strip()
                    if not display_time and time_code:
                        minutes = parse_time_minutes("", time_code)
                        if minutes is not None:
                            display_time = datetime(2000, 1, 1, minutes // 60, minutes % 60).strftime("%I:%M %p").lstrip("0")
                    minutes = parse_time_minutes(display_time, time_code)
                    session_id = str(showtime.get("SessionId") or "").strip()
                    screen = str(showtime.get("ScreenName") or "").strip()
                    identity = session_id or f"{display_time}|{screen}|{language}"
                    key = f"{VENUE_CODE}|{requested_date}|{event_code}|{identity}"

                    found.append({
                        "key": key,
                        "venue": VENUE_NAME,
                        "movie": event_title or child_name or "Avengers: Doomsday",
                        "event_name": child_name,
                        "event_code": event_code,
                        "language": language,
                        "date": requested_date,
                        "date_label": date_label(requested_date),
                        "time": display_time or "Time not provided by BookMyShow",
                        "time_code": time_code,
                        "minutes": minutes,
                        "preferred": preferred_window_label(requested_date, minutes),
                        "screen": screen,
                        "categories": normalize_categories(showtime),
                        "availability": AVAILABILITY.get(str(showtime.get("AvailStatus") or ""), "Status not provided"),
                    })

    return found, returned_dates


def load_state():
    try:
        with STATE_FILE.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
        if state.get("watch") != WATCH_ID:
            print("  Existing state belongs to another watch; starting Rakki watch state separately.")
            return {"watch": WATCH_ID, "shows": {}}
        return state
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        return {"watch": WATCH_ID, "shows": {}}


def save_state(state):
    with STATE_FILE.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=False)


def send_email(new_shows):
    if not RESEND_API_KEY or not RESEND_TO_EMAIL:
        print("  Email not sent: configure RESEND_API_KEY and RESEND_TO_EMAIL in GitHub Secrets.")
        return False

    checked_at = datetime.now().strftime("%d %b %Y, %I:%M %p")
    subject = f"Avengers: Doomsday tickets released at Rakki - {len(new_shows)} new show(s)"

    text_lines = [
        "Avengers: Doomsday showtime update - Rakki Cinemas",
        f"Detected: {checked_at}",
        "",
        "Newly detected showtimes:",
    ]
    html_rows = []
    for show in sorted(new_shows, key=lambda item: (item["date"], item["time"])):
        categories_text = ", ".join(
            f"{item['name']} Rs.{item['price']} ({AVAILABILITY.get(item['status'], 'Status unknown')})"
            if item["price"] else f"{item['name']} ({AVAILABILITY.get(item['status'], 'Status unknown')})"
            for item in show["categories"]
        )
        screen_text = f" | Screen: {show['screen']}" if show["screen"] else ""
        language_text = f" | {show['language']}" if show["language"] else ""
        line = (
            f"{show['date_label']} | {show['time']}{screen_text}{language_text} | "
            f"{show['preferred']} | {show['availability']} | {categories_text}"
        )
        text_lines.append(line)
        html_rows.append(
            "<tr>"
            f"<td>{escape(show['date_label'])}</td>"
            f"<td>{escape(show['time'])}</td>"
            f"<td>{escape(show['screen'] or 'Not listed')}</td>"
            f"<td>{escape(show['language'] or 'Not listed')}</td>"
            f"<td>{escape(show['preferred'])}</td>"
            f"<td>{escape(show['availability'])}</td>"
            f"<td>{escape(categories_text or 'Not listed')}</td>"
            "</tr>"
        )

    plain_text = "\n".join(text_lines + ["", f"BookMyShow: {BOOKING_URL}"])
    html_body = f"""<!doctype html>
<html><body style="font-family:Arial,sans-serif;color:#222">
<h2>Avengers: Doomsday - tickets detected at Rakki Cinemas</h2>
<p>Detected: {escape(checked_at)}</p>
<p>New showtimes are reported regardless of their time. Your preferred time window is shown for reference.</p>
<table border="1" cellpadding="7" cellspacing="0" style="border-collapse:collapse">
<tr><th>Date</th><th>Time</th><th>Screen</th><th>Language</th><th>Preferred window</th><th>Availability</th><th>Categories / price</th></tr>
{''.join(html_rows)}
</table>
<p><a href="{escape(BOOKING_URL)}">Open Rakki Cinemas on BookMyShow</a></p>
</body></html>"""

    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "from": RESEND_FROM_EMAIL,
                "to": [RESEND_TO_EMAIL],
                "subject": subject,
                "text": plain_text,
                "html": html_body,
            },
            timeout=20,
        )
        if response.status_code in (200, 201):
            print(f"  Email notification sent to {RESEND_TO_EMAIL}.")
            return True
        print(f"  Resend error {response.status_code}: {response.text[:500]}")
        return False
    except requests.RequestException as exc:
        print(f"  Email request failed: {exc}")
        return False


def main():
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] Avengers: Doomsday - Rakki monitor")
    print(f"  Venue: {VENUE_NAME} ({VENUE_CODE})")
    print(f"  Dates: {', '.join(TARGET_DATES)}")
    print("  Rule: alert for ANY showtime on a target date; preferred hours are informational only.")

    if not TARGET_DATES:
        print("No target dates configured.")
        return 1

    session = requests.Session()
    current_shows = {}
    failed_dates = []

    for date_code in TARGET_DATES:
        try:
            payload = fetch_venue_date(session, date_code)
            shows, returned_dates = extract_target_shows(payload, date_code)
            if date_code not in returned_dates:
                print(
                    f"  {date_code}: date not returned by BookMyShow "
                    f"(API returned {returned_dates or 'no ShowDetails'}); waiting for Rakki to publish it."
                )
            elif shows:
                print(f"  {date_code}: found {len(shows)} Avengers: Doomsday showtime(s).")
            else:
                print(f"  {date_code}: date returned, but Avengers: Doomsday has no listed sessions yet.")
            for show in shows:
                current_shows[show["key"]] = show
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            print(f"  {date_code}: fetch failed: {exc}")
            failed_dates.append(date_code)

    # Do not alter state if any date could not be checked. This avoids losing
    # a notification opportunity after a transient API/network failure.
    if failed_dates:
        print(f"\nCheck incomplete for: {', '.join(failed_dates)}. State was not changed; next run will retry.")
        return 1

    old_state = load_state()
    old_shows = old_state.get("shows", {})
    new_keys = set(current_shows) - set(old_shows)
    newly_detected = [current_shows[key] for key in sorted(new_keys)]

    if newly_detected:
        print(f"\n  {len(newly_detected)} new showtime(s) detected:")
        for show in newly_detected:
            print(
                f"  NEW: {show['date_label']} {show['time']} | "
                f"{show['preferred']} | Screen: {show['screen'] or 'Not listed'}"
            )
        # Only commit the new show keys after successful delivery. If email
        # delivery fails or is not configured, the next run retries the alert.
        if not send_email(newly_detected):
            print("  State was not updated so the notification can be retried next run.")
            return 1
    else:
        print("  No new showtimes since the previous successful check.")

    # Retain previously seen keys as well as currently returned keys. A
    # temporary disappearance from the API must not cause duplicate alerts.
    merged_shows = dict(old_shows)
    merged_shows.update(current_shows)
    save_state({"watch": WATCH_ID, "shows": merged_shows})

    print(f"\n  Tracked showtimes: {len(merged_shows)}")
    print("  Check complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

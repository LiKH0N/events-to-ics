
import json
import os
import re
import sys
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

from icalendar import Calendar, Event, Timezone


ROOT = Path(__file__).resolve().parent.parent
CALENDAR_FILE = ROOT / "events_tpc.ics"

DHAKA = ZoneInfo("Asia/Dhaka")
PRODID = "-//Penguin Meetup//TPC Events//EN"


def extract_field(body, heading):
    """Extract a GitHub issue-form answer by its Markdown heading."""

    pattern = (
        r"^###\s+" + re.escape(heading) +
        r"\s*\n(.*?)(?=^###\s+|\Z)"
    )

    match = re.search(
        pattern,
        body,
        flags=re.MULTILINE | re.DOTALL | re.IGNORECASE
    )

    if not match:
        return ""

    value = match.group(1).strip()

    # Remove GitHub's empty-answer placeholder.
    if value.lower() in ("_no response_", "no response"):
        return ""

    return value


def parse_datetime(value):
    """Parse ISO 8601 and convert to Dhaka local time."""

    if not value:
        raise ValueError("Missing event date/time")

    dt = datetime.fromisoformat(value.strip())

    if dt.tzinfo is None:
        raise ValueError(
            f"Timezone is missing from date: {value}"
        )

    return dt.astimezone(DHAKA)


def collect_links(body):
    """Collect unique URLs from the issue body."""

    links = []

    # Markdown links: [label](https://example.com)
    markdown_links = re.findall(
        r"\[[^\]]*\]\((https?://[^)\s]+)\)",
        body
    )

    # Plain URLs.
    plain_links = re.findall(
        r"https?://[^\s<>]+",
        body
    )

    for url in markdown_links + plain_links:
        url = url.rstrip(".,;!?)\]}'\"")

        if url not in links:
            parsed = urlparse(url)

            if parsed.scheme in ("http", "https") and parsed.netloc:
                links.append(url)

    return links


def clean_location(value):
    return re.sub(r"\s+", " ", value).strip()


def create_calendar():
    """Load the existing calendar or initialize a new one."""

    if CALENDAR_FILE.exists():
        with CALENDAR_FILE.open("rb") as file:
            cal = Calendar.from_ical(file.read())
    else:
        cal = Calendar()
        cal.add("prodid", PRODID)
        cal.add("version", "2.0")
        cal.add("calscale", "GREGORIAN")

    # Ensure the calendar contains Dhaka timezone information.
    if not any(
        component.name == "VTIMEZONE"
        and str(component.get("tzid")) == "Asia/Dhaka"
        for component in cal.subcomponents
    ):
        cal.add_component(
            Timezone.from_tzinfo(DHAKA)
        )

    return cal


def process_issue():
    event_path = os.environ.get(
        "GITHUB_EVENT_PATH",
        "event.json"
    )

    with open(event_path, encoding="utf-8") as file:
        payload = json.load(file)

    issue = payload["issue"]

    # Only process actual event submissions.
    labels = {
        label["name"].lower()
        for label in issue.get("labels", [])
    }

    if "event" not in labels:
        print("Issue does not have the event label. Skipping.")
        return

    issue_number = issue["number"]
    issue_body = issue.get("body") or ""

    # Extract event information.
    title = extract_field(issue_body, "Event Title")

    start_raw = extract_field(
        issue_body,
        "Start Date & Time (ISO 8601 with timezone)"
    )

    end_raw = extract_field(
        issue_body,
        "End Date & Time (ISO 8601 with timezone)"
    )

    short_summary = extract_field(
        issue_body,
        "Short Summary"
    )

    location_name = extract_field(
        issue_body,
        "Location (Short / Display Name)"
    )

    venue_name = extract_field(
        issue_body,
        "Exact Venue Name"
    )

    venue_address = extract_field(
        issue_body,
        "Venue Physical Address"
    )

    registration_url = extract_field(
        issue_body,
        "Registration / RSVP URL"
    )

    # Validate mandatory fields.
    required = {
        "Event Title": title,
        "Start Date": start_raw,
        "End Date": end_raw,
        "Short Summary": short_summary,
        "Location": location_name,
    }

    missing = [
        field for field, value in required.items()
        if not value
    ]

    if missing:
        raise ValueError(
            "Missing required fields: " + ", ".join(missing)
        )

    start = parse_datetime(start_raw)
    end = parse_datetime(end_raw)

    if end <= start:
        raise ValueError("End date must be after start date.")

    # Build the location.
    location_parts = [
        venue_name,
        venue_address,
    ]

    location = clean_location(", ".join(
        part.strip()
        for part in location_parts
        if part and part.strip()
    ))

    if not location:
        location = clean_location(location_name)

    # Collect links.
    links = collect_links(issue_body)

    # Make sure the registration URL is included.
    if registration_url:
        registration_url = registration_url.strip()

        if registration_url not in links:
            links.insert(0, registration_url)

    # Generate the unique event identifier.
    uid = f"tpc-github-issue-{issue_number}@tpc.club"

    cal = create_calendar()

    # Prevent duplicate events when a workflow is rerun.
    for component in cal.walk("VEVENT"):
        if str(component.get("uid")) == uid:
            print(f"Event for issue #{issue_number} already exists.")
            return

    # Create event.
    event = Event()

    event.add("uid", uid)
    event.add("dtstamp", datetime.now(ZoneInfo("UTC")))
    event.add("dtstart", start)
    event.add("dtend", end)
    event.add("summary", title)
    event.add("location", location)

    # Registration URL is the primary event URL.
    if registration_url:
        event.add("url", registration_url)

    # Construct description.
    description = short_summary.strip()

    if links:
        description += "\n\n" + "\n".join(
            f"Link^{index}: {link}"
            for index, link in enumerate(links, start=1)
        )

    event.add("description", description)

    # Keep a reference to the original GitHub issue.
    event.add("comment", f"Source: {issue['html_url']}")

    cal.add_component(event)

    # Save the updated calendar.
    with CALENDAR_FILE.open("wb") as file:
        file.write(cal.to_ical())

    print(
        f"Successfully added '{title}' "
        f"from issue #{issue_number}."
    )


if __name__ == "__main__":
    try:
        process_issue()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)

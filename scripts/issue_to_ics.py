
import json
import os
import re
import sys
import time
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from icalendar import Calendar, Event, Timezone


ROOT = Path(__file__).resolve().parent.parent
CALENDAR_FILE = ROOT / "events_tpc.ics"

DHAKA = ZoneInfo("Asia/Dhaka")
UTC = ZoneInfo("UTC")

PRODID = "-//Penguin Meetup//TPC Events//EN"

REPOSITORY = os.environ.get(
    "GITHUB_REPOSITORY",
    "LiKH0N/events-to-ics"
)


# --------------------------------------------------
# ISSUE FIELD EXTRACTION
# --------------------------------------------------

def extract_field(body, heading):
    """Extract a GitHub issue-form answer by Markdown heading."""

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

    if value.lower() in ("_no response_", "no response"):
        return ""

    return value


def parse_datetime(value):
    """Parse ISO 8601 and convert to Dhaka local time."""

    if not value:
        raise ValueError("Missing event date/time.")

    dt = datetime.fromisoformat(value.strip())

    if dt.tzinfo is None:
        raise ValueError(
            f"Timezone is missing from date: {value}"
        )

    return dt.astimezone(DHAKA)


# --------------------------------------------------
# LINK EXTRACTION
# --------------------------------------------------

def collect_links(body):
    """Collect unique HTTP/HTTPS URLs."""

    links = []

    markdown_links = re.findall(
        r"\[[^\]]*\]\((https?://[^)\s]+)\)",
        body
    )

    plain_links = re.findall(
        r"https?://[^\s<>]+",
        body
    )

    for url in markdown_links + plain_links:

        # Remove punctuation accidentally captured after URLs.
        url = url.rstrip(".,;!?)]}'\"")

        if url in links:
            continue

        parsed = urlparse(url)

        if parsed.scheme in ("http", "https") and parsed.netloc:
            links.append(url)

    return links


def clean_location(value):
    return re.sub(r"\s+", " ", value).strip()


# --------------------------------------------------
# CALENDAR MANAGEMENT
# --------------------------------------------------

def create_calendar(rebuild=False):
    """
    Create a new calendar when rebuilding.
    Otherwise preserve the existing calendar.
    """

    if not rebuild and CALENDAR_FILE.exists():

        with CALENDAR_FILE.open("rb") as file:
            cal = Calendar.from_ical(file.read())

    else:
        cal = Calendar()
        cal.add("prodid", PRODID)
        cal.add("version", "2.0")
        cal.add("calscale", "GREGORIAN")

    # Ensure Dhaka timezone exists.
    has_timezone = any(
        component.name == "VTIMEZONE"
        and str(component.get("tzid")) == "Asia/Dhaka"
        for component in cal.subcomponents
    )

    if not has_timezone:
        cal.add_component(
            Timezone.from_tzinfo(DHAKA)
        )

    return cal


# --------------------------------------------------
# EVENT CREATION
# --------------------------------------------------

def create_event(issue):
    """Convert one GitHub issue into an iCalendar event."""

    issue_number = issue["number"]
    issue_body = issue.get("body") or ""

    title = extract_field(
        issue_body,
        "Event Title"
    )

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
        name for name, value in required.items()
        if not value
    ]

    if missing:
        raise ValueError(
            f"Issue #{issue_number}: Missing fields: "
            + ", ".join(missing)
        )

    # Parse dates.
    start = parse_datetime(start_raw)
    end = parse_datetime(end_raw)

    if end <= start:
        raise ValueError(
            f"Issue #{issue_number}: End date must be after start date."
        )

    # Build location without repeating identical components.
    location_parts = []

    for part in (venue_name, venue_address, location_name):
        part = clean_location(part) if part else ""

        if part and part.casefold() not in {
            item.casefold() for item in location_parts
        }:
            location_parts.append(part)

    location = ", ".join(location_parts)

    # Collect links.
    links = collect_links(issue_body)

    if registration_url:
        registration_url = registration_url.strip()

        parsed = urlparse(registration_url)

        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                f"Issue #{issue_number}: Invalid registration URL."
            )

        if registration_url not in links:
            links.insert(0, registration_url)

    # Stable UID based on GitHub issue number.
    uid = f"tpc-github-issue-{issue_number}@tpc.club"

    event = Event()

    event.add("uid", uid)
    event.add("dtstamp", datetime.now(UTC))
    event.add("dtstart", start)
    event.add("dtend", end)
    event.add("summary", title)
    event.add("location", location)

    if registration_url:
        event.add("url", registration_url)

    # Build description.
    description = short_summary.strip()

    if links:
        description += "\n\n" + "\n".join(
            f"Link^{index}: {link}"
            for index, link in enumerate(links, start=1)
        )

    event.add("description", description)

    issue_url = issue.get("html_url")

    if issue_url:
        event.add("comment", f"Source: {issue_url}")

    return event


# --------------------------------------------------
# GITHUB API
# --------------------------------------------------

def github_api_get(url):
    """Make an authenticated GitHub API GET request."""

    token = os.environ.get("GH_TOKEN")

    if not token:
        raise RuntimeError(
            "GH_TOKEN is missing. Check the workflow environment."
        )

    request = Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "TPC-Events-Calendar"
        }
    )

    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))

    except HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")

        raise RuntimeError(
            f"GitHub API error {error.code}: {details}"
        ) from error

    except URLError as error:
        raise RuntimeError(
            f"Could not connect to GitHub API: {error}"
        ) from error


def fetch_all_event_issues():
    """Fetch all issues carrying the event label, including closed issues."""

    issues = []
    page = 1

    while True:

        url = (
            f"https://api.github.com/repos/{REPOSITORY}/issues"
            f"?state=all&labels=event&per_page=100&page={page}"
        )

        results = github_api_get(url)

        if not results:
            break

        for issue in results:

            # Ignore pull requests.
            if "pull_request" in issue:
                continue

            issues.append(issue)

        if len(results) < 100:
            break

        page += 1

    return issues


# --------------------------------------------------
# CALENDAR SAVE
# --------------------------------------------------

def save_calendar(cal):
    """Write calendar safely using a temporary file."""

    temp_file = CALENDAR_FILE.with_suffix(".ics.tmp")

    with temp_file.open("wb") as file:
        file.write(cal.to_ical())

    temp_file.replace(CALENDAR_FILE)

    print(f"Calendar saved: {CALENDAR_FILE}")


# --------------------------------------------------
# AUTOMATIC MODE
# --------------------------------------------------

def process_new_issue(payload):

    issue = payload.get("issue")

    if not issue:
        raise ValueError("Issue data missing from GitHub payload.")

    labels = {
        label["name"].lower()
        for label in issue.get("labels", [])
    }

    if "event" not in labels:
        print("Issue has no event label. Skipping.")
        return

    event = create_event(issue)

    cal = create_calendar(rebuild=False)

    uid = str(event.get("uid"))

    existing_uids = {
        str(item.get("uid"))
        for item in cal.walk("VEVENT")
    }

    if uid in existing_uids:
        print(
            f"Event from issue #{issue['number']} already exists. "
            "Skipping duplicate."
        )
        return

    cal.add_component(event)

    save_calendar(cal)

    print(
        f"Successfully added event from issue #{issue['number']}."
    )


# --------------------------------------------------
# MANUAL REBUILD MODE
# --------------------------------------------------

def rebuild_calendar():

    print("Starting full calendar rebuild...")

    issues = fetch_all_event_issues()

    print(f"Found {len(issues)} event issues.")

    # Start with a completely fresh calendar.
    cal = create_calendar(rebuild=True)

    added = 0
    skipped = 0
    failed = 0

    for issue in issues:

        try:
            event = create_event(issue)

            cal.add_component(event)

            added += 1

            print(
                f"Added: {event.get('summary')} "
                f"(Issue #{issue['number']})"
            )

        except Exception as error:

            failed += 1

            print(
                f"Failed to process issue #{issue['number']}: {error}",
                file=sys.stderr
            )

    if failed:
        raise RuntimeError(
            f"Rebuild stopped: {failed} issue(s) failed validation. "
            "The existing calendar was preserved."
        )

    save_calendar(cal)

    print("--------------------------------")
    print("Calendar rebuild completed.")
    print(f"Events added: {added}")
    print(f"Events skipped: {skipped}")
    print("--------------------------------")


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():

    event_name = os.environ.get(
        "GITHUB_EVENT_NAME",
        "issues"
    )

    event_path = os.environ.get(
        "GITHUB_EVENT_PATH",
        "event.json"
    )

    if event_name == "workflow_dispatch":

        rebuild_calendar()

    elif event_name == "issues":

        if not os.path.exists(event_path):
            raise FileNotFoundError(
                f"GitHub event payload not found: {event_path}"
            )

        with open(event_path, encoding="utf-8") as file:
            payload = json.load(file)

        process_new_issue(payload)

    else:

        raise ValueError(
            f"Unsupported GitHub event: {event_name}"
        )


if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        print(
            f"ERROR: {error}",
            file=sys.stderr
        )

        sys.exit(1)

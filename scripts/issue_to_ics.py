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

import yaml
from icalendar import Calendar, Event, Timezone


ROOT = Path(__file__).resolve().parent.parent
CALENDAR_FILE = ROOT / "events_tpc.ics"

DHAKA = ZoneInfo("Asia/Dhaka")
UTC = ZoneInfo("UTC")

PRODID = "-//Penguin Meetup//"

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


def extract_section(body, heading):
    """Extract the text under a '## Heading' section (markdown template)."""

    pattern = (
        r"^##\s+" + re.escape(heading) +
        r"\s*\n(.*?)(?=^##\s+|\Z)"
    )

    match = re.search(
        pattern, body,
        flags=re.MULTILINE | re.DOTALL | re.IGNORECASE
    )

    return match.group(1).strip() if match else ""


def parse_frontmatter_issue(body):
    """
    Parse issues created from the Markdown template (event.md):
    a ```yaml block with keys such as title / startDateIso, followed by
    '## Short Summary'. Returns {} when no such block exists.
    """

    match = re.search(r"```ya?ml\s*\n(.*?)```", body, flags=re.DOTALL)

    if not match:
        return {}

    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}

    if not isinstance(data, dict):
        return {}

    def text(key):
        value = data.get(key)
        return "" if value is None else str(value).strip()

    return {
        "title": text("title"),
        "start_raw": text("startDateIso"),
        "end_raw": text("endDateIso"),
        "location_name": text("location"),
        "venue_name": text("venueName"),
        "venue_address": text("venueAddress"),
        "registration_url": text("registrationUrl"),
        "short_summary": extract_section(body, "Short Summary"),
    }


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


def event_uid(issue_number):
    return f"penguin-meetup-issue-{issue_number}@tpc.club"


def load_existing_events():
    """Return {uid: VEVENT} for the events currently in the .ics file."""

    if not CALENDAR_FILE.exists():
        return {}

    try:
        with CALENDAR_FILE.open("rb") as file:
            cal = Calendar.from_ical(file.read())
    except Exception:
        return {}

    return {
        str(component.get("uid")): component
        for component in cal.walk("VEVENT")
    }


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

    # Fall back to the Markdown (frontmatter) template when the
    # issue-form headings are not present.
    if not title:
        fm = parse_frontmatter_issue(issue_body)

        if fm:
            title = fm["title"]
            start_raw = fm["start_raw"]
            end_raw = fm["end_raw"]
            short_summary = fm["short_summary"]
            location_name = fm["location_name"]
            venue_name = fm["venue_name"]
            venue_address = fm["venue_address"]
            registration_url = fm["registration_url"]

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

    location = clean_location(location_name)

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
    uid = event_uid(issue_number)

    event = Event()

    # Use the issue's last-edit time so every edit looks like a newer
    # version of the same event (calendar apps ignore same-UID events
    # whose SEQUENCE / LAST-MODIFIED did not increase).
    updated_raw = issue.get("updated_at") or issue.get("created_at")
    if updated_raw:
        updated = datetime.fromisoformat(
            updated_raw.replace("Z", "+00:00")
        ).astimezone(UTC)
    else:
        updated = datetime.now(UTC)

    event.add("uid", uid)
    event.add("dtstamp", updated)
    event.add("last-modified", updated)
    event.add("sequence", int(updated.timestamp()))
    event.add("dtstart", start)
    event.add("dtend", end)
    event.add("summary", title)
    event.add("location", location)

    if registration_url:
        event.add("url", registration_url)

    # Build description.
    description = short_summary.strip()

    if links:
        description += "\n" + "\n".join(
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
# MANUAL REBUILD MODE
# --------------------------------------------------

def rebuild_calendar():

    print("Starting full calendar rebuild...")

    issues = fetch_all_event_issues()

    print(f"Found {len(issues)} event issues.")

    # Oldest issue first, so a new event is always added under the
    # existing ones.
    issues.sort(key=lambda item: item["number"])

    # Remember what is already in the file, so an issue that is edited
    # into an invalid state does not make its previous event vanish.
    previous = load_existing_events()

    # Start with a completely fresh calendar.
    cal = create_calendar(rebuild=True)

    added = 0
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
                f"::warning::Issue #{issue['number']} is invalid: {error}",
                file=sys.stderr
            )

            old_event = previous.get(event_uid(issue["number"]))

            if old_event is not None:
                cal.add_component(old_event)
                print(f"Kept previous version of issue #{issue['number']}.")

    save_calendar(cal)

    print("--------------------------------")
    print("Calendar rebuild completed.")
    print(f"Events added: {added}")
    print(f"Invalid issues: {failed}")
    print("--------------------------------")


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():

    event_name = os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch")

    if event_name not in ("workflow_dispatch", "issues"):
        raise ValueError(f"Unsupported GitHub event: {event_name}")

    # Always rebuild from every labelled issue. Edits, label changes,
    # closes and deletions are then all reflected automatically.
    rebuild_calendar()


if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        print(
            f"ERROR: {error}",
            file=sys.stderr
        )

        sys.exit(1)

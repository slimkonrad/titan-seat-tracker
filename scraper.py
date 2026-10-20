"""
Titan Seat Tracker - scraper v1

Searches CSUF's public class schedule for one subject, opens every section's
detail page, and saves a snapshot of its seat counts to a SQLite database.

Usage:
    python scraper.py --limit 3 --headed     # quick test: 3 sections, visible browser
    python scraper.py                        # full run for CPSC, Spring 2027
    python scraper.py --subject MATH         # a different department
"""

import argparse
import re
import sqlite3
import time
from datetime import datetime, timezone

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import expect, sync_playwright

URL = (
    "https://cmsweb.fullerton.edu/psc/CFULPRD/EMPLOYEE/SA/c/"
    "SA_LEARNER_SERVICES.CLASS_SEARCH.GBL?&public&"
)
DB_PATH = "seats.db"

# Label on the detail page -> column name in our database
FIELDS = {
    "capacity": r"Class Capacity\s+(\d+)",
    "enrolled": r"Enrollment Total\s+(\d+)",
    "available": r"Available Seats\s+(\d+)",
    "waitlist_capacity": r"Wait List Capacity\s+(\d+)",
    "waitlist_total": r"Wait List Total\s+(\d+)",
}

RESULTS_TEXT = re.compile(r"class section\(s\) found")


def init_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS snapshots (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            scraped_at        TEXT NOT NULL,   -- UTC time the run started
            term              TEXT NOT NULL,   -- e.g. 2273 = Spring 2027
            subject           TEXT NOT NULL,   -- e.g. CPSC
            class_nbr         TEXT NOT NULL,   -- e.g. 18416
            course            TEXT,            -- e.g. CPSC 120A
            section           TEXT,            -- e.g. 01
            title             TEXT,
            capacity          INTEGER,
            enrolled          INTEGER,
            available         INTEGER,
            waitlist_capacity INTEGER,
            waitlist_total    INTEGER
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_class_time ON snapshots (class_nbr, scraped_at)"
    )
    conn.commit()
    return conn


def open_search_page(page) -> None:
    """Load the class search form, getting past PeopleSoft's cookie bounce."""
    # A brand-new browser sometimes gets redirected to a "cookies required"
    # sign-in page on the first visit (and the redirect can abort the load).
    # Loading again with the cookies now in place reaches the real form.
    for attempt in range(1, 4):
        try:
            page.goto(URL)
        except PlaywrightError as e:
            print(f"  (page load interrupted: {e.message.splitlines()[0]})")
        if "cmd=login" not in page.url and "errorPg" not in page.url:
            try:
                expect(page.get_by_label("Term")).to_be_visible(timeout=15000)
                return
            except AssertionError:
                pass
        print(f"  (didn't reach the search form, retrying {attempt}/3)")
        time.sleep(2)
    raise RuntimeError(f"Couldn't reach the search form, ended on: {page.url}")


def set_select(page, label: str, value: str) -> None:
    """Pick a dropdown value and make sure it sticks.

    Each PeopleSoft dropdown sends a request to the server and redraws the
    form, which can wipe out fields set a moment earlier. So we set the value,
    give the server time to respond, and check it's still there.
    """
    field = page.get_by_label(label)
    for _ in range(5):
        if field.input_value() != value:
            field.select_option(value)
        time.sleep(1.5)  # let PeopleSoft's server round trip finish
        if field.input_value() == value:
            return
    raise RuntimeError(f"Couldn't set {label} to {value}")


def run_search(page, term: str, subject: str) -> None:
    """Fill in the search form and land on the results page."""
    open_search_page(page)

    for attempt in range(1, 3):
        set_select(page, "Term", term)
        set_select(page, "Subject", subject)
        set_select(page, "Course Career", "UGRD")
        open_only = page.get_by_role("checkbox", name="Show Open Classes Only")
        if open_only.is_checked():
            open_only.uncheck()
            time.sleep(1.5)

        # Double-check nothing got wiped by a late server response.
        if (
            page.get_by_label("Term").input_value() == term
            and page.get_by_label("Subject").input_value() == subject
            and page.get_by_label("Course Career").input_value() == "UGRD"
        ):
            break
        print(f"  (form fields got reset, refilling {attempt}/2)")

    page.locator("a").filter(has_text=re.compile(r"^Search$")).click()

    # Searches with 50+ results show an "are you sure?" pop-up first.
    try:
        page.get_by_role("button", name="OK").click(timeout=5000)
    except PWTimeout:
        pass

    expect(page.get_by_text(RESULTS_TEXT)).to_be_visible(timeout=30000)


def parse_detail(page, subject: str) -> dict:
    """Read the seat numbers off a class detail page."""
    expect(page.get_by_text("Class Availability")).to_be_visible(timeout=30000)
    text = page.locator("body").inner_text()

    row = {}
    for column, pattern in FIELDS.items():
        match = re.search(pattern, text)
        row[column] = int(match.group(1)) if match else None

    # Header looks like: "CPSC 120A - 01   Introduction to Programming Lecture"
    match = re.search(rf"({subject}\s+\w+)\s+-\s+(\w+)\s+([^\n]+)", text)
    if match:
        row["course"] = re.sub(r"\s+", " ", match.group(1))
        row["section"] = match.group(2)
        row["title"] = match.group(3).strip()
    else:
        row["course"] = row["section"] = row["title"] = None

    return row


def scrape(term: str, subject: str, limit: int | None, headed: bool, delay: float) -> None:
    conn = init_db(DB_PATH)
    scraped_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    saved = failed = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        page = browser.new_page()

        run_search(page, term, subject)

        class_nbrs = page.get_by_role("link", name=re.compile(r"^\d{5}$")).all_inner_texts()
        class_nbrs = [n.strip() for n in class_nbrs]
        if limit:
            class_nbrs = class_nbrs[:limit]
        print(f"Found {len(class_nbrs)} sections for {subject} (term {term})")

        for i, nbr in enumerate(class_nbrs, start=1):
            try:
                page.get_by_role("link", name=nbr, exact=True).click()
                row = parse_detail(page, subject)

                conn.execute(
                    """
                    INSERT INTO snapshots (scraped_at, term, subject, class_nbr, course,
                        section, title, capacity, enrolled, available,
                        waitlist_capacity, waitlist_total)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        scraped_at, term, subject, nbr, row["course"], row["section"],
                        row["title"], row["capacity"], row["enrolled"], row["available"],
                        row["waitlist_capacity"], row["waitlist_total"],
                    ),
                )
                conn.commit()
                saved += 1
                print(
                    f"[{i}/{len(class_nbrs)}] {nbr} {row['course']}-{row['section']}: "
                    f"{row['enrolled']}/{row['capacity']} enrolled, "
                    f"{row['available']} open, waitlist {row['waitlist_total']}"
                )

                page.get_by_role("button", name="View Search Results").click()
                expect(page.get_by_text(RESULTS_TEXT)).to_be_visible(timeout=30000)

            except Exception as e:  # keep going if one section misbehaves
                failed += 1
                print(f"[{i}/{len(class_nbrs)}] {nbr} FAILED: {type(e).__name__}: {e}")
                run_search(page, term, subject)  # start fresh from the results page

            time.sleep(delay)  # be polite to CSUF's servers

        browser.close()

    conn.close()
    print(f"Done. Saved {saved}, failed {failed}. Data is in {DB_PATH}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scrape CSUF class seat counts.")
    parser.add_argument("--term", default="2273", help="term code (2273 = Spring 2027)")
    parser.add_argument("--subject", default="CPSC", help="subject code, e.g. CPSC")
    parser.add_argument("--limit", type=int, help="only scrape the first N sections")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument("--delay", type=float, default=2.0, help="seconds between sections")
    args = parser.parse_args()

    scrape(args.term, args.subject.upper(), args.limit, args.headed, args.delay)
"""
Titan Seat Tracker - scraper v2

Searches CSUF's public class schedule for one subject, opens every section's
detail page, and saves a snapshot of its seat counts to a database.

Where data goes:
    - If DATABASE_URL is set (in a .env file or the environment), rows go to
      Postgres, e.g. Neon. This is what GitHub Actions uses.
    - Otherwise rows go to a local SQLite file, seats.db.

Usage:
    python scraper.py --limit 3 --headed     # quick test: 3 sections, visible browser
    python scraper.py                        # full run for CPSC, Spring 2027
    python scraper.py --subject CPSC,MATH    # several departments
"""

import argparse
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

try:  # load DATABASE_URL from a local .env file if python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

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

# Things the scraper never looks at. Blocking them means fewer requests to
# CSUF's server and faster page loads. Stylesheets are left alone on purpose:
# PeopleSoft uses CSS to hide some elements, and without it hidden buttons
# could show up and confuse the clicks.
BLOCKED_TYPES = {"image", "font", "media"}


def block_extras(route) -> None:
    if route.request.resource_type in BLOCKED_TYPES:
        route.abort()
    else:
        route.fallback()  # let it load normally


COLUMNS = (
    "scraped_at", "term", "subject", "class_nbr", "course", "section", "title",
    "capacity", "enrolled", "available", "waitlist_capacity", "waitlist_total",
)


class Storage:
    """Saves snapshot rows to Postgres (if DATABASE_URL is set) or SQLite.

    It only holds a database connection while it's saving a batch, so a
    long scrape doesn't keep Neon's compute awake (and use up free hours)
    while the browser is busy clicking through CSUF's pages.
    """

    def __init__(self) -> None:
        self.url = os.environ.get("DATABASE_URL")
        if self.url:
            self.placeholder = "%s"
            self.where = "Postgres (DATABASE_URL)"
            id_col = "id BIGSERIAL PRIMARY KEY"
            time_type = "TIMESTAMPTZ"
        else:
            self.placeholder = "?"
            self.where = DB_PATH
            id_col = "id INTEGER PRIMARY KEY AUTOINCREMENT"
            time_type = "TEXT"

        with self._connect() as conn:
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS snapshots (
                    {id_col},
                    scraped_at        {time_type} NOT NULL,  -- UTC time the run started
                    term              TEXT NOT NULL,         -- e.g. 2273 = Spring 2027
                    subject           TEXT NOT NULL,         -- e.g. CPSC
                    class_nbr         TEXT NOT NULL,         -- e.g. 18416
                    course            TEXT,                  -- e.g. CPSC 120A
                    section           TEXT,                  -- e.g. 01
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

    def _connect(self):
        if self.url:
            import psycopg  # only needed for Postgres

            return psycopg.connect(self.url)
        return closing_sqlite(DB_PATH)

    def save(self, rows: list[dict]) -> None:
        """Open a connection, insert a batch of rows, and close it again."""
        if not rows:
            return
        marks = ", ".join([self.placeholder] * len(COLUMNS))
        sql = f"INSERT INTO snapshots ({', '.join(COLUMNS)}) VALUES ({marks})"
        values = [tuple(r[c] for c in COLUMNS) for r in rows]
        with self._connect() as conn:
            conn.cursor().executemany(sql, values)
            conn.commit()

    def close(self) -> None:
        pass  # nothing stays open between saves


class closing_sqlite:
    """sqlite3's own 'with' block commits but doesn't close; this does both."""

    def __init__(self, path: str) -> None:
        self.conn = sqlite3.connect(path)

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc) -> None:
        self.conn.close()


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


TOO_MANY_TEXT = re.compile(r"exceed the maximum limit")

# CSUF refuses searches that would return more than 300 sections. When that
# happens we split the department by course number instead. PeopleSoft only
# allows one bound per search, so the split is "up to 299" and "300 and up".
SPLITS = [("less than or equal to", "299"), ("greater than or equal to", "300")]


def set_course_number(page, rule: tuple[str, str] | None) -> None:
    """Fill the Course Number filter, or clear it when rule is None."""
    op = page.get_by_label("Course Number")
    number_box = op.locator("xpath=following::input[@type='text'][1]")
    label, number = rule if rule else ("is exactly", "")
    current = op.evaluate("el => el.options[el.selectedIndex]?.text ?? ''")
    if current.strip() != label:
        op.select_option(label=label)
        time.sleep(1.5)  # PeopleSoft round trip
    number_box.fill(number)


def run_search(page, term: str, subject: str, rule: tuple[str, str] | None = None) -> bool:
    """Fill in the search form and submit it.

    Returns True on the results page, or False if CSUF says the search
    would return too many sections.
    """
    open_search_page(page)

    for attempt in range(1, 3):
        set_select(page, "Term", term)
        set_select(page, "Subject", subject)
        set_select(page, "Course Career", "UGRD")
        set_course_number(page, rule)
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

    results = page.get_by_text(RESULTS_TEXT)
    too_many = page.get_by_text(TOO_MANY_TEXT)
    expect(results.or_(too_many).first).to_be_visible(timeout=30000)
    return not too_many.is_visible()


def describe(rule: tuple[str, str] | None) -> str:
    return f"course number {rule[0]} {rule[1]}" if rule else "all courses"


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


def scrape(term: str, subject: str, limit: int | None, headed: bool, delay: float) -> int:
    storage = Storage()
    scraped_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    saved = failed = 0
    batch: list[dict] = []

    def flush() -> None:
        # Save in small batches: fewer database round trips (cheaper on Neon),
        # but a crash halfway through still keeps most of the run.
        nonlocal saved
        storage.save(batch)
        saved += len(batch)
        batch.clear()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=not headed)
            page = browser.new_page()
            page.route("**/*", block_extras)

            # Search the whole department, or in pieces if it has 300+ sections.
            rules: list = [None]
            if not run_search(page, term, subject):
                print(f"  ({subject} has over 300 sections, splitting the search by course number)")
                rules = SPLITS

            todo = limit
            for rule in rules:
                if rule is not None and not run_search(page, term, subject, rule):
                    print(f"  SKIPPED {subject} {describe(rule)}: still over 300 sections")
                    failed += 1
                    continue

                class_nbrs = page.get_by_role("link", name=re.compile(r"^\d{5}$")).all_inner_texts()
                class_nbrs = [n.strip() for n in class_nbrs]
                if todo is not None:
                    class_nbrs = class_nbrs[:todo]
                    todo -= len(class_nbrs)
                print(f"Found {len(class_nbrs)} sections for {subject} (term {term}, {describe(rule)})")

                for i, nbr in enumerate(class_nbrs, start=1):
                    try:
                        page.get_by_role("link", name=nbr, exact=True).click()
                        row = parse_detail(page, subject)
                        row.update(scraped_at=scraped_at, term=term, subject=subject, class_nbr=nbr)
                        batch.append(row)
                        print(
                            f"[{i}/{len(class_nbrs)}] {nbr} {row['course']}-{row['section']}: "
                            f"{row['enrolled']}/{row['capacity']} enrolled, "
                            f"{row['available']} open, waitlist {row['waitlist_total']}"
                        )
                        if len(batch) >= 50:
                            flush()

                        page.get_by_role("button", name="View Search Results").click()
                        expect(page.get_by_text(RESULTS_TEXT)).to_be_visible(timeout=30000)

                    except Exception as e:  # keep going if one section misbehaves
                        failed += 1
                        print(f"[{i}/{len(class_nbrs)}] {nbr} FAILED: {type(e).__name__}: {e}")
                        run_search(page, term, subject, rule)  # back to this piece's results

                    time.sleep(delay)  # be polite to CSUF's servers

                if todo is not None and todo <= 0:
                    break

            browser.close()
    finally:
        flush()
        storage.close()

    print(f"Done. Saved {saved}, failed {failed}. Data is in {storage.where}")
    return failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scrape CSUF class seat counts.")
    parser.add_argument("--term", default="2273", help="term code (2273 = Spring 2027)")
    parser.add_argument(
        "--subject", default="CPSC", help="subject code(s), comma-separated, e.g. CPSC,MATH"
    )
    parser.add_argument("--limit", type=int, help="only scrape the first N sections")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument("--delay", type=float, default=2.0, help="seconds between sections")
    args = parser.parse_args()

    problems = []
    for subject in [s.strip().upper() for s in args.subject.split(",") if s.strip()]:
        try:  # one department failing shouldn't stop the rest
            scrape(args.term, subject, args.limit, args.headed, args.delay)
        except Exception as e:
            print(f"{subject} FAILED: {type(e).__name__}: {str(e).splitlines()[0]}")
            problems.append(subject)

    if problems:
        print(f"Finished with problems in: {', '.join(problems)}")
        raise SystemExit(1)  # marks the GitHub Actions job red so you notice
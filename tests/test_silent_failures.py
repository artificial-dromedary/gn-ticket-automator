"""Things that went wrong without anyone being told, or that did more than they said.

A failed run looked like a quiet day, a ticket Airtable missed was filed again, a dry
run wrote to real teachers, and pressing "Book now" twice cancelled the first press.
"""
from datetime import timedelta

import pytest
from selenium.common.exceptions import TimeoutException

import emailer
import gn_ticket
import render_api
import run_scan
import tasks
from site_list import AVAILABLE_SITES
from ticket_submission_log import ticket_log

from test_auto_zoom_email import wired as zoom_wired  # noqa: F401
from test_on_demand_scan import client, hosted  # noqa: F401
from test_tasks import BASE_TIME, USER_EMAIL, FakeSession, registered_user, wired  # noqa: F401


@pytest.fixture
def booking(monkeypatch, wired):  # noqa: F811
    """Scans that book for real, as far as the browser. `outcome` is what it returns."""
    state = {"submitted": [], "outcome": lambda sessions: {}, "airtable": wired["airtable"],
             "mail": []}

    def handler(sessions, *args, **kwargs):
        state["submitted"].append([s.s_id for s in sessions])
        return {"successful_sessions": [], "failed_sessions": [], **state["outcome"](sessions)}

    monkeypatch.setattr(tasks.gn_ticket, "gn_ticket_handler", handler)
    monkeypatch.setattr(tasks, "dispatch_booking",
                        lambda email, ids, manual=False: tasks.book_sessions(email, ids, manual))
    monkeypatch.setattr(tasks, "BUSY_POLL_SECONDS", 0.01)
    monkeypatch.setattr(tasks, "DAILY_SUMMARY_HOUR", 0)
    monkeypatch.setattr(emailer, "_send",
                        lambda to, subject, body: state["mail"].append((subject, body)))
    state["airtable"]._candidates = lambda: [
        FakeSession("recOne", "Stars", "Nakasuk School", BASE_TIME)]
    state["airtable"]._existing = lambda: []
    return state


def _filed(session, **extra):
    return {"session_id": session.s_id, "title": session.title, "school": session.school,
            "teacher": session.teacher, "start_time": session.start_time.isoformat(),
            "length": session.length, "ticket_id": "REQ1", **extra}


# --- Failures reach a person ------------------------------------------------

def test_a_run_that_stops_fails_the_job_and_is_in_the_summary(booking):
    booking["outcome"] = lambda sessions: {"failed_sessions": [
        {"title": "The booking run stopped", "error": "Could not locate 2FA input field",
         "critical": True}]}

    assert run_scan.main(["--user", USER_EMAIL]) == 1

    subject, body = booking["mail"][-1]
    assert "could not be booked" in subject
    assert "Could not locate 2FA input field" in body
    assert "Everything upcoming is either booked" not in body


def test_a_broken_login_page_is_marked_as_stopping_the_run(monkeypatch):
    class Driver:
        def get(self, url):
            raise RuntimeError("login page is gone")

        def quit(self):
            pass

    monkeypatch.setattr(gn_ticket.webdriver, "Chrome", lambda **kwargs: Driver())
    result = gn_ticket.gn_ticket_handler([object()], USER_EMAIL, "pw", "zoom", airtable_api_key="pat")

    assert result["successful_sessions"] == []
    assert [(f["error"], f["critical"]) for f in result["failed_sessions"]] == [
        ("login page is gone", True)]


def test_one_failed_session_is_reported_without_failing_the_job(booking):
    booking["outcome"] = lambda sessions: {"failed_sessions": [
        {"session_id": "recOne", "title": "Stars", "school": "Nakasuk School",
         "start_time": BASE_TIME.isoformat(), "error": "No Zoom link found"}]}

    assert run_scan.main(["--user", USER_EMAIL]) == 0

    body = booking["mail"][-1][1]
    assert "COULD NOT BE BOOKED (1)" in body
    assert "- Stars | Nakasuk School | " in body


def test_a_later_success_clears_the_failure(booking):
    booking["outcome"] = lambda sessions: {"failed_sessions": [{"title": "Stars", "error": "x"}]}
    tasks.scan_user(USER_EMAIL)
    assert len(tasks.outstanding_failures(USER_EMAIL)) == 1

    booking["outcome"] = lambda sessions: {"successful_sessions": [_filed(s) for s in sessions]}
    tasks.scan_user(USER_EMAIL)
    assert tasks.outstanding_failures(USER_EMAIL) == []


def test_a_failure_is_dropped_once_the_session_has_started(booking):
    booking["outcome"] = lambda sessions: {"failed_sessions": [
        {"title": "Stars", "start_time": BASE_TIME.isoformat(), "error": "x"}]}
    tasks.scan_user(USER_EMAIL)

    assert len(tasks.outstanding_failures(USER_EMAIL, now=BASE_TIME - timedelta(hours=1))) == 1
    assert tasks.outstanding_failures(USER_EMAIL, now=BASE_TIME + timedelta(hours=1)) == []


def test_a_selenium_error_is_one_readable_line():
    assert gn_ticket.describe_error(TimeoutException("", stacktrace=["#0 0x55", "#1 0x56"])) == "TimeoutException"
    assert gn_ticket.describe_error(TimeoutException("no such element")) == "no such element"
    assert gn_ticket.describe_error(ValueError("bad\nworse")) == "bad"


# --- The site ---------------------------------------------------------------

@pytest.mark.parametrize("community, school, expected", [
    ("Iqaluit", "École des Trois-Soleils", "Iqaluit Ecole Trois Soleil"),
    ("Iqaluit", "Aqsarniit Ilinniarvik School", "Iqaluit Aqsarniit Middle School, 1st Floor"),
    ("Igloolik", "Ataguttaaluk Elementary School", "Igloolik Elementary School"),
    ("Kugluktuk", "Kugluktuk High School", "Kugluktuk High School"),
    ("Kugluktuk", "Jimmy Hikok Ilihakvik", "Kugluktuk Jimmy Hikok School"),
    ("Arviat", "John Arnalukjuak High School", "Arviat John Arnalujuak High School"),
    ("Cape Dorset", "Peter Pitseolak High School", "Kinngait Peter Pitseolak School"),
    # Not in the list. Each used to get another school's site.
    ("Taloyoak", "Pangniq High School", None),
    ("Sanikiluaq", "Nunavut Arctic College CLC Sanikiluaq", None),
    ("Iqaluit", "Nunavut Arctic College", None),
])
def test_a_school_gets_its_own_site_or_none(community, school, expected):
    assert gn_ticket.basic_site_match(community, school, school, AVAILABLE_SITES) == expected


# --- One ticket per session -------------------------------------------------

def test_a_ticket_airtable_missed_is_not_filed_again(booking):
    updates = []
    booking["airtable"].update_session_fields = lambda sid, fields: updates.append((sid, fields))
    booking["outcome"] = lambda sessions: {"successful_sessions": [
        _filed(s, warning="Airtable could not be updated", airtable_pending=True) for s in sessions]}

    tasks.scan_user(USER_EMAIL)
    tasks.scan_user(USER_EMAIL)

    assert booking["submitted"] == [["recOne"]]
    assert updates == [("recOne", {"GN Ticket Requested": True, "GN Ticket ID": "#gn-submitted REQ1"})]
    assert ticket_log.awaiting_airtable(USER_EMAIL) == {}


def test_it_is_still_not_filed_again_while_airtable_keeps_refusing(booking):
    def refuse(session_id, fields):
        raise RuntimeError("422")
    booking["airtable"].update_session_fields = refuse
    booking["outcome"] = lambda sessions: {"successful_sessions": [
        _filed(s, airtable_pending=True) for s in sessions]}

    for _ in range(3):
        tasks.scan_user(USER_EMAIL)

    assert booking["submitted"] == [["recOne"]]
    assert "recOne" in ticket_log.awaiting_airtable(USER_EMAIL)


def test_a_session_that_has_moved_gets_a_new_ticket(booking):
    booking["outcome"] = lambda sessions: {"successful_sessions": [
        _filed(s, airtable_pending=True) for s in sessions]}
    tasks.scan_user(USER_EMAIL)

    booking["airtable"]._candidates = lambda: [
        FakeSession("recOne", "Stars", "Nakasuk School", BASE_TIME + timedelta(days=1))]
    tasks.scan_user(USER_EMAIL)

    assert booking["submitted"] == [["recOne"], ["recOne"]]


# --- Dry run ----------------------------------------------------------------

def test_a_dry_run_leaves_teachers_and_airtable_alone(zoom_wired, monkeypatch):  # noqa: F811
    monkeypatch.setattr(tasks, "DRY_RUN", True)

    tasks._scan_user(USER_EMAIL)

    assert zoom_wired["teacher"] == []
    assert zoom_wired["airtable"].notes == []
    assert tasks.resolved_conflict_pairs(USER_EMAIL) == {}
    assert zoom_wired["conflicts"] == []


# --- Pressing "Book now" twice ----------------------------------------------

def test_a_scan_in_progress_is_not_cancelled(client, hosted, monkeypatch):  # noqa: F811
    """Before Chrome opens there is no booking slot to see, only the scan's own lock."""
    monkeypatch.setattr(render_api, "trigger_scan_job",
                        lambda: pytest.fail("must not cancel a scan already running"))

    with tasks._user_lock(f"scan:{USER_EMAIL}", 60):
        client.post("/auto/run")

    assert tasks.has_pending_request(USER_EMAIL) is True


def test_a_request_made_during_the_run_is_served_by_it(monkeypatch, registered_user):  # noqa: F811
    scanned = []

    def scan(email):
        tasks.clear_scan_request(email)
        if not scanned:
            tasks.request_scan(email)  # pressed while the first pass was going
        scanned.append(email)

    monkeypatch.setattr(tasks, "dispatch_scan", scan)
    monkeypatch.setattr(tasks, "send_daily_summaries", lambda: 0)

    assert run_scan.main(["--force"]) == 0
    assert scanned == [USER_EMAIL, USER_EMAIL]
    assert tasks.has_pending_request(USER_EMAIL) is False


def test_a_run_outwaits_the_locks_of_one_that_was_killed(booking, monkeypatch):
    monkeypatch.setattr(tasks, "STALE_LOCK_WAIT_SECONDS", 5)
    for name in (f"gn:lock:scan:{USER_EMAIL}", f"gn:lock:{tasks.BOOKING_SLOT}"):
        assert tasks._try_acquire_lock(name, "killed-run", 0.2)

    tasks.dispatch_scan(USER_EMAIL)

    assert booking["submitted"] == [["recOne"]]


def test_the_default_wait_is_longer_than_a_lock_can_outlive_its_holder():
    assert tasks.STALE_LOCK_WAIT_SECONDS > tasks.LOCK_TTL

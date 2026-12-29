"""The scan-and-book pipeline, and everything the scheduled run does.

Runs in whichever process calls it: the hourly cron job (run_scan.py) or, where
the web service has the memory for a browser, a thread inside the web app. There
is no queue and no broker; the database lock table is what keeps two runs apart.
"""
import json
import logging
import os
import threading
import time
import uuid
from zoneinfo import ZoneInfo
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError

from airtable_integration import create_airtable_client
from conflict import check_for_time_conflicts, conflict_payload, reset_conflict
from db import SessionLocal
from emailer import (send_booking_summary_email, send_conflict_email, send_daily_summary_email,
                     send_zoom_notice, send_zoom_notices_sent_email, teacher_conflict_recipients,
                     zoom_notice)
from models import (ConflictEmailLog, ConflictResolution, DailySummaryLog, ScanRequest,
                    ScanResult, SessionExclusion, TaskLock, TicketSubmission, User, utcnow)
from ticket_submission_log import AIRTABLE_PENDING, ticket_log
from user_profiles import DEFAULT_SCAN_FREQUENCY_HOURS, user_manager
import gn_ticket


# The Zoom account whose meetings the Cisco bridge dials into.
ZOOM_ACCOUNT = os.getenv("GN_ZOOM_ACCOUNT", "connectednorth@takingitglobal.org")

# A dry run does everything except submit to ServiceNow: it reads Airtable, detects
# conflicts, records the scan, and reports what it *would* have booked.
DRY_RUN = os.getenv("GN_DRY_RUN", "").strip().lower() in ("1", "true", "yes")

# Ceiling on bookings per run, as a blast-radius guard. 0 means no limit.
try:
    MAX_BOOKINGS_PER_RUN = int(os.getenv("GN_MAX_BOOKINGS_PER_RUN", "0"))
except ValueError:
    MAX_BOOKINGS_PER_RUN = 0

# Lock lifetimes are short because a holder refreshes its own claim while it works
# (see _Heartbeat). Short TTL + refresh means a process that dies mid-run frees its
# lock within minutes instead of wedging the next run for hours.
LOCK_TTL = 5 * 60
LOCK_HEARTBEAT_SECONDS = 60

SCAN_LOCK_TTL = LOCK_TTL
BOOK_LOCK_TTL = LOCK_TTL

# Render cancels a running scan when another is started, and the killed run cannot
# release its locks. Waiting this long is enough for them to expire, so the run that
# replaced it does the work instead of finding the locks taken and giving up.
STALE_LOCK_WAIT_SECONDS = LOCK_TTL + 30

# Only one browser-driving booking run at a time, across every user and every
# service. Chrome is the memory ceiling on a small instance, so two at once is how
# a run gets killed rather than how two runs finish faster.
BOOKING_SLOT = "booking-slot"

# The end-of-day summary. The scheduled job sends it on the first run at or after
# this local hour, once per day.
DAILY_SUMMARY_HOUR = int(os.getenv("DAILY_SUMMARY_HOUR", "17"))
DAILY_SUMMARY_TZ = os.getenv("DAILY_SUMMARY_TZ", "America/New_York")

# Waiting beats failing: these runs are never urgent, so a busy service queues.
BUSY_POLL_SECONDS = int(os.getenv("GN_BUSY_POLL_SECONDS", "30"))
BUSY_MAX_WAIT_SECONDS = int(os.getenv("GN_BUSY_MAX_WAIT_SECONDS", str(60 * 60)))
# How often to announce that we are still waiting, so logs don't fill with notices.
BUSY_NOTICE_SECONDS = int(os.getenv("GN_BUSY_NOTICE_SECONDS", "300"))

# The zone the schedule is read in. Separate from DISPLAY_TZ, which is the zone
# times are shown in: this one says when things fire.
SCAN_TZ = os.getenv("AUTO_SCAN_TZ", "America/New_York")

# Every interval is measured out from this hour, in SCAN_TZ. Left to elapsed time
# alone the hour would be whenever the user's first scan happened to land — 3am
# for anyone unlucky — and an on-demand scan would move it again. Anchoring means
# a daily user is scanned at 9am, a twice-daily one at 9am and 9pm, and so on.
SCAN_ANCHOR_HOUR = int(os.getenv("SCAN_ANCHOR_HOUR", "9"))

logger = logging.getLogger(__name__)


def _parse_scan_hours(raw):
    hours = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            hour = int(part)
        except ValueError:
            hour = -1
        if 0 <= hour <= 23:
            hours.add(hour)
        else:
            logger.warning("Ignoring SCAN_HOURS entry %r: not an hour from 0 to 23.", part)
    return tuple(sorted(hours))


# Fixed scan times, as local hours in SCAN_TZ: "7,17" scans everyone opted in at
# 7am and 5pm. When set, the per-user interval is ignored and the dashboard stops
# offering it; when empty, each user's interval applies as before. Render's cron
# schedule is in UTC, so the job fires at both UTC hours an Eastern hour can fall
# on and only the tick that lands on the local hour scans — which is what carries
# the times through a daylight saving change.
FIXED_SCAN_HOURS = _parse_scan_hours(os.getenv("SCAN_HOURS", ""))

# With fixed hours, skip Saturday and Sunday (local to SCAN_TZ).
SCAN_WEEKDAYS_ONLY = os.getenv("SCAN_WEEKDAYS_ONLY", "").strip().lower() in ("1", "true", "yes")


def scan_hours(frequency_hours):
    """The local hours a user on this interval is scanned at.

    Counted out from SCAN_ANCHOR_HOUR, which is why every offered interval divides
    24: 4 hours gives six evenly spaced slots a day, 5 would give five and a gap.
    """
    step = max(1, frequency_hours)
    return tuple(sorted((SCAN_ANCHOR_HOUR + n * step) % 24
                        for n in range(max(1, 24 // step))))


def _clock(hour):
    """An hour as a person writes it: 9 -> '9am', 21 -> '9pm'."""
    return f"{hour % 12 or 12}{'am' if hour < 12 else 'pm'}"


def auto_scan_time_label(frequency_hours=None):
    """Human-readable description of when the scheduled scan runs."""
    if FIXED_SCAN_HOURS:
        zone = datetime.now(_scan_zone()).strftime("%Z")
        clocks = [_clock(hour) for hour in FIXED_SCAN_HOURS]
        times = clocks[0] if len(clocks) == 1 else f"{', '.join(clocks[:-1])} and {clocks[-1]}"
        days = "weekdays" if SCAN_WEEKDAYS_ONLY else "every day"
        return f"{days} at {times} {zone}".strip()

    hours = frequency_hours or DEFAULT_SCAN_FREQUENCY_HOURS
    if hours == 1:
        return "every hour"

    zone = datetime.now(_scan_zone()).strftime("%Z")
    slots = scan_hours(hours)
    if len(slots) == 1:
        return f"once a day, at {_clock(slots[0])} {zone}".strip()
    if len(slots) == 2:
        return f"at {_clock(slots[0])} and {_clock(slots[1])} {zone}".strip()
    return f"every {hours} hours, from {_clock(SCAN_ANCHOR_HOUR)} {zone}".strip()


def _try_acquire_lock(name, token, ttl):
    """Claim `name` for `token`, or return False if someone else holds it.

    The unique constraint on TaskLock.name is what makes this atomic: two racing
    callers both attempt the insert and the database rejects one of them.
    """
    now = utcnow()
    with SessionLocal() as db:
        # Reclaim a lock whose holder died before releasing it.
        db.execute(sa_delete(TaskLock).where(TaskLock.name == name, TaskLock.expires_at <= now))
        db.commit()

        db.add(TaskLock(
            name=name,
            token=token,
            acquired_at=now,
            expires_at=now + timedelta(seconds=ttl),
        ))
        try:
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False


def _release_lock(name, token):
    """Release only our own claim, never one a later run took over."""
    with SessionLocal() as db:
        db.execute(sa_delete(TaskLock).where(TaskLock.name == name, TaskLock.token == token))
        db.commit()


def _renew_lock(name, token, ttl):
    """Push our claim's expiry back. Returns False if we no longer hold it."""
    with SessionLocal() as db:
        result = db.execute(
            sa_update(TaskLock)
            .where(TaskLock.name == name, TaskLock.token == token)
            .values(expires_at=utcnow() + timedelta(seconds=ttl))
        )
        db.commit()
        return result.rowcount > 0


class _Heartbeat(threading.Thread):
    """Keeps a held lock alive for as long as its holder is actually alive.

    Without this, a lock's TTL has to cover the longest run we can imagine, and a
    crashed holder blocks everyone for that whole window. With it, the TTL only has
    to outlive one heartbeat interval.
    """

    def __init__(self, name, token, ttl):
        super().__init__(daemon=True)
        self.name_ = name
        self.token = token
        self.ttl = ttl
        self._stop = threading.Event()

    def run(self):
        while not self._stop.wait(LOCK_HEARTBEAT_SECONDS):
            try:
                if not _renew_lock(self.name_, self.token, self.ttl):
                    logger.warning("Lock %s is no longer ours; stopping its heartbeat.", self.name_)
                    return
            except Exception as exc:
                logger.warning("Could not refresh lock %s: %s", self.name_, exc)

    def stop(self):
        self._stop.set()


def _acquire(key, token, ttl, wait_seconds, on_wait):
    """Take `key`, waiting up to `wait_seconds` for whoever holds it to finish."""
    deadline = time.monotonic() + max(wait_seconds, 0)
    next_notice = time.monotonic()

    while True:
        try:
            if _try_acquire_lock(key, token, ttl):
                return True
        except Exception as exc:
            logger.error("Could not reach the lock table for %s (%s); skipping to stay safe.", key, exc)
            return False

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False

        if on_wait and time.monotonic() >= next_notice:
            on_wait(int(remaining))
            next_notice = time.monotonic() + BUSY_NOTICE_SECONDS

        time.sleep(min(BUSY_POLL_SECONDS, remaining))


@contextmanager
def _user_lock(name, ttl, wait_seconds=0, on_wait=None):
    """Cross-process lock so one user never gets two concurrent runs.

    Backed by the database, which every deployment has — the cron-job architecture
    runs without a broker, so a Redis-backed lock there would grant unconditionally
    and quietly stop being a lock at all. Two overlapping booking runs would each
    read the same Airtable candidates and file duplicate tickets, because a session
    is only marked "GN Ticket Requested" after its ticket is submitted.

    With wait_seconds > 0 a busy lock is waited on rather than skipped, calling
    on_wait(seconds_left) occasionally so the caller can say so. Fails closed: a
    lock that cannot be taken means the work is skipped, never run unprotected.
    """
    key = f"gn:lock:{name}"
    token = uuid.uuid4().hex

    acquired = _acquire(key, token, ttl, wait_seconds, on_wait)
    heartbeat = None
    if acquired:
        heartbeat = _Heartbeat(key, token, ttl)
        heartbeat.start()

    try:
        yield acquired
    finally:
        if heartbeat:
            heartbeat.stop()
        if acquired:
            try:
                _release_lock(key, token)
            except Exception as exc:
                logger.warning("Could not release lock %s: %s; it expires on its own.", key, exc)


@contextmanager
def booking_slot(wait_seconds=None, on_wait=None):
    """The single browser slot. Held only while Chrome is actually running."""
    if wait_seconds is None:
        wait_seconds = BUSY_MAX_WAIT_SECONDS
    with _user_lock(BOOKING_SLOT, LOCK_TTL, wait_seconds=wait_seconds, on_wait=on_wait) as acquired:
        yield acquired


def booking_in_progress():
    """When a booking run is under way, since when. None when the slot is free."""
    with SessionLocal() as db:
        row = db.execute(
            select(TaskLock).where(
                TaskLock.name == f"gn:lock:{BOOKING_SLOT}",
                TaskLock.expires_at > utcnow(),
            )
        ).scalars().first()
        return row.acquired_at if row else None


def run_in_progress():
    """Whether any scan or booking is under way, for anyone.

    Wider than booking_in_progress, which only covers the minutes Chrome is open: a
    scan emails teachers and writes to Airtable before that, and interrupting it
    there is no better.
    """
    with SessionLocal() as db:
        return db.execute(
            select(TaskLock.id).where(
                TaskLock.name.like("gn:lock:%"),
                TaskLock.expires_at > utcnow(),
            )
        ).first() is not None


def busy_notice(seconds_left):
    """The message a waiting run reports while the slot is taken."""
    minutes = max(int(seconds_left), 0) // 60
    left = f"{minutes} more min" if minutes else "under a minute"
    return ("Another booking run is in progress. Waiting for it to finish, then this one "
            f"starts automatically — giving up after {left}.")


ZOOM_RESOLUTION_NOTE = ("Class is connecting via Zoom due to another session using the "
                        "Cisco machine at the same time.")

# The Airtable field a host reads before a session. Free text, written by people,
# so the note is appended to whatever is already in it.
HOST_NOTES_FIELD = "Session Host Notes"


def resolved_conflict_pairs(user_email):
    """Clashes this person has already settled, as {session_id: other_session_id}."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return {}
        return {
            session_id: conflict_session_id or ""
            for session_id, conflict_session_id in db.execute(
                select(ConflictResolution.session_id, ConflictResolution.conflict_session_id)
                .where(ConflictResolution.user_id == user.id)
            ).all()
        }


def record_conflict_resolution(user_email, session_id, conflict_session_id):
    """Remember that this clash was settled. Idempotent: clicking twice is harmless."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return False
        db.execute(sa_delete(ConflictResolution).where(
            ConflictResolution.user_id == user.id,
            ConflictResolution.session_id == session_id,
        ))
        db.add(ConflictResolution(
            user_id=user.id,
            session_id=session_id,
            conflict_session_id=conflict_session_id or "",
        ))
        db.commit()
        return True


def clear_resolved_conflicts(sessions, resolved_pairs):
    """Drop the conflict flag from sessions whose clash the person already settled.

    Only a time clash can be settled this way — a last-minute hold or a ghost ticket
    is a different problem and stays. A resolution is tied to the pair it was made
    for, so if the session now clashes with a different one it is held back again.
    """
    if not resolved_pairs:
        return sessions

    for session in sessions:
        if getattr(session, "conflict_type", None) != "time":
            continue
        resolved_against = resolved_pairs.get(session.s_id)
        if resolved_against is None:
            continue
        other_id = getattr(session, "conflict_other_id", None) or ""
        if resolved_against and other_id and resolved_against != other_id:
            continue
        session.is_conflict = False
        session.conflict_type = None
        session.conflict_details = ""
        # Kept so the card can say why it looks clean, rather than the clash simply
        # vanishing and leaving the person wondering whether it was ever there.
        session.conflict_resolved = True
    return sessions


def annotate_conflicts(airtable_client, candidate_sessions, user_email,
                       window_past_days, window_future_days):
    """Flag each candidate that collides with an existing booking or a submitted ticket.

    The one implementation: the dashboard and the scheduled run both call this, so
    what a person sees held back is what the run would hold back.
    """
    if not candidate_sessions:
        return []

    school_names = list({s.school for s in candidate_sessions if s.school != "Unknown School"})
    existing_sessions = airtable_client.get_all_sessions_for_schools(
        school_names,
        status_filters=["Booked"],
        window_past_days=window_past_days,
        window_future_days=window_future_days,
    ) if school_names else []

    historical_entries = ticket_log.get_entries(user_email)
    annotated = check_for_time_conflicts(candidate_sessions, existing_sessions, historical_entries)
    # A clash the person settled on the dashboard must not come back every scan.
    annotated = clear_resolved_conflicts(annotated, resolved_conflict_pairs(user_email))
    return waive_experienced_teacher_conflicts(airtable_client, annotated)


# A teacher who has already run this many sessions this school year knows how to
# join from the classroom by Zoom, so an overlap that would move their class is not
# a conflict at all: no email, no host note, no hold, nothing on the dashboard. The
# session is booked as if the clash were not there. 0 turns this off.
EXPERIENCED_TEACHER_SESSIONS = int(os.getenv("GN_EXPERIENCED_TEACHER_SESSIONS", "5"))


def school_year_start(today=None):
    """August 1 of the current school year, read in SCAN_TZ."""
    today = today or datetime.now(ZoneInfo(SCAN_TZ)).date()
    return date(today.year if today.month >= 8 else today.year - 1, 8, 1)


def waive_experienced_teacher_conflicts(airtable_client, sessions, today=None):
    """Clear every time clash whose moving teacher has enough sessions behind them.

    The moving teacher is the one the Zoom email would go to. A session with more
    than one teacher is cleared only when every one of them qualifies, since the
    email would otherwise reach someone who may need it. A teacher with no email
    cannot be looked up and stays flagged, as before. If Airtable cannot answer,
    the clash stays too, so the email still goes out: an extra FYI is cheaper than
    a class that cannot connect.
    """
    if EXPERIENCED_TEACHER_SESSIONS <= 0:
        return sessions
    since = school_year_start(today)
    verdicts = {}

    def experienced(email):
        if email not in verdicts:
            try:
                count = airtable_client.count_completed_sessions(
                    email, since, limit=EXPERIENCED_TEACHER_SESSIONS)
                verdicts[email] = count >= EXPERIENCED_TEACHER_SESSIONS
            except Exception as exc:
                logger.warning("Could not count completed sessions for %s: %s", email, exc)
                verdicts[email] = False
        return verdicts[email]

    for session in sessions:
        if getattr(session, "conflict_type", None) != "time":
            continue
        recipients = [e.strip().lower() for e in teacher_conflict_recipients(session).split(",")
                      if e.strip()]
        if recipients and all(experienced(e) for e in recipients):
            logger.info("Clash on %s not flagged: %s has %d+ completed sessions since %s.",
                        session.s_id, ", ".join(recipients), EXPERIENCED_TEACHER_SESSIONS, since)
            reset_conflict(session)
    return sessions


def _conflict_key(entry):
    return (entry.get("session_id"), entry.get("conflict_session_id") or "")


def _email_new_conflicts(user_email, conflict_payload):
    """Email only conflicts we haven't already reported, then record what we sent."""
    if not conflict_payload:
        return []

    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return []
        already_emailed = {
            (row.session_id, row.conflict_session_id or "")
            for row in db.execute(
                select(ConflictEmailLog).where(ConflictEmailLog.user_id == user.id)
            ).scalars().all()
        }

    unreported = [c for c in conflict_payload if _conflict_key(c) not in already_emailed]
    if not unreported:
        logger.info("All %d conflict(s) for %s already reported; skipping email.",
                    len(conflict_payload), user_email)
        return []

    send_conflict_email(user_manager.notification_email(user_email), unreported)

    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if user:
            for entry in unreported:
                session_id = entry.get("session_id")
                if not session_id:
                    continue
                db.execute(sa_delete(ConflictEmailLog).where(
                    ConflictEmailLog.user_id == user.id,
                    ConflictEmailLog.session_id == session_id,
                ))
                db.add(ConflictEmailLog(
                    user_id=user.id,
                    session_id=session_id,
                    conflict_session_id=entry.get("conflict_session_id"),
                ))
            db.commit()

    return unreported


# A clash between two booked sessions at one school is settled the same way almost
# every time: one class joins by Zoom and the other keeps the Cisco machine. So
# rather than hold the session back and ask the person to write to the teacher, the
# scan writes to the teacher itself, notes it for the host, and books as usual.
# Set AUTO_SEND_CONFLICT_EMAILS=0 to go back to flagging them.
def auto_send_conflict_emails_enabled():
    return os.getenv("AUTO_SEND_CONFLICT_EMAILS", "1").strip().lower() not in ("0", "false", "no", "off")


def _resolve_by_zoom(user_email, conflicts, airtable_client):
    """Email the teachers of the time clashes in `conflicts` and mark them settled.

    Returns (resolved_sessions, notices_sent). A session that cannot be put to a
    teacher (no email, not a time clash) is left as a conflict. One teacher with
    several clashes gets one email. The email goes first: if it fails nothing else
    happens and the session stays flagged, so it is retried next scan. Once it is
    sent, the clash is recorded as resolved even if the host note fails, because a
    second copy of the email is worse than a missing note.
    """
    by_recipient = {}
    for session in conflicts:
        notice = zoom_notice([session])
        if not notice:
            continue
        by_recipient.setdefault(notice["to"].strip().lower(), []).append(session)

    resolved, sent = [], []
    noted = set()
    for sessions in by_recipient.values():
        notice = zoom_notice(sessions)
        if not notice:
            continue
        try:
            send_zoom_notice(notice)
        except Exception as exc:
            logger.error("Could not send Zoom email to %s: %s", notice["to"], exc)
            continue
        sent.append(notice)

        for moving_id in notice["session_ids"]:
            if moving_id in noted:
                continue
            noted.add(moving_id)
            try:
                airtable_client.append_session_note(moving_id, HOST_NOTES_FIELD,
                                                    ZOOM_RESOLUTION_NOTE)
            except Exception as exc:
                logger.error("Zoom email sent but host note failed for %s: %s", moving_id, exc)

        for session in sessions:
            other_id = getattr(session, "conflict_other_id", None) or ""
            try:
                record_conflict_resolution(user_email, session.s_id, other_id)
            except Exception as exc:
                logger.error("Could not record resolution for %s: %s", session.s_id, exc)
            session.is_conflict = False
            session.conflict_type = None
            session.conflict_details = ""
            session.conflict_resolved = True
            resolved.append(session)

    return resolved, sent


def _preview_zoom_notices(user_email, conflicts):
    """The dry-run side of _resolve_by_zoom: say who would be emailed, touch nothing.

    Returns the clashes that would still be left for a person.
    """
    remaining = []
    for session in conflicts:
        notice = zoom_notice([session])
        if not notice:
            remaining.append(session)
            continue
        logger.warning("DRY RUN for %s: would email %s about Zoom, then book %s (%s @ %s).",
                       user_email, notice["to"], session.s_id, session.title, session.school)
    return remaining


def _record_scan(user_email, candidate_sessions, conflict_payload, clean_sessions):
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return
        db.add(ScanResult(
            user_id=user.id,
            scanned_at=utcnow(),
            conflicts_json=json.dumps(conflict_payload),
            candidate_ids=json.dumps([s.s_id for s in candidate_sessions]),
            summary=json.dumps({
                "candidates": len(candidate_sessions),
                "conflicts": len(conflict_payload),
                "clean": len(clean_sessions),
            }),
        ))
        db.commit()


def _record_booking_outcome(user_email, successful, failed):
    """Fold the booking result into the most recent scan so the dashboard can show it."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return
        scan = db.execute(
            select(ScanResult)
            .where(ScanResult.user_id == user.id)
            .order_by(ScanResult.scanned_at.desc())
        ).scalars().first()
        if not scan:
            return

        try:
            summary = json.loads(scan.summary) if scan.summary else {}
        except (TypeError, json.JSONDecodeError):
            summary = {}

        summary["booked"] = len(successful)
        summary["failed"] = len(failed)
        # What the daily summary reports: nobody is watching a scheduled run.
        summary["failures"] = [
            {key: entry.get(key) for key in ("session_id", "title", "school", "start_time", "error")}
            for entry in failed
        ]
        summary["booked_at"] = datetime.now(timezone.utc).isoformat()
        scan.summary = json.dumps(summary)
        db.commit()


def settle_filed_tickets(airtable_client, user_email, sessions):
    """Drop sessions whose ticket is already in ServiceNow, and tell Airtable again.

    A ticket can be filed and the Airtable update after it fail, which leaves the
    session looking unticketed. Only a session still at the time it was filed for
    counts: one that has moved since needs a new ticket.
    """
    filed = ticket_log.awaiting_airtable(user_email)
    if not filed:
        return sessions

    remaining = []
    for session in sessions:
        filed_start, ticket_id = filed.get(session.s_id, (None, None))
        start = session.start_time
        if start is not None and start.tzinfo is not None:
            start = start.astimezone(timezone.utc).replace(tzinfo=None)
        if filed_start is None or start != filed_start.replace(tzinfo=None):
            remaining.append(session)
            continue

        logger.info("Session %s already has ticket %s; not filing it again.", session.s_id, ticket_id)
        if DRY_RUN:
            continue
        try:
            airtable_client.update_session_fields(
                session.s_id,
                gn_ticket.submitted_fields(getattr(session, "gn_ticket_id", ""), ticket_id))
            ticket_log.mark_airtable_updated(user_email, session.s_id)
        except Exception as exc:
            logger.error("Airtable still not updated for %s (ticket %s): %s",
                         session.s_id, ticket_id, exc)
    return remaining


def dispatch_scan(user_email):
    """Run a scan for this user, here, now."""
    return scan_user(user_email, wait_seconds=STALE_LOCK_WAIT_SECONDS)


def dispatch_booking(user_email, session_ids, manual=False):
    """Run a booking for this user, here, now."""
    return book_sessions(user_email, session_ids, manual, wait_seconds=STALE_LOCK_WAIT_SECONDS)


def last_scan_at(user_email):
    """When this user was last scanned, or None if never."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return None
        return db.execute(
            select(ScanResult.scanned_at)
            .where(ScanResult.user_id == user.id)
            .order_by(ScanResult.scanned_at.desc())
        ).scalars().first()


def request_scan(user_email):
    """Record that this user wants a scan before their interval is up."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return False
        pending = db.execute(
            select(ScanRequest).where(ScanRequest.user_id == user.id)
        ).scalars().first()
        if not pending:
            db.add(ScanRequest(user_id=user.id))
            db.commit()
        return True


def has_pending_request(user_email):
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return False
        return db.execute(
            select(ScanRequest).where(ScanRequest.user_id == user.id)
        ).scalars().first() is not None


def clear_scan_request(user_email):
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return
        db.execute(sa_delete(ScanRequest).where(ScanRequest.user_id == user.id))
        db.commit()


def excluded_session_ids(user_email):
    """Sessions this person removed on the dashboard. Never booked automatically."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return set()
        return {
            session_id for (session_id,) in db.execute(
                select(SessionExclusion.session_id).where(SessionExclusion.user_id == user.id)
            ).all()
        }


def set_session_excluded(user_email, session_id, excluded, title=None, school=None,
                         start_time=None):
    """Record, or undo, a decision not to book a session. Idempotent either way."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return False

        if not excluded:
            db.execute(sa_delete(SessionExclusion).where(
                SessionExclusion.user_id == user.id,
                SessionExclusion.session_id == session_id,
            ))
            db.commit()
            return True

        existing = db.execute(select(SessionExclusion).where(
            SessionExclusion.user_id == user.id,
            SessionExclusion.session_id == session_id,
        )).scalars().first()
        if existing:
            # Already removed; refresh the snapshot in case the session moved.
            existing.title = title or existing.title
            existing.school = school or existing.school
            existing.start_time = start_time or existing.start_time
        else:
            db.add(SessionExclusion(user_id=user.id, session_id=session_id, title=title,
                                    school=school, start_time=start_time))
        db.commit()
        return True


def outstanding_exclusions(user_email, now=None):
    """Removed sessions that have not happened yet — the ones still being held back.

    A session in the past can never be booked again, so listing it would just grow
    the daily email forever.
    """
    now = now or utcnow()
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return []
        rows = db.execute(
            select(SessionExclusion)
            .where(SessionExclusion.user_id == user.id)
            .order_by(SessionExclusion.start_time.asc())
        ).scalars().all()

    upcoming = []
    for row in rows:
        if row.start_time and row.start_time.replace(tzinfo=None) < now:
            continue
        upcoming.append({
            "session_id": row.session_id,
            "title": row.title,
            "school": row.school,
            "start_time": row.start_time.replace(tzinfo=timezone.utc).isoformat()
            if row.start_time else None,
        })
    return upcoming


def user_is_due(user_email, now=None):
    """Whether this user's chosen interval has elapsed since their last scan.

    The cron job fires hourly and asks this of everyone, so a user on a 24 hour
    interval is simply skipped 23 times out of 24 — unless they have asked for a
    scan explicitly, which overrides the interval.

    Which 23 it skips matters, though, and elapsed time alone would hand that
    choice to whenever the user last happened to be scanned. The interval is
    measured out from SCAN_ANCHOR_HOUR instead; see _scheduled_scan_is_due.
    """
    if has_pending_request(user_email):
        return True

    if FIXED_SCAN_HOURS:
        return _fixed_scan_is_due(last_scan_at(user_email), now or utcnow())

    prefs = user_manager.get_preferences(user_email) or {}
    hours = prefs.get("scan_frequency_hours") or DEFAULT_SCAN_FREQUENCY_HOURS

    previous = last_scan_at(user_email)
    if previous is None:
        return True

    now = now or utcnow()
    if previous.tzinfo is not None:
        previous = previous.replace(tzinfo=None)

    return _scheduled_scan_is_due(previous, now, hours)


def _scan_zone():
    try:
        return ZoneInfo(SCAN_TZ)
    except Exception:
        logger.warning("Unknown AUTO_SCAN_TZ %r; reading the schedule in UTC.", SCAN_TZ)
        return timezone.utc


def _fixed_scan_is_due(previous, now):
    """Whether `now` (naive UTC) is a fixed scan time not yet scanned for.

    Unlike the interval schedule there is no catch-up: the cron only fires around
    the fixed hours, so a missed run is picked up at the next one.
    """
    local_now = now.replace(tzinfo=timezone.utc).astimezone(_scan_zone())
    if SCAN_WEEKDAYS_ONLY and local_now.weekday() >= 5:
        return False
    if local_now.hour not in FIXED_SCAN_HOURS:
        return False
    if previous is None:
        return True
    if previous.tzinfo is not None:
        previous = previous.replace(tzinfo=None)
    slot = local_now.replace(minute=0, second=0, microsecond=0)
    return previous < slot.astimezone(timezone.utc).replace(tzinfo=None)


def _scheduled_scan_is_due(previous, now, hours):
    """Whether this interval's slot has come round, given naive-UTC times.

    "Has the interval elapsed" is the wrong question: someone who pressed "Run
    scan now" at 4pm would have their next daily scan fall due at 4pm the day
    after, and stay there — which is the drift this exists to remove. The question
    is whether the slot this hour belongs to has been scanned yet.

    Reading the local hour on each tick is also what carries this through a
    daylight saving change: the hourly cron has a tick at 9am either way, so there
    is no offset to keep in step.
    """
    local_now = now.replace(tzinfo=timezone.utc).astimezone(_scan_zone())

    if local_now.hour in scan_hours(hours):
        slot = local_now.replace(minute=0, second=0, microsecond=0)
        if previous < slot.astimezone(timezone.utc).replace(tzinfo=None):
            return True

    # A missed slot — a failed run, a deploy, an outage — should cost an hour or
    # two rather than a whole interval. Catching up here does not move the next
    # slot: those are anchored to the clock, not to the last scan.
    return previous + timedelta(hours=hours + 1) <= now


def run_scheduled_scan(force=False):
    emails = user_manager.list_auto_enabled_users()
    due = emails if force else [email for email in emails if user_is_due(email)]

    logger.info("Scheduled scan: %d opted-in user(s), %d due now.", len(emails), len(due))
    for email in due:
        try:
            dispatch_scan(email)
        except Exception as exc:
            logger.error("Scan failed for %s: %s", email, exc, exc_info=True)


def scan_user(user_email, wait_seconds=0):
    def waiting(seconds_left):
        logger.info("Another scan for %s holds the lock; waiting up to %ds for it to finish or expire.",
                    user_email, seconds_left)

    with _user_lock(f"scan:{user_email}", SCAN_LOCK_TTL, wait_seconds=wait_seconds,
                    on_wait=waiting) as acquired:
        if not acquired:
            logger.info("Scan for %s already running; skipping.", user_email)
            return
        _scan_user(user_email)


def _scan_user(user_email):
    if not user_manager.is_profile_complete(user_email):
        logger.info("Skipping scan for %s: profile incomplete.", user_email)
        return

    profile = user_manager.load_profile(user_email)
    if not profile:
        return

    prefs = profile.get("preferences", {})
    window_past_days = prefs.get("window_past_days", 14)
    window_future_days = prefs.get("window_future_days", 90)

    airtable_client = create_airtable_client(profile["airtable_api_key"])
    candidate_sessions = airtable_client.get_booked_sessions(
        user_email=user_email,
        window_past_days=window_past_days,
        window_future_days=window_future_days,
    )
    candidate_sessions = settle_filed_tickets(airtable_client, user_email, candidate_sessions)
    candidate_sessions = annotate_conflicts(
        airtable_client, candidate_sessions, user_email, window_past_days, window_future_days
    )

    # Sessions the person took off the list stay off it. Held back before anything
    # else looks at them, so a removed session is never booked and never emailed
    # about as a conflict either — the decision has already been made.
    excluded = excluded_session_ids(user_email)
    conflicts = [s for s in candidate_sessions if s.is_conflict and s.s_id not in excluded]

    zoom_notices = []
    if conflicts and auto_send_conflict_emails_enabled():
        if DRY_RUN:
            conflicts = _preview_zoom_notices(user_email, conflicts)
        else:
            _, zoom_notices = _resolve_by_zoom(user_email, conflicts, airtable_client)
            conflicts = [s for s in conflicts if s.is_conflict]
    clean = [s for s in candidate_sessions
             if not s.is_conflict and s.s_id not in excluded]
    conflicts_out = [conflict_payload(s) for s in conflicts]

    logger.info("Scan for %s: %d candidate(s), %d clean, %d conflicted.",
                user_email, len(candidate_sessions), len(clean), len(conflicts))

    _record_scan(user_email, candidate_sessions, conflicts_out, clean)
    # A pending request means a person pressed "Book now" and is waiting on an email.
    # Read it before clearing, since clearing is what marks the request as served.
    manual = has_pending_request(user_email)
    # Satisfied: this scan covers whatever prompted the request.
    clear_scan_request(user_email)

    if zoom_notices:
        try:
            send_zoom_notices_sent_email(user_manager.notification_email(user_email), zoom_notices)
        except Exception as exc:
            logger.error("Could not send Zoom email report to %s: %s", user_email, exc)

    # Conflicts are reported but never block the sessions that are fine.
    if conflicts_out:
        try:
            _email_new_conflicts(user_email, conflicts_out)
        except Exception as exc:
            logger.error("Could not send conflict email to %s: %s", user_email, exc)

    if clean:
        dispatch_booking(user_email, [s.s_id for s in clean], manual=manual)
    elif manual:
        # Nothing to book, but the button promised an email either way.
        try:
            send_booking_summary_email(user_manager.notification_email(user_email), [], [],
                                       conflict_sessions=conflicts_out, manual=True)
        except Exception as exc:
            logger.error("Could not send booking summary to %s: %s", user_email, exc)


def book_sessions(user_email, session_ids, manual=False, wait_seconds=0):
    with _user_lock(f"book:{user_email}", BOOK_LOCK_TTL, wait_seconds=wait_seconds) as acquired:
        if not acquired:
            logger.info("Booking for %s already running; skipping this batch.", user_email)
            return
        _book_sessions(user_email, session_ids, manual=manual)


def submit_to_gn(user_email, profile, sessions, progress_session_id=None, headless_mode=True,
                 allow_manual_site_selection=False, on_wait=None):
    """Drive the browser for these sessions and record what came back.

    The one place a booking actually happens, whether the scheduled run or the
    dashboard's button asked for it. Takes the single browser slot for exactly as
    long as Chrome runs, logs every submitted ticket, and folds the outcome into
    the latest scan so the dashboard can show it.

    Returns (successful, failed), or None when the slot never came free, in which
    case nothing was touched and the sessions stay unbooked in Airtable.
    """
    prefs = profile.get("preferences", {})
    with booking_slot(on_wait=on_wait) as slot:
        if not slot:
            return None
        results = gn_ticket.gn_ticket_handler(
            sessions,
            user_email,
            profile.get("servicenow_password"),
            ZOOM_ACCOUNT,
            progress_session_id,
            profile.get("airtable_api_key"),
            profile.get("totp_secret"),
            headless_mode=headless_mode,
            allow_manual_site_selection=allow_manual_site_selection,
            chatgpt_api_key=os.getenv("CHATGPT_API_KEY"),
            buffer_before=prefs.get("buffer_before", 10),
            buffer_after=prefs.get("buffer_after", 10),
        )

    successful = results.get("successful_sessions", [])
    failed = results.get("failed_sessions", [])
    ticket_log.add_successful_submissions(user_email, successful)
    _record_booking_outcome(user_email, successful, failed)
    logger.info("Booking for %s: %d succeeded, %d failed.", user_email, len(successful), len(failed))
    return successful, failed


def _book_sessions(user_email, session_ids, manual=False):
    if not user_manager.is_profile_complete(user_email):
        logger.info("Skipping booking for %s: profile incomplete.", user_email)
        return

    profile = user_manager.load_profile(user_email)
    if not profile:
        return

    prefs = profile.get("preferences", {})
    window_past_days = prefs.get("window_past_days", 14)
    window_future_days = prefs.get("window_future_days", 90)

    airtable_client = create_airtable_client(profile["airtable_api_key"])
    candidate_sessions = airtable_client.get_booked_sessions(
        user_email=user_email,
        window_past_days=window_past_days,
        window_future_days=window_future_days,
    )
    candidate_sessions = settle_filed_tickets(airtable_client, user_email, candidate_sessions)
    # Re-check: a conflict may have appeared between the scan and now.
    candidate_sessions = annotate_conflicts(
        airtable_client, candidate_sessions, user_email, window_past_days, window_future_days
    )

    # Re-read rather than trusting the ids we were handed: someone may have removed a
    # session on the dashboard between the scan and this run.
    excluded = excluded_session_ids(user_email)
    requested = {sid for sid in session_ids if sid not in excluded}
    send_to_gn = [s for s in candidate_sessions if s.s_id in requested and not s.is_conflict]
    conflicted = [conflict_payload(s) for s in candidate_sessions
                  if s.is_conflict and s.s_id not in excluded]

    def report(successful=None, failed=None):
        """Tell the person who pressed the button how it went. Only they are waiting
        on it — a scheduled run reports through the daily summary instead."""
        if not manual:
            return
        try:
            send_booking_summary_email(user_manager.notification_email(user_email),
                                       successful or [], failed or [],
                                       conflict_sessions=conflicted, manual=True)
        except Exception as exc:
            logger.error("Could not send booking summary to %s: %s", user_email, exc)

    removed = len(session_ids) - len(requested)
    if removed > 0:
        logger.info("Holding back %d of %d session(s) for %s: removed on the dashboard.",
                    removed, len(session_ids), user_email)

    skipped = len(requested) - len(send_to_gn)
    if skipped > 0:
        logger.info("Dropping %d of %d requested session(s) for %s: no longer bookable.",
                    skipped, len(requested), user_email)

    if not send_to_gn:
        report()
        return

    if MAX_BOOKINGS_PER_RUN and len(send_to_gn) > MAX_BOOKINGS_PER_RUN:
        logger.warning(
            "Capping this run at %d of %d bookable session(s) for %s (GN_MAX_BOOKINGS_PER_RUN). "
            "The remainder are picked up on the next run.",
            MAX_BOOKINGS_PER_RUN, len(send_to_gn), user_email,
        )
        send_to_gn = send_to_gn[:MAX_BOOKINGS_PER_RUN]

    if DRY_RUN:
        logger.warning(
            "DRY RUN for %s: would submit %d ticket(s) and is submitting none. Sessions: %s",
            user_email, len(send_to_gn),
            ", ".join(f"{s.s_id} ({s.title} @ {s.school})" for s in send_to_gn),
        )
        _record_booking_outcome(user_email, [], [])
        report()
        return {"dry_run": True, "would_book": [s.s_id for s in send_to_gn]}

    def announce(seconds_left):
        logger.info("%s (%s)", busy_notice(seconds_left), user_email)

    try:
        outcome = submit_to_gn(user_email, profile, send_to_gn, on_wait=announce)
    except Exception as exc:
        # Someone is waiting on an email for this run; a silent crash looks
        # identical to a run that is still going.
        logger.error("Booking run failed for %s: %s", user_email, exc, exc_info=True)
        failed = [{"title": f"{len(send_to_gn)} session(s)",
                   "error": gn_ticket.describe_error(exc)}]
        _record_booking_outcome(user_email, [], failed)
        report(failed=failed)
        raise

    if outcome is None:
        logger.warning(
            "Browser slot still busy after %d min for %s. Leaving these %d session(s) "
            "for the next run — nothing is lost, they stay unbooked in Airtable.",
            BUSY_MAX_WAIT_SECONDS // 60, user_email, len(send_to_gn),
        )
        failed = [{"title": f"{len(send_to_gn)} session(s)",
                   "error": "The browser was still busy after a long wait. Nothing "
                            "was booked; the next run picks these up."}]
        _record_booking_outcome(user_email, [], failed)
        report(failed=failed)
        return

    successful, failed = outcome
    for entry in failed:
        logger.warning("Not booked for %s: %s: %s", user_email, entry.get("title"), entry.get("error"))
    report(successful=successful, failed=failed)

    # One session failing is reported and retried. The run itself breaking (a changed
    # password, a changed login page) fails the job too, so Render shows it as failed.
    stopped = next((entry for entry in failed if entry.get("critical")), None)
    if stopped:
        raise RuntimeError(f"Booking run stopped: {stopped.get('error')}")


def _local_now():
    return datetime.now(ZoneInfo(DAILY_SUMMARY_TZ))


def _local_day_bounds_utc(local_date):
    """The UTC instants bracketing a local calendar day.

    Submissions are stored as naive UTC, but "today" means today where the person
    is, so the window has to be built in their zone and converted back.
    """
    zone = ZoneInfo(DAILY_SUMMARY_TZ)
    start_local = datetime.combine(local_date, datetime.min.time(), tzinfo=zone)
    end_local = start_local + timedelta(days=1)
    return (start_local.astimezone(timezone.utc).replace(tzinfo=None),
            end_local.astimezone(timezone.utc).replace(tzinfo=None))


def sessions_booked_on(user_email, local_date):
    start_utc, end_utc = _local_day_bounds_utc(local_date)
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return []
        rows = db.execute(
            select(TicketSubmission)
            .where(TicketSubmission.user_id == user.id,
                   TicketSubmission.submitted_at >= start_utc,
                   TicketSubmission.submitted_at < end_utc)
            .order_by(TicketSubmission.submitted_at)
        ).scalars().all()

    return [{
        "title": row.title,
        "school": row.school,
        "teacher": row.teacher,
        "ticket_id": row.ticket_id,
        "start_time": row.start_time.isoformat() if row.start_time else None,
        "warning": ("Airtable does not show this ticket yet. The next run will update it."
                    if row.status == AIRTABLE_PENDING else None),
    } for row in rows]


def outstanding_conflicts(user_email):
    """Conflicts from the most recent scan — what still needs a person."""
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return []
        scan = db.execute(
            select(ScanResult)
            .where(ScanResult.user_id == user.id)
            .order_by(ScanResult.scanned_at.desc())
        ).scalars().first()

    if not scan or not scan.conflicts_json:
        return []
    try:
        return json.loads(scan.conflicts_json)
    except (TypeError, json.JSONDecodeError):
        return []


def outstanding_failures(user_email, now=None):
    """What the most recent scan tried to book and could not, and still could."""
    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        summary = db.execute(
            select(ScanResult.summary)
            .join(User, User.id == ScanResult.user_id)
            .where(User.email == user_email.strip().lower())
            .order_by(ScanResult.scanned_at.desc())
        ).scalars().first()
    try:
        failures = json.loads(summary).get("failures", []) if summary else []
    except (TypeError, json.JSONDecodeError):
        return []
    # Once a session has started there is nothing left to book.
    return [entry for entry in failures
            if not entry.get("start_time")
            or datetime.fromisoformat(entry["start_time"]) > now]


def _summary_already_sent(user_email, summary_date):
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if not user:
            return True
        return db.execute(
            select(DailySummaryLog).where(DailySummaryLog.user_id == user.id,
                                          DailySummaryLog.summary_date == summary_date)
        ).scalars().first() is not None


def _record_summary_sent(user_email, summary_date):
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == user_email.strip().lower())).scalar_one_or_none()
        if user:
            db.add(DailySummaryLog(user_id=user.id, summary_date=summary_date))
            db.commit()


def send_daily_summaries(force=False):
    """Send each opted-in user their end-of-day summary, once per day.

    Called on every scheduled run. Most of them are before the cut-off or have
    already sent today's, and do nothing.
    """
    now_local = _local_now()
    if not force and now_local.hour < DAILY_SUMMARY_HOUR:
        return 0

    summary_date = now_local.date().isoformat()
    sent = 0

    for email in user_manager.list_auto_enabled_users():
        if not force and _summary_already_sent(email, summary_date):
            continue
        try:
            send_daily_summary_email(
                # The recipient is the only thing that follows the preference:
                # everything else here is keyed by the account address.
                user_manager.notification_email(email),
                sessions_booked_on(email, now_local.date()),
                outstanding_conflicts(email),
                summary_date,
                excluded_sessions=outstanding_exclusions(email),
                failed_sessions=outstanding_failures(email),
            )
            _record_summary_sent(email, summary_date)
            sent += 1
        except Exception as exc:
            logger.error("Could not send the daily summary to %s: %s", email, exc)

    if sent:
        logger.info("Sent %d daily summary email(s) for %s.", sent, summary_date)
    return sent

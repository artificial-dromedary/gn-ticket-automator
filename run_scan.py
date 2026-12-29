#!/usr/bin/env python
"""Entrypoint for the scheduled scan.

This is what the Render Cron Job runs: one short-lived process that scans and
books for everyone who is due, then exits.

    python run_scan.py                  # scan and book for everyone who is due
    python run_scan.py --force          # ignore intervals, scan every opted-in user
    python run_scan.py --dry-run        # everything except submitting to ServiceNow
    python run_scan.py --user a@b.org   # one user, regardless of interval (repeatable)
    python run_scan.py --list-users     # show who is opted in, do nothing else
    python run_scan.py --daily-summary  # send the end-of-day summary now

Exit codes: 0 success, 1 one or more users failed, 2 misconfiguration.
"""
import argparse
import logging
import os
import sys


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Run the GN Ticket Automator scheduled scan.")
    parser.add_argument("--user", action="append", dest="users", metavar="EMAIL",
                        help="Only scan this user. Repeatable. Defaults to every opted-in user.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Do everything except submit tickets to ServiceNow.")
    parser.add_argument("--list-users", action="store_true",
                        help="Print the opted-in users and exit without scanning.")
    parser.add_argument("--force", action="store_true",
                        help="Scan every opted-in user now, ignoring their chosen interval.")
    parser.add_argument("--daily-summary", action="store_true",
                        help="Send the end-of-day summary now and exit, whatever the hour.")
    parser.add_argument("--max-bookings", type=int, default=None, metavar="N",
                        help="Cap bookings per user per run. 0 means no cap.")
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv if argv is not None else sys.argv[1:])

    # These are read at import time by tasks.py, so they must be set before it loads.
    if args.dry_run:
        os.environ["GN_DRY_RUN"] = "1"
    if args.max_bookings is not None:
        os.environ["GN_MAX_BOOKINGS_PER_RUN"] = str(args.max_bookings)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("run_scan")

    if not os.getenv("APP_ENCRYPTION_KEY"):
        log.error("APP_ENCRYPTION_KEY is not set. Stored credentials cannot be decrypted.")
        return 2

    try:
        from db import init_db
        init_db()
        import tasks
        from user_profiles import user_manager
    except Exception:
        log.exception("Could not start: import or database setup failed.")
        return 2

    if tasks.DRY_RUN:
        log.warning("DRY RUN: no tickets will be submitted to ServiceNow.")

    if args.list_users:
        for email in user_manager.list_auto_enabled_users():
            print(email)
        return 0

    if args.daily_summary:
        log.info("Sending the daily summary on request.")
        tasks.send_daily_summaries(force=True)
        return 0

    if args.users:
        # Naming someone explicitly is a request to scan them, interval or not.
        emails = args.users
    else:
        opted_in = user_manager.list_auto_enabled_users()
        if not opted_in:
            log.info("No users have auto-booking enabled. Nothing to do.")
            return 0

        emails = opted_in if args.force else [e for e in opted_in if tasks.user_is_due(e)]
        if not emails:
            log.info("%d user(s) opted in, none due yet.", len(opted_in))
            _send_daily_summaries(log)
            return 0

    failed = set()

    def scan(email):
        try:
            log.info("Scanning %s", email)
            tasks.dispatch_scan(email)
        except Exception:
            failed.add(email)
            log.exception("Scan failed for %s", email)

    for email in emails:
        scan(email)

    # Someone who pressed "Book now" while this was running was told this run would
    # pick it up. One pass, and not for anyone who just failed: their request stands
    # until a scan succeeds, so retrying here could go round forever.
    if not args.users:
        for email in user_manager.list_auto_enabled_users():
            if email not in failed and tasks.has_pending_request(email):
                scan(email)

    log.info("Run complete: %d user(s), %d failure(s).", len(emails), len(failed))

    # After scanning, so today's bookings are in the summary.
    _send_daily_summaries(log)

    return 1 if failed else 0


def _send_daily_summaries(log):
    """Send the end-of-day summary if it is due. Never fails the run."""
    import tasks
    try:
        tasks.send_daily_summaries()
    except Exception:
        log.exception("Daily summary failed.")


if __name__ == "__main__":
    sys.exit(main())

"""Weekly approval email: lists every show waiting in the review queue.

Sent to the musicinslc inbox every Tuesday so emailed and submitted shows get approved
before the weekend. Each upcoming pending show is listed by night with its venue, where it
came from, who sent it and any notes, followed by a link to the admin review queue. Shows
that already started today are counted separately; they are deleted once the date is over.

Sent from the inbox to itself over Gmail SMTP with the same app password the inbox reader
uses. It carries the digest header, so the inbox reader skips it.

Usage:
    python run_approvals.py
    python run_approvals.py --soon        # other days: only shows in the next 3 days, and only if any wait
    DRY_RUN=1 python run_approvals.py     # print the email instead of sending it
"""
from __future__ import annotations

import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from slclive import guides, review_stats, settings
from slclive.db import DB
from slclive.normalize import load_guides
from run_digest import DIGEST_HEADER

LOCAL = ZoneInfo("America/Denver")

SOURCE_LABELS = {"email": "Emailed", "submission": "Submitted on the site", "pasted": "Pasted on the admin page"}


def _when(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(LOCAL)


def _source(row: dict) -> str:
    src = row.get("source") or ""
    return SOURCE_LABELS.get(src) or SOURCE_LABELS.get(src.split(":", 1)[0]) or src


REVIEW_DAYS = 30
SOON_DAYS = 3
GUIDE_CHECK_WEEKDAY = 3     # Thursday, before the weekend


REQUEST_LABELS = {"show_list": "List of shows", "venue": "Venue", "special_event": "Special event",
                  "question": "Question"}


def build(rows: list[dict], now: datetime | None = None, reviewed: list[dict] | None = None,
          requests: list[dict] | None = None, reports: int = 0, people: int = 0) -> tuple[str, str]:
    now = now or datetime.now(timezone.utc)
    upcoming = sorted((r for r in rows if _when(r["starts_at"]) >= now), key=lambda r: r["starts_at"])
    past = len(rows) - len(upcoming)
    admin = f"{settings.SITE_URL.rstrip('/')}/admin.html"

    lines: list[str] = []
    if people:
        lines += [f"REPORTS ABOUT PEOPLE ({people} open)", f"Check these first: {admin}", ""]
    if upcoming:
        lines.append(f"{len(upcoming)} upcoming show{'s' if len(upcoming) != 1 else ''} waiting for your approval.")
        lines.append(f"Approve or reject them here: {admin}")
        lines.append("")
        night = None
        for r in upcoming:
            when = _when(r["starts_at"])
            day = when.strftime("%A, %B %-d")
            if day != night:
                lines.append(day.upper())
                night = day
            lines.append(f"  {when.strftime('%-I:%M %p')}  {r['title']} at {r['venue_name']}")
            detail = [_source(r)]
            who = r.get("submitter_name") or r.get("submitter_email")
            if who:
                detail.append(f"from {who}")
            lines.append("      " + ", ".join(detail))
            if r.get("submitter_notes"):
                lines.append(f"      Notes: {r['submitter_notes'].strip()[:200]}")
            link = r.get("ticket_url") or r.get("source_url")
            if link:
                lines.append(f"      {link}")
            lines.append("")
    else:
        lines.append("Nothing is waiting for approval this week.")
        lines.append("")
    if past:
        lines.append(f"{past} pending show{'s have' if past != 1 else ' has'} already started and will be deleted once the date is over.")
        lines.append("")
    if reports:
        lines.append(f"PROBLEM REPORTS ({reports} open)")
        lines.append(f"Check them here: {admin}")
        lines.append("")
    if requests:
        lines.append(f"MESSAGES AND REQUESTS ({len(requests)} open)")
        for r in requests:
            label = REQUEST_LABELS.get(r.get("kind"), r.get("kind"))
            title = f"{label}: {r['subject']}" if r.get("subject") and r["subject"] != label else label
            lines.append(f"  {title}")
            lines.append(f"      {str(r.get('submitter_role', '')).capitalize()}, from {r.get('name')} ({r.get('email')})")
        lines.append(f"Read them here: {admin}")
        lines.append("")
    lines += review_stats.summarize(reviewed or [], REVIEW_DAYS)
    lines.append(f"Admin page: {admin}")

    subject = (f"Music in SLC: {len(upcoming)} show{'s' if len(upcoming) != 1 else ''} to approve" if upcoming
               else "Music in SLC: no shows to approve this week")
    if requests:
        subject += f", {len(requests)} message{'s' if len(requests) != 1 else ''} open"
    if reports:
        subject += f", {reports} problem report{'s' if reports != 1 else ''}"
    if people:
        subject += f", {people} report{'s' if people != 1 else ''} about people"
    return subject, "\n".join(lines)


def build_soon(rows: list[dict], now: datetime | None = None, guide_note: str | None = None,
               people: int = 0) -> tuple[str, str] | None:
    """The daily heads-up between Tuesday emails, or None when there is nothing to say."""
    now = now or datetime.now(timezone.utc)
    soon = [r for r in rows if now <= _when(r["starts_at"]) <= now + timedelta(days=SOON_DAYS)]
    if not soon and people:
        body = f"{people} open report{'s' if people != 1 else ''} about people. Check them here: {settings.SITE_URL.rstrip('/')}/admin.html"
        return "Music in SLC: a person was reported", body + (f"\n\n{guide_note}" if guide_note else "")
    if not soon:
        if not guide_note:
            return None
        return "Music in SLC: weekend guide check", guide_note
    subject, body = build(soon, now, people=people)
    body = body.replace("waiting for your approval.", f"in the next {SOON_DAYS} days waiting for your approval.", 1)
    if guide_note:
        body += "\n\n" + guide_note
    return subject.replace("to approve", "to approve soon"), body


def guide_note(reader, now: datetime) -> str | None:
    """On Thursdays, a reminder when no local guide has been read since the last weekend."""
    if now.astimezone(LOCAL).weekday() != GUIDE_CHECK_WEEKDAY or guides.recent(reader, now - timedelta(days=4)):
        return None
    return guides.reminder(load_guides())


def main() -> int:
    if not (settings.SUPABASE_URL and settings.SUPABASE_SERVICE_KEY):
        print("SUPABASE_URL and SUPABASE_SERVICE_KEY are needed to build the approval email", file=sys.stderr)
        return 1
    reader = DB(dry_run=False)
    if not settings.DRY_RUN:
        reader.clear_past_pending()
    rows = reader._get("events", {
        "select": "title,venue_name,starts_at,source,source_url,ticket_url,"
                  "submitter_name,submitter_email,submitter_notes",
        "status": "eq.pending", "order": "starts_at", "limit": 1000,
    })
    if "--soon" in sys.argv[1:]:
        now = datetime.now(timezone.utc)
        found = build_soon(rows, now, guide_note(reader, now), reader.open_person_report_count())
        if not found:
            print("nothing in the queue starts soon", file=sys.stderr)
            return 0
        return send(*found)
    since = (datetime.now(timezone.utc) - timedelta(days=REVIEW_DAYS)).isoformat(timespec="seconds")
    try:
        reviewed = reader._get("events", {
            "select": "title,venue_name,source,submitter_email,review_reason,review_edits,review_notes",
            "reviewed_at": f"gte.{since}", "limit": 5000,
        })
    except Exception as e:  # before migration 004 the columns don't exist yet
        print(f"review summary skipped: {type(e).__name__}: {e}", file=sys.stderr)
        reviewed = []
    try:
        requests = reader._get("requests", {"select": "kind,submitter_role,name,email,subject",
                                            "status": "eq.open", "order": "created_at", "limit": 200,
                                            "or": "(details->>pasted.is.null,details->>pasted.neq.yes)"})
    except Exception as e:  # before migration 005 the table doesn't exist yet
        print(f"requests skipped: {type(e).__name__}: {e}", file=sys.stderr)
        requests = []
    subject, body = build(rows, reviewed=reviewed, requests=requests, reports=reader.open_report_count(),
                          people=reader.open_person_report_count())
    return send(subject, body)


def send(subject: str, body: str) -> int:
    if settings.DRY_RUN or not settings.INBOX_APP_PASSWORD:
        print(subject + "\n\n" + body)
        return 0
    msg = EmailMessage()
    msg["From"] = f"Music in SLC <{settings.INBOX_ADDRESS}>"
    msg["To"] = settings.APPROVALS_TO or settings.INBOX_ADDRESS
    msg["Subject"] = subject
    msg[DIGEST_HEADER] = "approvals"
    msg.set_content(body)
    with smtplib.SMTP_SSL(settings.INBOX_SMTP_HOST, 465) as smtp:
        smtp.login(settings.INBOX_ADDRESS, settings.INBOX_APP_PASSWORD)
        smtp.send_message(msg)
    print(f"sent: {subject}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

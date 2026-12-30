"""Local guides as a coverage check.

A guide is any message that lists shows at many rooms, such as a DJ publication's weekly
lineup forwarded as screenshots. Besides feeding the review queue, each one is compared with
what the calendar already holds, so the shows and rooms our sources miss are named in Source
health and the weekly digest instead of being found by a visitor."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Optional

from .db import _minutes_apart, _night, _untimed
from .models import Show
from .normalize import TZ, _venue_key, match_venue

MIN_VENUES = 5          # a flyer or a band's run of dates names fewer rooms than this
SAME_NIGHT_MINUTES = 180
_NO_LINEUP = re.compile(r"\b(tba|tbd|to be announced)\b", re.I)
# Not a room we could add to the venue list
_NO_ROOM = re.compile(r"\b(secret location|location tba|venue tba|tba|house concert|unknown)\b", re.I)

READER_NOTE = (
    "DJ sets and club nights count as live music. In a guide covering many rooms, record every "
    "listing on every image, one show per room and night. A heading may join the room and the "
    "party's name (\"ROOM • PARTY NAME\"): the room is the venue and the party belongs in the title. "
    "When a listing names no performer (\"DJ lineup TBA\"), use the party's name as the title, or "
    "\"DJ night\" if it has none, and leave artists empty."
)


def is_guide(shows: Iterable[Show]) -> bool:
    return len({_venue_key(s.venue_name or "") for s in shows}) >= MIN_VENUES


def no_lineup(show: Show) -> bool:
    """Call before resolve(), which fills empty artists from the title."""
    return not [a for a in show.artists if not _NO_LINEUP.search(a)]


@dataclass
class Report:
    listed: int = 0
    waiting: int = 0
    missing: list[str] = field(default_factory=list)
    rooms: list[str] = field(default_factory=list)      # not on the venue list

    @property
    def total(self) -> int:
        return self.listed + self.waiting + len(self.missing)

    def summary(self) -> str:
        parts = [f"{self.listed} of {self.total} already on the calendar, {self.waiting} waiting for review, "
                 f"{len(self.missing)} missing."]
        if self.rooms:
            parts.append("Rooms not on the venue list: " + ", ".join(self.rooms) + ".")
        if self.missing:
            parts.append("Missing: " + "; ".join(self.missing) + ".")
        return " ".join(parts)


def compare(db, show: Show, nameless: bool, report: Report) -> bool:
    """Count one resolved show and say whether to save it. A show that may be one we already list
    under another name goes to the queue with a note, never straight to the calendar."""
    if not show.venue_slug and not _NO_ROOM.search(show.venue_name) and show.venue_name not in report.rooms:
        report.rooms.append(show.venue_name)
    match = db._find_match(show)
    if match:
        if match.get("status") == "pending":
            report.waiting += 1
        else:
            report.listed += 1
        return True
    night = _night(show.fingerprint)
    near = [r for fp, r in db._load_existing().items()
            if _night(fp) == night and r.get("status") in ("published", "pending")
            and (_untimed(r) or _minutes_apart(r.get("starts_at"), show.starts_at) <= SAME_NIGHT_MINUTES)]
    if near and nameless:
        # "DJ lineup TBA" at a room that already has a listing that night adds nothing
        if any(r["status"] == "published" for r in near):
            report.listed += 1
        else:
            report.waiting += 1
        return False
    report.missing.append(f"{show.starts_at.astimezone(TZ).strftime('%a %b %-d')} {show.title} at {show.venue_name}")
    if near:
        show.status = "pending"
        titles = ", ".join(f"\"{r['title']}\"" for r in near[:3])
        show.submitter_notes = f"{show.submitter_notes or ''} May be the same as {titles}, already listed there that night."[:500].strip()
    return True


def log(db, name: str, report: Report) -> None:
    db.log_run(f"guide:{name}", True, found=report.total, inserted=len(report.missing), error=report.summary())


def recent(db, since: datetime) -> list[dict]:
    return db._get("source_runs", {"select": "source,found,inserted,error,ran_at", "source": "like.guide:*",
                                   "ran_at": f"gte.{since.isoformat(timespec='seconds')}",
                                   "order": "ran_at.asc", "limit": 50})


def reminder(configured: list[dict]) -> Optional[str]:
    if not configured:
        return None
    names = ", ".join(f"{g['name']} ({g['url']})" for g in configured)
    return ("No local guide has been read this week. Screenshot every slide of the latest lineup and email the "
            f"pictures to the inbox in one message: {names}")


def unlisted_rooms(rows: Iterable[dict], venues) -> list[str]:
    """Rooms with upcoming shows that aren't on the venue list, busiest first."""
    venues = list(venues)
    counts: dict[str, int] = {}
    for r in rows:
        name = r.get("venue_name") or ""
        if name and not _NO_ROOM.search(name) and not match_venue(name, venues, r.get("city")):
            counts[name] = counts.get(name, 0) + 1
    return [f"{n} ({c} show{'s' if c != 1 else ''})" for n, c in sorted(counts.items(), key=lambda x: (-x[1], x[0].lower()))]


def silent_rooms(rows: Iterable[dict], venues) -> list[str]:
    """Listed rooms with no upcoming show, no calendar we read and no watchdog: gaps nothing else reports."""
    venues = list(venues)
    busy = set()
    for r in rows:
        v = match_venue(r.get("venue_name"), venues, r.get("city"))
        if v:
            busy.add(v.slug)
    return [v.name for v in venues
            if v.slug not in busy and not v.expect_shows_within_days and not v.seasonal and not v.recurring
            and (v.strategy == "feeds_only" or not v.calendar_urls)]

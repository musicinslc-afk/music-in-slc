"""The State Room Presents calendar (thestateroompresents.com), the main AXS seller in Salt Lake.

AXS itself blocks automated visitors, so its Salt Lake shows come from the promoter's own
calendar. That calendar is a Joomla DPCalendar whose month view loads its events as JSON from
index.php; we ask for the next twelve months in one request. Each event page links to AXS.

Calendars: 15 The State Room, 16 The Commonwealth Room, 17 Eccles Theater ("Live at the Eccles",
which mixes concerts with comedy and talks, so those wait for review unless Ticketmaster, which
only sends music, confirms them), 20 other rooms.

The calendar's start is often when doors open, and sometimes neither time (Lotus: 6pm for a 7pm door and
8pm show), so the State Room and Commonwealth Room times are read from each show's own page."""
from __future__ import annotations

import html as htmllib
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .. import fetch
from ..models import Show
from ..normalize import TZ, clean, load_venues, match_venue, parse_dt
from .venue_parsers import parse_clock

SITE = "https://thestateroompresents.com/"
CALENDARS = {15: "The State Room", 16: "The Commonwealth Room", 17: "Eccles Theater", 20: ""}
REVIEW_CALENDARS = {17}


def _calendar_id(event: dict) -> Optional[int]:
    for c in event.get("classNames") or []:
        m = re.fullmatch(r"dp-event-calendar-(\d+)", c)
        if m:
            return int(m.group(1))
    return None


def _blurb(description: str) -> Optional[str]:
    m = re.search(r'tooltip__description">(.*?)</div>', description or "", re.S)
    if not m:
        return None
    text = re.sub(r"<[^>]+>", " ", m.group(1))
    return clean(htmllib.unescape(text))


_PLACE = re.compile(r"\bat the ((?:[A-Z][\w'’&.]*\s+){0,5}(?:Theat(?:re|er)|Hall|Room|Center|Centre|"
                    r"Amphitheat(?:re|er)|Ballroom|Arena|Park))\b")


def _named_venue(blurb: Optional[str]):
    """The venue the blurb says the show is at ("...at the Capitol Theatre in downtown Salt Lake
    City"). The promoter files some shows at other rooms under its State Room calendar."""
    for m in _PLACE.finditer(blurb or ""):
        v = match_venue(m.group(1), load_venues())
        if v:
            return v
    return None


def parse(data: dict) -> list[Show]:
    cutoff = datetime.now(TZ) - timedelta(days=1)
    shows = []
    for ev in (data.get("data") or {}).get("events") or []:
        cal = _calendar_id(ev)
        if cal not in CALENDARS:
            continue
        title = clean(htmllib.unescape(ev.get("title") or ""))
        starts = parse_dt(ev.get("start"))
        if not title or not starts or starts < cutoff:
            continue
        cancelled = bool(re.match(r"^\[?\s*(cancell?ed|canceled)\s*\]?\s*:?\s*", title, re.I))
        title = re.sub(r"^\[?\s*(cancell?ed|canceled|postponed)\s*\]?\s*:?\s*", "", title, flags=re.I)
        page = urljoin(SITE, ev.get("url") or "")
        blurb = _blurb(ev.get("description") or "")
        venue_name = CALENDARS[cal]
        city = "Salt Lake City" if cal in (15, 17) else ("South Salt Lake" if cal == 16 else None)
        review = cal in REVIEW_CALENDARS
        named = _named_venue(blurb)
        if named and named.name != venue_name:
            # Another room's show (often Live at the Eccles), so it waits for Ticketmaster like Eccles
            venue_name, city, review = named.name, named.city, True
        shows.append(Show(
            title=title,
            starts_at=starts,
            venue_name=venue_name,
            city=city,
            description=blurb,
            ticket_url=page or None,
            source_url=page or None,
            cancelled=cancelled,
            status="pending" if review else "published",
            source="stateroom",
        ))
    return shows


def page_times(html: str):
    """(doors, show) as the show's page gives them, either one None when it doesn't."""
    soup = BeautifulSoup(html, "html.parser")
    found = (soup.select_one(f"dl.dp-field-time-{kind} dd") for kind in ("doors", "music"))
    return tuple(parse_clock(el.get_text(" ")) if el else None for el in found)


def use_page_times(shows: list[Show]) -> None:
    for show in shows:
        if show.status != "published" or not show.source_url:
            continue
        try:
            doors, starts = page_times(fetch.get(show.source_url).text)
        except fetch.RateLimited:
            return      # the site asked us to slow down: keep the calendar's times until the next run
        except Exception:
            continue    # one unreadable page keeps the calendar's time
        if not starts:
            continue
        day = show.starts_at.astimezone(TZ).date()
        show.starts_at = datetime.combine(day, starts, TZ)
        show.doors_at = datetime.combine(day, doors, TZ) if doors and doors <= starts else None
        show.time_confirmed = True


def fetch_shows(months_ahead: int = 12) -> list[Show]:
    today = datetime.now(TZ).date()
    end = today + timedelta(days=31 * months_ahead)
    params = [("option", "com_dpcalendar"), ("view", "events"), ("format", "raw"), ("limit", "0"),
              ("list[start-date]", f"{today}T00:00:00"), ("list[end-date]", f"{end}T00:00:00")]
    params += [("filter[calendars][]", str(c)) for c in CALENDARS]
    r = fetch.get(urljoin(SITE, "index.php"), params=params)
    shows = parse(r.json())
    use_page_times(shows)
    return shows

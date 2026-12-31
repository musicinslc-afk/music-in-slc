"""Cleaning, venue matching, county filtering and duplicate fingerprints."""
from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, date, time, timedelta
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import yaml
from dateutil import parser as dateparser

from . import settings
from .genres import map_genres
from .models import Show

TZ = ZoneInfo(settings.TIMEZONE)


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
_ENTITY = re.compile(r"&(?:#\d{1,7}|#x[0-9a-f]{1,6}|[a-z][a-z0-9]{1,31});", re.I)


def unescape(text: str) -> str:
    """Turn HTML codes some sites leave in plain text ("Santa&#8217;s") into characters. A bare "&" is
    left alone; text encoded twice ("&amp;#8217;") is decoded twice."""
    for _ in range(2):
        if not _ENTITY.search(text):
            break
        text = _ENTITY.sub(lambda m: html.unescape(m.group(0)), text)
    return text


def clean(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    text = unicodedata.normalize("NFKC", unescape(str(text)))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text


_SUPPORT_SPLIT = re.compile(
    r"\s*,\s*|\s+/\s+|\s+(?:w/|with|feat\.?|ft\.?|featuring|plus|and special guests?|special guests?:?)\s*",
    re.I,
)
_PREFIX_NOISE = re.compile(
    r"^(?:.*?\bpresents?:?\s+|an evening with\s+|live:?\s+|in concert:?\s+|sold out[:!-]*\s*|"
    r"rescheduled[:!-]*\s*|postponed[:!-]*\s*|canceled[:!-]*\s*|cancelled[:!-]*\s*)",
    re.I,
)
_TOUR_SUFFIX = re.compile(r"\s+(?:[-–—:|]\s+.*\btour\b.*|[-–—:|]\s+.*\b20\d\d\b.*|\(.*\btour\b.*\))$", re.I)


def split_artists(title: str) -> list[str]:
    """Best-effort split of 'Headliner w/ Opener, Opener 2' into artist names."""
    t = clean(title) or ""
    t = _PREFIX_NOISE.sub("", t)
    t = _TOUR_SUFFIX.sub("", t)
    parts = [p.strip(" -–—:|") for p in _SUPPORT_SPLIT.split(t)]
    # Don't trust a split that leaves tiny fragments ("AC/DC" style names)
    parts = [p for p in parts if p]
    if len(parts) > 1 and any(len(p) <= 3 for p in parts):
        return [t.strip()]
    return parts[:12] or [t.strip()]


def bill_from_description(title: Optional[str], description: Optional[str]) -> list[str]:
    """Some calendars name the openers only in the description: "TITLE with A, B / An All Ages show at
    ROOM." Returns the title's acts and the openers, or nothing when the text isn't in that form."""
    title, text = clean(title) or "", clean(description) or ""
    if not title or not text.lower().startswith(title.lower() + " with "):
        return []
    support, slash, rest = text[len(title) + 6:].partition(" / ")
    names = [n.strip() for n in support.split(",") if n.strip()]
    if not slash or " show at " not in rest or not names or any(len(n) > 60 for n in names):
        return []       # a sentence, not a list of bands
    return split_artists(title) + names


def headliner_key(title: str, artists: Iterable[str] | None = None) -> str:
    base = next(iter(artists), None) if artists else None
    base = base or split_artists(title)[0]
    base = base.lower()
    base = re.sub(r"^the\s+", "", base)
    base = re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode())
    return base[:40] or "show"


def similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------
def parse_dt(value, default_time: time | None = time(19, 0)) -> Optional[datetime]:
    """Parse many date formats into an aware datetime in Mountain time."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, default_time or time(0, 0))
    else:
        s = str(value).strip()
        try:
            dt = dateparser.parse(s, default=datetime.combine(datetime.now(TZ).date(), default_time or time(0, 0)))
        except (ValueError, OverflowError):
            return None
        # A bare date ("2026-11-02") parses to midnight; use the default show time instead
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) and default_time:
            dt = datetime.combine(dt.date(), default_time)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def is_bare_date(value) -> bool:
    """Whether a source gave a date with no time, which parse_dt() fills with the usual evening start."""
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value or "").strip()))


def is_midnight(dt: Optional[datetime]) -> bool:
    """Calendars mark an event with no start time as starting at midnight."""
    return bool(dt) and dt.astimezone(TZ).time() == time(0, 0)


# ---------------------------------------------------------------------------
# Venues
# ---------------------------------------------------------------------------
@dataclass
class Venue:
    slug: str
    name: str
    city: Optional[str] = None
    address: Optional[str] = None
    age_policy: Optional[str] = None
    default_genres: list[str] = field(default_factory=list)
    former_default_genres: list[list[str]] = field(default_factory=list)   # earlier defaults still stored on shows
    aliases: list[str] = field(default_factory=list)
    calendar_urls: list[str] = field(default_factory=list)
    ics_url: Optional[str] = None
    strategy: str = "auto"                  # auto | render | feeds_only
    parser: Optional[str] = None            # a layout parser in sources/venue_parsers.py
    ticketsauce_partner: Optional[str] = None
    recurring: list[dict] = field(default_factory=list)   # standing weekly nights (see venue_parsers.recurring)
    schedule_images: bool = False           # also read the page's lineup poster images with the AI reader
    mato_venue: Optional[str] = None        # the venue's page slug on ma.to (read by the Mato source)
    expect_shows_within_days: Optional[int] = None   # coverage watchdog: flag if nothing upcoming
    music_only: bool = False                # mixed-use room: keep live music, drop the rest
    read_every_hours: Optional[int] = None  # leave a site that limits requests alone for this long between reads
    skip_event_data: bool = False           # its event data names no performers: have the AI reader read the page
    review_unclear: bool = False            # arts center: drop plays, dance and film, hold unclear titles for review
    music_starts: Optional[str] = None      # "21:00": used when the venue's events come with no start time
    seasonal: bool = False                  # watchdog stays quiet in the off season (Oct through Mar)
    kind: Optional[str] = None              # for the Venues page: Bar, Club, Theater, Arena...
    capacity: Optional[int] = None          # approximate
    website: Optional[str] = None           # the venue's own site, when it isn't the calendar page
    social: Optional[str] = None            # Instagram or Facebook page, when there is no website
    image: Optional[str] = None             # picture override for the Venues page
    wikipedia: Optional[str] = None         # Wikipedia article whose photo the Venues page can use
    id: Optional[str] = None  # filled from the database

    @property
    def keys(self) -> set[str]:
        return {_venue_key(n) for n in [self.name, *self.aliases]}

    def to_row(self) -> dict:
        return {
            "slug": self.slug, "name": self.name, "city": self.city, "address": self.address,
            "age_policy": self.age_policy, "default_genres": self.default_genres,
            "aliases": self.aliases,
            "website": self.website or (self.calendar_urls[0] if self.calendar_urls else None),
        }


def _venue_key(name: str) -> str:
    n = name.lower()
    n = re.sub(r"\b(salt lake city|slc|utah|ut)\b", " ", n)
    n = re.sub(r"^the\s+", "", n.strip())
    return re.sub(r"[^a-z0-9]+", "", n)


_CITY_KEYS = {re.sub(r"[^a-z0-9]+", "", c) for c in settings.COVERED_CITIES}


@lru_cache(maxsize=1)
def _config() -> dict:
    return yaml.safe_load((settings.CONFIG_DIR / "venues.yaml").read_text())


def load_venues() -> tuple[Venue, ...]:
    return tuple(Venue(**v) for v in _config()["venues"])


def load_feeds() -> list[dict]:
    """Calendar feeds that cover many venues at once (see `feeds:` in venues.yaml)."""
    return list(_config().get("feeds") or [])


def load_guides() -> list[dict]:
    """Local guides the calendar is checked against (see `guides:` in venues.yaml)."""
    return list(_config().get("guides") or [])


def moved_to(venue: Optional[Venue], day: str, headliner: str, venues: Iterable[Venue]) -> Optional[Venue]:
    """The venue a show is really at: its own, or the one it moved to (see `moves:` in venues.yaml).
    `headliner` is the headliner_key at the end of a fingerprint."""
    for m in (_config().get("moves") or []) if venue else []:
        if (venue.slug, day, headliner.split("~")[0]) == (m["from"], m["date"], headliner_key(m["artist"])):
            return next((v for v in venues if v.slug == m["to"]), venue)
    return venue


def town(city: Optional[str]) -> str:
    """'Provo, UT' -> 'provo'"""
    return re.sub(r",?\s*\b(ut|utah)\.?$", "", (clean(city) or "").lower()).strip()


def region_of(city: Optional[str]) -> Optional[str]:
    name = town(city)
    return next((r for r, cities in settings.REGIONS.items() if name in cities), None)


# Ticket sites file Park City shows under Salt Lake City, so those two are matched together
_NEAR_SLC = {"salt_lake", "park_city", None}


def _in_reach(venue: Venue, region: Optional[str]) -> bool:
    """Whether a show in `region` could be at this venue."""
    if region is None:
        return True
    return region_of(venue.city) in (_NEAR_SLC if region in _NEAR_SLC else {region})


def match_venue(name: Optional[str], venues: Iterable[Venue] | None = None,
                city: Optional[str] = None) -> Optional[Venue]:
    if not name:
        return None
    region = region_of(city)
    venues = [v for v in (venues or load_venues()) if _in_reach(v, region)]
    key = _venue_key(name)
    for v in venues:
        if key in v.keys:
            return v
    # Loose match: "The Grand at The Complex SLC - Complex" contains a known alias.
    # A bare town ("Park City") matches nothing, and a word that only matches an alias once
    # the town is dropped ("Library" in "Park City Library") belongs to another town's venue.
    if key in _CITY_KEYS:
        return None
    best, best_score = None, 0.0
    for v in venues:
        # With no city given, "Outlaw Country Night" isn't enough to place a show in Ogden
        if region is None and region_of(v.city) not in _NEAR_SLC and _venue_key(v.city) not in key:
            continue
        for k in v.keys:
            if key in k and any(c + key in k or key + c in k for c in _CITY_KEYS):
                continue
            if len(k) >= 6 and (k in key or key in k):
                score = len(k) / max(len(key), 1)
                if score > best_score:
                    best, best_score = v, score
    return best


def in_coverage_area(city: Optional[str]) -> bool:
    """True for cities the calendar covers: Salt Lake County, Park City, Utah County and Ogden."""
    if not city:
        return True  # unknown city: keep, venue matching and review will sort it out
    return town(city) in settings.COVERED_CITIES


# ---------------------------------------------------------------------------
# Final pass
# ---------------------------------------------------------------------------
# Ticket sites list passes, gift cards and parking next to real shows
TICKET_PRODUCT = re.compile(r"\b(gift cards?|gift certificates?|season pass|season tickets?|waitlist|premium seating|owl bar live music)\b", re.I)
_NOT_A_SHOW = re.compile(
    r"\b(golden ticket|gift cards?|gift certificates?|season pass|season tickets?|waitlist|premium seating|annual pass|membership|parking|"
    # Placeholders: a schedule entry with no performer, a night the venue is shut
    r"owl bar live music|closed(?=\s*/|\s+for\b|\s+until\b)|"
    r"(all ages|21\+|vip) pass|merch(andise)? only|presale registration|"
    # Ticket sellers such as 24tix also sell sports nights
    r"(pro )?wrestling|boxing|mma|ufc|roller derby|basketball|football|volleyball|hockey|rodeo|"
    r"monster trucks?)\b", re.I)


# Misspellings a source repeats in a band name, corrected before anything is stored
TITLE_FIXES = {
    "Marmalde Chill": "Marmalade Chill",
    "Haxy Honey": "Hazy Honey",
}


def fix_titles(text: str) -> str:
    for wrong, right in TITLE_FIXES.items():
        text = re.sub(rf"\b{re.escape(wrong)}\b", right, text, flags=re.I)
    return text


# Ticketmaster and Live Nation sell tickets. A page that links there without giving a price can still be
# read as free, so "free" from a scraped source is taken as "price unknown" on these links.
# crm.heatslc.com is Heat and the Boilerroom's own ticket shop
_PAID_SELLER = re.compile(r"^https?://(?:(?:[\w-]+\.)*(?:ticketmaster|livenation)|crm\.heatslc)\.com(?:[/?#]|$)", re.I)
# People say so when their show is free, and an admin checks these before they're listed
_SAID_BY_PEOPLE = {"submission", "email"}


def false_free(ticket_url: Optional[str], price_min, is_free, sources: Iterable[str]) -> bool:
    """Whether a listing is called free but its tickets are sold by a paid seller."""
    says_free = bool(is_free) or (price_min is not None and float(price_min) == 0)
    return says_free and bool(_PAID_SELLER.match(ticket_url or "")) and not _SAID_BY_PEOPLE & set(sources or [])


def start_after_doors(starts_at: datetime, doors_at: Optional[datetime]) -> Optional[datetime]:
    """The door time, when a listing gives a start up to six hours before its doors open. No show
    starts before its doors, so the door time is the earliest it can be. None when nothing is wrong."""
    if doors_at and timedelta(0) < doors_at - starts_at <= timedelta(hours=6):
        return doors_at
    return None


def resolve(show: Show, venues: Iterable[Venue] | None = None) -> Optional[Show]:
    """Clean a show, attach its venue, fill genres and fingerprint. Returns None to drop it."""
    show.title = fix_titles(clean(show.title) or "")
    show.artists = [fix_titles(a) for a in (show.artists or [])]
    show.venue_name = clean(show.venue_name) or ""
    if not show.title or not show.starts_at or _NOT_A_SHOW.search(show.title):
        return None
    if not show.artists:
        show.artists = bill_from_description(show.title, show.description) or split_artists(show.title)
    show.artists = [a for a in (clean(x) for x in show.artists) if a][:12]

    venues = list(venues or load_venues())
    venue = moved_to(match_venue(show.venue_name, venues, show.city), show.starts_at.date().isoformat(),
                     headliner_key(show.title, show.artists), venues)
    if venue:
        show.venue_id = venue.id
        show.venue_slug = venue.slug
        show.venue_name = venue.name
        show.city = venue.city
        if not show.age_restriction and venue.age_policy in ("all_ages", "21_plus"):
            show.age_restriction = venue.age_policy
    elif not in_coverage_area(show.city):
        return None
    else:
        # A listed venue's namesake in another town keeps its town, so the two stay apart on the site
        namesake = match_venue(show.venue_name, venues)
        if namesake and show.city and _venue_key(show.venue_name) in namesake.keys:
            show.venue_name = f"{show.venue_name} ({show.city})"

    if not show.genres:
        show.genres = map_genres(show.raw_genres)
    if show.genres:
        show.genre_from = "source"
    # With none from the source, enrich.fill_genres tries the artist, then the venue's default

    doors = start_after_doors(show.starts_at, show.doors_at)
    if doors:
        show.starts_at, show.doors_at = doors, None
    if false_free(show.ticket_url, show.price_min, show.is_free, [show.source]):
        show.is_free = False
        show.price_min = show.price_min or None
    if show.price_min == 0 and not show.price_max:
        show.is_free = True

    venue_part = show.venue_slug or slugify(show.venue_name)[:40] or "unknown-venue"
    show.fingerprint = f"{venue_part}|{show.starts_at.date().isoformat()}|{headliner_key(show.title, show.artists)}"
    return show

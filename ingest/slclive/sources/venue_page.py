"""Scrape one venue's calendar page with the 'auto' strategy:
JSON-LD first, then an iCal feed, then the AI page reader as a fallback."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Callable, Optional
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from .. import ai_extract, fetch, music_filter, render
from ..models import Show
from ..normalize import TZ, Venue, is_midnight
from . import ics, jsonld, ticketsauce
from .venue_parsers import PARSERS, recurring


@dataclass
class PageResult:
    shows: list[Show] = field(default_factory=list)
    method: str = ""
    content_hash: Optional[str] = None
    skipped_unchanged: bool = False


def page_text(html: str, base_url: str) -> str:
    """Readable text with link targets kept, so the AI reader can pick up ticket URLs."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "iframe", "header", "footer", "nav", "form"]):
        t.decompose()
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        if re.search(r"ticket|event|show|buy|tix|dice\.fm|etix|seetickets|eventbrite", href, re.I):
            a.append(f" [{href}]")
    text = soup.get_text("\n")
    text = re.sub(r"\n\s*\n+", "\n", text)
    return re.sub(r"[ \t]+", " ", text).strip()


# Ticket sites whose event pages carry structured event data and allow crawling.
# Venue calendars link to these, so the scraper follows the links and reads each event page.
# (AXS sits behind a bot challenge and Eventlive has no structured data, so they're not listed.)
FOLLOW_LINKS = [
    (re.compile(r"^https?://(?:www\.)?24tix\.com/events?/([A-Za-z0-9]+)"), "https://www.24tix.com/event/{}"),
]
MAX_FOLLOWED_PER_VENUE = 80
_followed: dict[str, list[Show]] = {}   # event pages already read this run, shared across venues


# Schedule images: some bars post the month's lineup only as a poster image.
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_IMAGE_CANDIDATES = 12
MAX_SCHEDULE_IMAGES = 4
MIN_IMAGE_BYTES = 25_000          # logos and icons are smaller than a readable poster
MAX_LINEUP_DAYS = 120             # further out means a past date was read as next year's
LINEUP_RULES = b"lineup-4"        # change to have unchanged posters read again under new rules
MAX_IMAGE_BYTES = 4_500_000       # the AI reader's per-image limit is 5 MB
_SKIP_IMAGE = re.compile(r"logo|icon|favicon|sprite|avatar|\.svg|\.ico", re.I)


_WIX_FILL = re.compile(r"(static\.wixstatic\.com/media/[^/]+/v1/fill/)w_(\d+),h_(\d+),[^/]*/")


_SCHEDULE_NAME = re.compile(r"schedule|calendar|line-?_?up", re.I)


def readable_image(url: str) -> str:
    """Wix pages show a small, sometimes blurred copy of a picture in a format the AI reader can't take
    (AVIF). Ask for the same picture large enough to read, in its own format."""
    def bigger(m: re.Match) -> str:
        w, h = int(m.group(2)), int(m.group(3))
        k = max(1.0, 1500 / max(w, h, 1))
        return f"{m.group(1)}w_{round(w * k)},h_{round(h * k)},al_c,q_90/"
    return _WIX_FILL.sub(bigger, url)


def image_urls(html: str, base_url: str) -> list[str]:
    """Content image addresses on a page, largest srcset candidate first choice."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["header", "footer", "nav"]):
        t.decompose()
    found: list[str] = []
    for img in soup.find_all("img"):
        src = None
        srcset = img.get("srcset") or img.get("data-srcset")
        if srcset:
            # Addresses can hold commas themselves (Wix), so candidates end at their size ("2x", "800w")
            sized = re.findall(r"(\S+)\s+[\d.]+[wx]\s*(?:,|$)", srcset)
            src = sized[-1] if sized else srcset.strip().split(" ")[0]
        src = src or img.get("data-src") or img.get("src")
        if not src or src.startswith("data:") or _SKIP_IMAGE.search(src) or _SKIP_IMAGE.search(img.get("alt") or ""):
            continue
        url = readable_image(urljoin(base_url, src))
        if url not in found:
            found.append(url)
    return found[:MAX_IMAGE_CANDIDATES]


def schedule_images(html: str, base_url: str) -> list[tuple[str, bytes]]:
    """Download a page's larger images so the AI reader can read lineup posters."""
    images: list[tuple[str, bytes]] = []
    urls = image_urls(html, base_url)
    # A picture named as the schedule is the poster; food and room photos beside it only distract the reader
    urls = [u for u in urls if _SCHEDULE_NAME.search(unquote(u.rsplit("/", 1)[-1]))] or urls
    for url in urls:
        try:
            r = fetch.get(url)
        except Exception:
            continue  # one broken image shouldn't sink the venue
        media_type = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if media_type in IMAGE_TYPES and MIN_IMAGE_BYTES <= len(r.content) <= MAX_IMAGE_BYTES:
            images.append((media_type, r.content))
    images.sort(key=lambda im: len(im[1]), reverse=True)
    return images[:MAX_SCHEDULE_IMAGES]


def event_links(html: str, base_url: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    found: list[str] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        for pattern, canonical in FOLLOW_LINKS:
            m = pattern.match(href)
            if m:
                url = canonical.format(m.group(1))
                if url not in found:
                    found.append(url)
    return found[:MAX_FOLLOWED_PER_VENUE]


def follow(links: list[str], source: str) -> list[Show]:
    shows: list[Show] = []
    for url in links:
        if url not in _followed:
            try:
                _followed[url] = jsonld.parse(fetch.get(url).text, url, source=source)
            except Exception:
                _followed[url] = []  # one dead ticket link shouldn't sink the venue
        shows.extend(replace(s, source=source) for s in _followed[url])
    return shows


_MUSIC_AT = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*pm\s*(?:-|\u2013|to|til)\s*close\W{0,5}live music"
                       r"|live music\b[^.!]{0,40}?\b(?:at|from|starts?)\s+(\d{1,2})(?::(\d{2}))?\s*pm", re.I)


def fill_start(show: Show, usual: str) -> None:
    """Give a show whose event has no start time the time its description states for the music, or the
    venue's usual one."""
    if not is_midnight(show.starts_at):
        return
    hour, minute = (int(n) for n in usual.split(":"))
    m = _MUSIC_AT.search(show.description or "")
    if m:
        hour, minute = int(m.group(1) or m.group(3)) % 12 + 12, int(m.group(2) or m.group(4) or 0)
    show.starts_at = show.starts_at.astimezone(TZ).replace(hour=hour, minute=minute)


MAX_NIGHTS = 4      # a longer date range is a series or a mistake, not a band's run


def each_night(shows: list[Show]) -> list[Show]:
    """List every night of a run entered as one all-day event ("January 1 - 2")."""
    listed = {(s.title.lower(), s.starts_at.date()) for s in shows}
    out = []
    for s in shows:
        out.append(s)
        if not s.ends_at or not is_midnight(s.starts_at):
            continue
        # An all-day event ends at 23:59:59, or at midnight as the next day begins
        extra = ((s.ends_at - timedelta(seconds=1)).date() - s.starts_at.date()).days
        for n in range(1, extra + 1 if extra < MAX_NIGHTS else 1):
            night = s.starts_at + timedelta(days=n)
            if (s.title.lower(), night.date()) not in listed:
                out.append(replace(s, starts_at=night, artists=list(s.artists)))
    return out


def scrape(venue: Venue, previous_hash: Callable[[str], Optional[str]]) -> PageResult:
    result = _scrape(venue, previous_hash)
    if venue.music_starts:
        result.shows = each_night(result.shows)
        for show in result.shows:
            fill_start(show, venue.music_starts)
    if venue.music_only:
        result.shows = music_filter.apply(result.shows, lineup="schedule images" in result.method)
    if venue.review_unclear:
        result.shows = music_filter.hold_unclear(result.shows)
    return result


def _scrape(venue: Venue, previous_hash: Callable[[str], Optional[str]]) -> PageResult:
    result = PageResult()
    source = f"venue:{venue.slug}"
    if venue.recurring and not venue.calendar_urls:
        result.shows = recurring(venue.recurring, venue.name, source)
        result.method = "weekly schedule"
        return result
    if venue.ticketsauce_partner:
        result.shows = ticketsauce.fetch_shows(venue.ticketsauce_partner, venue.name, source)
        result.method = "ticketsauce"
        if result.shows or not venue.calendar_urls:
            return result
    texts = []
    images: list[tuple[str, bytes]] = []
    for url in venue.calendar_urls:
        html = render.get_html(url) if venue.strategy == "render" else fetch.get(url).text
        parser = PARSERS.get(venue.parser or "")
        if parser:
            found = parser(html, url, venue.name, source)
            if found:
                result.shows.extend(found)
                result.method = f"parser:{venue.parser}"
                continue
        found = [] if venue.skip_event_data else jsonld.parse(html, url, source=source, default_venue=venue.name)
        # A venue page sometimes lists shows at sister venues; keep them, normalize sorts it out
        if found:
            result.shows.extend(found)
            result.method = "rendered jsonld" if venue.strategy == "render" else "jsonld"
            continue
        links = event_links(html, url)
        followed = follow(links, source) if links else []
        if followed:
            result.shows.extend(followed)
            result.method = f"ticket links ({len(links)} pages)"
        else:
            texts.append((url, page_text(html, url)))
            if venue.schedule_images:
                images.extend(schedule_images(html, url))

    if not result.shows and venue.ics_url:
        result.shows = ics.parse(fetch.get(venue.ics_url).text, source=source, default_venue=venue.name)
        result.method = "ics"

    if not result.shows and texts:
        combined = "\n\n".join(f"Page: {u}\n{t}" for u, t in texts)
        digest = hashlib.sha256(combined.encode())
        if images:
            digest.update(LINEUP_RULES)
        for _, data in images:
            digest.update(data)
        result.content_hash = digest.hexdigest()[:16]
        if previous_hash(source) == result.content_hash:
            result.skipped_unchanged = True
            result.method = "ai (page unchanged, skipped)"
            return result
        if not ai_extract.available():
            raise RuntimeError("No structured event data on page; set ANTHROPIC_API_KEY to enable the AI page reader")
        context = f"This is the events page for {venue.name} in {venue.city or 'Salt Lake County'}, Utah."
        if images:
            context += (" The attached images are from the page; read any lineup or schedule poster in them"
                        " for dated shows. For a month's lineup, use the year that puts that month closest to today,"
                        " and record every date on it, including ones already past; past dates are removed later."
                        " Go through the poster line by line. A line that gives only a date, a name and a time is a live"
                        " band or DJ: record every such line, and each act as its own show when a line lists two."
                        " Leave out karaoke, trivia, opening hours and closings.")
        for _ in range(2 if images else 1):   # an empty poster read is tried once more
            shows = ai_extract.extract(combined, source=source, default_venue=venue.name,
                                       context=context, images=images or None)
            if shows:
                break
        if images:
            now = datetime.now(TZ)
            first, last = now.replace(hour=0, minute=0, second=0), now + timedelta(days=MAX_LINEUP_DAYS)
            shows = [replace(s, flyer_index=0) for s in shows if first <= s.starts_at <= last]
            if not shows:
                result.content_hash = None    # nothing found: read it again next run, not "unchanged"
        result.shows = shows
        result.method = f"ai ({len(images)} schedule images)" if images else "ai"
    return result

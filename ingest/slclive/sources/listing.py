"""A local publication's what's-on page covering many venues, read by the AI page reader.

Set up as a feed with `reader: page` in venues.yaml. Used where most rooms post no calendar of
their own (Ogden's bars). Like the other shared calendars, shows at venues not on the list wait
for review. The page covers about a week, so anything dated further out is a past date misread."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Callable, Optional

from .. import ai_extract, fetch, music_filter
from ..models import Show
from ..normalize import TZ
from .venue_page import PageResult, page_text

MAX_DAYS_AHEAD = 14
CHUNK_CHARS = 5_000     # a busy week in one read would run past the reader's reply limit
_DAY = re.compile(r"^\W*(?:mon|tues|wednes|thurs|fri|satur|sun)day\b[^\n]*\d", re.I | re.M)


def by_day(text: str) -> list[str]:
    """The page in pieces that each start at a day heading, so every listing keeps its date."""
    starts = [m.start() for m in _DAY.finditer(text)]
    if not starts:
        return [text]
    days = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    chunks = [days[0]]
    for day in days[1:]:
        if len(chunks[-1]) + len(day) <= CHUNK_CHARS:
            chunks[-1] += day
        else:
            chunks.append(day)
    return chunks


def read(feed: dict, source: str, previous_hash: Callable[[str], Optional[str]],
         now: Optional[datetime] = None) -> PageResult:
    url, city = feed["url"], feed["city"]
    text = page_text(fetch.get(url).text, url)
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
    if previous_hash(source) == digest:
        return PageResult(method="ai (page unchanged, skipped)", content_hash=digest, skipped_unchanged=True)
    if not ai_extract.available():
        raise RuntimeError("Set ANTHROPIC_API_KEY to read this page")
    today = (now or datetime.now(TZ)).replace(hour=0, minute=0, second=0, microsecond=0)
    context = (f"This is part of a weekly list of things to do in {city}, Utah. Each listing names its own venue. "
               f"Give the city only when the listing prints one other than {city}. A date shortly before today "
               "has passed: leave it out, don't move it to next year.")
    shows: list[Show] = []
    for chunk in by_day(text):
        for show in ai_extract.extract(chunk, source=source, context=context):
            if not today <= show.starts_at <= today + timedelta(days=MAX_DAYS_AHEAD):
                continue
            if music_filter.classify(show) == "not_music":
                continue
            show.city = show.city or city
            show.source_url = url
            shows.append(show)
    # Nothing found: read it again next run rather than calling it unchanged
    return PageResult(shows=shows, method="ai", content_hash=digest if shows else None)

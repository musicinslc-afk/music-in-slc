"""Fill in genres for shows whose source didn't give any: the artist's Last.fm tags first, then the
venue's default."""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Optional

from . import fetch, settings
from .genres import map_genres
from .models import Show
from .normalize import Venue

API = "https://ws.audioscrobbler.com/2.0/"
# Lookups are spaced two seconds apart, so a full batch takes about 20 minutes
MAX_LOOKUPS_PER_RUN = 600
_lookups = 0

# Event names that stand where a band name would; looking them up returns some unrelated artist's tags
_NOT_AN_ARTIST = re.compile(r"\b(open (mic|jam)|(blues|jazz) jam|karaoke|showcase|trivia)\b", re.I)


@lru_cache(maxsize=4096)
def artist_tags(artist: str) -> tuple[str, ...]:
    global _lookups
    if not settings.LASTFM_API_KEY or _lookups >= MAX_LOOKUPS_PER_RUN:
        return ()
    _lookups += 1
    try:
        data = fetch.get(API, check_robots=False, params={
            "method": "artist.gettoptags", "artist": artist, "api_key": settings.LASTFM_API_KEY,
            "format": "json", "autocorrect": 1,
        }).json()
    except Exception:
        return ()
    tags = data.get("toptags", {}).get("tag", [])
    # Keep tags with real weight; low counts are noise
    return tuple(t["name"] for t in tags if int(t.get("count", 0)) >= 10)[:10]


def fill_genres(show: Show, venue: Optional[Venue] = None, lookup: bool = True) -> None:
    """`lookup` is off for shows whose stored genres are already better than a venue default."""
    if show.genres:
        return
    if lookup:
        for artist in show.artists[:2]:
            if _NOT_AN_ARTIST.search(artist):
                continue
            tags = artist_tags(artist)
            genres = map_genres(list(tags))
            if genres:
                show.raw_genres = list(dict.fromkeys([*show.raw_genres, *tags]))
                show.genres, show.genre_from = genres, "artist"
                return
    if venue and venue.default_genres:
        show.genres, show.genre_from = list(venue.default_genres), "venue"

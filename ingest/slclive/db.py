"""Supabase access over its REST API (PostgREST) using the service-role key.
Merges incoming shows with what is already stored so several sources reporting the
same show produce one listing."""
from __future__ import annotations

import hashlib
import re
import sys
import unicodedata
from datetime import datetime, timedelta
from typing import Iterable, Optional

import requests

from . import settings
from .genres import map_genres
from .links import KINDS, artist_key, clean_links
from .models import Show
from .normalize import TICKET_PRODUCT, TZ, Venue, bill_from_description, clean, false_free, headliner_key, is_midnight, load_venues, match_venue, moved_to, similar, start_after_doors, unescape

FUZZY_THRESHOLD = 0.82
# Two listings at one venue on one night are the same show when their names agree (or share a
# performer) and they start within this many minutes of each other. Sellers order the bill
# differently (an orchestra first on one, the soloist first on another), so the first-listed
# performer alone can't decide it.
SAME_SHOW_MINUTES = 90
COPIED_SHOW_MINUTES = 180


# "New Year's Eve with Dillon Francis" is read as two acts; the holiday isn't one
_HOLIDAYS = {"newyearseve", "newyearsevecelebration", "newyearseveparty", "newyears", "nye", "nyeparty"}


def _keys(row: dict) -> set[str]:
    return {k for k in (artist_key(a) for a in (row.get("artists") or [])) if len(k) >= 4 and k not in _HOLIDAYS}


def _shared_acts(ka: set[str], kb: set[str]) -> int:
    """Performers on both bills. Once one name matches exactly, a near-identical spelling of another
    counts too ("DJ Mr White & Jamal" and "DJ Mr White & Jaimal", "mrgizmoe" and "Gizmoe")."""
    shared = ka & kb
    if not shared:
        return 0
    return len(shared) + sum(any(len(a) >= 5 and len(b) >= 5 and similar(a, b) >= 0.85 for b in kb - shared)
                             for a in ka - shared)


def _close(a: str, b: str) -> bool:
    if not a or not b or "show" in (a, b):
        return False
    if a == b:
        return True   # short names ("SAP", "MGK") are still the same name
    if len(a) < 4 or len(b) < 4:
        return False
    short, long_ = sorted((a, b), key=len)
    return similar(a, b) >= FUZZY_THRESHOLD or (len(short) >= 5 and short in long_)


def _minutes_apart(a, b) -> float:
    try:
        ta = a if isinstance(a, datetime) else datetime.fromisoformat(str(a))
        tb = b if isinstance(b, datetime) else datetime.fromisoformat(str(b))
        return abs((ta - tb).total_seconds()) / 60
    except (TypeError, ValueError):
        return 0.0


def _title_key(row: dict) -> str:
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"^the\s+", "", (row.get("title") or "").lower()))[:60]


_NAME_FILLER = {"a", "an", "the", "and", "of", "at", "in", "with", "for", "live"}


def _same_named_event(a: Optional[str], b: Optional[str]) -> bool:
    """"Holidaze: Music & Comedy" and "Holidaze: A Holiday Comedy & Music Showcase": the same name
    before the colon, and one description's words (two or more) all found in the other's."""
    (lead_a, _, rest_a), (lead_b, _, rest_b) = (a or "").partition(":"), (b or "").partition(":")
    lead = _title_key({"title": lead_a})
    if len(lead) < 5 or lead != _title_key({"title": lead_b}):
        return False
    wa, wb = ({w for w in re.findall(r"[a-z0-9]+", r.lower())} - _NAME_FILLER for r in (rest_a, rest_b))
    small, large = sorted((wa, wb), key=len)
    return len(small) >= 2 and small <= large


# "Hurtado Album Release" and "CAMO Live @ Kilby Court" are billed under the band's name plus the occasion
_OCCASION = re.compile(r"\s+(?:(?:album|ep|lp|single|record|cd|vinyl|tape)\s+release\b.*|release\s+(?:show|party)\b.*"
                       r"|live\s*(?:@|at)\s*.+)$", re.I)
_ACT_SPLIT = re.compile(r"\s*[,/+]\s*|\s+(?:and|&|w/|with|feat\.?|ft\.?|featuring|plus)\s+", re.I)
# Words that describe a night rather than name an act
_GENERIC = {"music", "live music", "friends", "special guests", "guests", "more", "jazz", "blues", "rock", "roll", "bass",
            "drum", "folk", "country", "soul", "funk", "punk", "metal", "comedy", "karaoke", "open mic", "dinner",
            "drinks", "dancing", "food", "poetry", "bluegrass", "acoustic", "local bands", "dj", "djs"}
# Pages that sell or describe one event. A venue's calendar page or home page proves nothing.
_EVENT_PAGE = re.compile(r"^(?:24tix\.com/events/|ma\.to/event/|ticketmaster\.com/(?:.+/)?event/|eventbrite\.com/e/"
                         r"|thestateroompresents\.com/state-room-presents/)[^/]+$", re.I)


def _words(text: Optional[str]) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", re.sub(r"['\u2019]", "", text)))


def _event_pages(row: dict) -> set[str]:
    urls = (re.sub(r"^https?://(?:www\.)?|[?#].*$", "", u).rstrip("/") for u in (row.get("ticket_url"), row.get("source_url")) if u)
    return {u.lower() for u in urls if _EVENT_PAGE.match(u)}


def _acts(row: dict) -> set[str]:
    """Every act named in the title and artist list, with joined names split and the occasion removed."""
    names = set()
    for text in [row.get("title") or "", *(row.get("artists") or []),
                 *bill_from_description(row.get("title"), row.get("description"))]:
        for part in _ACT_SPLIT.split(_OCCASION.sub("", text)):
            name = re.sub(r"^the ", "", _words(part))
            if len(name) >= 4 and name not in _GENERIC:
                names.add(name)
    return names


def _names_every_act(a: dict, b: dict) -> bool:
    """Whether one listing names two or more acts and the other mentions all of them, in its title,
    artists or description. Catches a bill sold under one name and posted elsewhere under another."""
    for x, y in ((a, b), (b, a)):
        acts = _acts(x)
        text = f" {_words(' , '.join([y.get('title') or '', *(y.get('artists') or []), y.get('description') or '']))} "
        if len(acts) >= 2 and all(f" {n} " in text for n in acts):
            return True
    return False


def _untimed(row: dict) -> bool:
    """Its source gave no start time: stored at midnight, or read just now with only a date."""
    if row.get("time_guessed"):
        return True
    at = row.get("starts_at")
    try:
        return is_midnight(at if isinstance(at, datetime) else datetime.fromisoformat(str(at)))
    except (TypeError, ValueError):
        return False


# What's-on sites that copy other people's listings, often with the door time or an early guess
_COPIES = {"mato", "krcl", "seatgeek"}


def _only_copied(row: dict) -> bool:
    return bool(row.get("sources")) and set(row["sources"]) <= _COPIES


def _copied_listing(a: dict, b: dict) -> bool:
    """A what's-on site's copy of a show the seller lists itself: the same name, up to three hours off."""
    if not (a.get("sources") and b.get("sources")) or _only_copied(a) == _only_copied(b):
        return False
    if _minutes_apart(a.get("starts_at"), b.get("starts_at")) > COPIED_SHOW_MINUTES:
        return False
    name_a, name_b = (_words(r.get("title")).replace("new years eve", "nye") for r in (a, b))
    return len(name_a) >= 8 and name_a == name_b


def _at_usual_time(row: dict) -> bool:
    """Whether a stored listing starts at 7pm, the time parse_dt() fills in when a source gives only a date."""
    try:
        at = datetime.fromisoformat(str(row.get("starts_at"))).astimezone(TZ)
    except ValueError:
        return False
    return (at.hour, at.minute) == (19, 0)


def same_show(a: dict, b: dict) -> bool:
    """Whether two rows with the same venue and night describe one show."""
    if _copied_listing(a, b):
        return True
    if _untimed(a) == _untimed(b) and _minutes_apart(a.get("starts_at"), b.get("starts_at")) > SAME_SHOW_MINUTES:
        return False
    head_a = (a.get("fingerprint") or "||").split("|", 2)[2].split("~")[0]
    head_b = (b.get("fingerprint") or "||").split("|", 2)[2].split("~")[0]
    title_a, title_b = _title_key(a), _title_key(b)
    if _close(title_a, title_b) or _same_named_event(a.get("title"), b.get("title")):
        return True
    if _event_pages(a) & _event_pages(b):
        return True     # one ticket page, retitled by the seller
    # "New Years Eve House Party IV" and "House Party IV - New Year's Eve": the same words in another order
    words_a, words_b = (sorted(_words(r.get("title")).split()) for r in (a, b))
    if len(words_a) >= 4 and words_a == words_b:
        return True
    lead_a, lead_b = (_words(_OCCASION.sub("", r.get("title") or "")) for r in (a, b))
    if (lead_a and lead_a == lead_b) or _names_every_act(a, b):
        return True
    # Two programs led by the same orchestra or host are different shows when their names differ
    named_apart = title_a not in (head_a, "") and title_b not in (head_b, "") and len(title_a) >= 4 and len(title_b) >= 4
    if not named_apart and _close(head_a, head_b):
        return True
    # Sharing one performer (a house orchestra, a resident DJ) isn't enough on its own
    ka, kb = _keys(a), _keys(b)
    shared = ka & kb
    return _shared_acts(ka, kb) >= 2 or (bool(shared) and shared == min(ka, kb, key=len))


# Sources that carry many people's posts, so one of them can list a show twice under two names
_MANY_POSTERS = {"mato", "krcl", "email", "submission"}


def _own_calendar(a: dict, b: dict) -> bool:
    """One venue or seller lists both itself, so it means two shows (two rooms, or an act after another)."""
    return bool((set(a.get("sources") or []) & set(b.get("sources") or [])) - _MANY_POSTERS)


def possible_duplicates(rows: Iterable[dict]) -> list[tuple[dict, dict]]:
    """Published pairs at one venue on one night, starting close together, that same_show() calls
    different. Judged on venue and time alone, never on names, so it can catch what the merge misses."""
    nights: dict[tuple, list[dict]] = {}
    for r in rows:
        if r.get("status") == "published" and _night(r.get("fingerprint") or ""):
            nights.setdefault(_night(r["fingerprint"]), []).append(r)
    return [(a, b) for _, group in sorted(nights.items(), key=lambda kv: kv[0].split("|")[1])
            for i, a in enumerate(group) for b in group[i + 1:]
            if (_untimed(a) or _untimed(b) or _minutes_apart(a.get("starts_at"), b.get("starts_at")) <= SAME_SHOW_MINUTES)
            and not _own_calendar(a, b) and not same_show(a, b)]


def _today(now: Optional[datetime] = None) -> datetime:
    """Midnight at the start of today in Salt Lake."""
    return (now or datetime.now(TZ)).astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)


def _night(fingerprint: str) -> str:
    parts = (fingerprint or "").split("|", 2)
    return "|".join(parts[:2]) if len(parts) == 3 else ""


def _truncated(text: Optional[str]) -> bool:
    return bool(text) and text.rstrip().endswith(("...", "\u2026"))


def is_venue_default(row: dict, venue: Optional[Venue]) -> bool:
    """Stored genres that came from the venue's default: they match one, and nothing a source or the
    artist said maps to a genre."""
    if not venue or map_genres(row.get("raw_genres")):
        return False
    defaults = [venue.default_genres, *venue.former_default_genres]
    return set(row.get("genres") or []) in [set(d) for d in defaults if d]


def replaces_default(show: Show, match: dict, venue: Optional[Venue]) -> bool:
    if not is_venue_default(match, venue) or set(show.genres) == set(match.get("genres") or []):
        return False
    if show.genre_from in ("source", "artist"):
        return True
    # A default that has since changed in venues.yaml is brought up to date
    return set(match.get("genres") or []) in [set(d) for d in venue.former_default_genres]


class DB:
    def __init__(self, url: str = settings.SUPABASE_URL, key: str = settings.SUPABASE_SERVICE_KEY,
                 dry_run: bool = settings.DRY_RUN):
        self.dry_run = dry_run or not (url and key)
        self.base = f"{url}/rest/v1"
        self.s = requests.Session()
        self.s.headers.update({
            "apikey": key, "Authorization": f"Bearer {key}",
            "Content-Type": "application/json", "Prefer": "return=representation",
        })
        self._existing: Optional[dict[str, dict]] = None
        self._artists: Optional[dict[str, dict]] = None
        self._guessed: set[tuple] = set()           # event pages read just now that give a date and no time
        self._page_times: dict[tuple, set] = {}      # every start each event page gives in this read
        self.url = url
        self.stats = {"inserted": 0, "updated": 0}

    # -- low level ---------------------------------------------------------
    def _get(self, table: str, params: dict) -> list[dict]:
        if self.dry_run:
            return []
        r = self.s.get(f"{self.base}/{table}", params=params, timeout=60)
        r.raise_for_status()
        return r.json()

    def _post(self, table: str, rows, params: dict | None = None, prefer: str | None = None) -> list[dict]:
        if self.dry_run:
            return rows if isinstance(rows, list) else [rows]
        headers = {"Prefer": prefer} if prefer else {}
        r = self.s.post(f"{self.base}/{table}", json=rows, params=params or {}, headers=headers, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"{table} insert failed: {r.status_code} {r.text[:300]}")
        return r.json() if r.text else []

    def _patch(self, table: str, match: dict, values: dict) -> None:
        if self.dry_run:
            return
        r = self.s.patch(f"{self.base}/{table}", params={k: f"eq.{v}" for k, v in match.items()},
                         json=values, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"{table} update failed: {r.status_code} {r.text[:300]}")

    def _patch_where(self, table: str, filters: dict, values: dict) -> None:
        """Like _patch, with the PostgREST filters written out."""
        if self.dry_run:
            return
        r = self.s.patch(f"{self.base}/{table}", params=filters, json=values, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"{table} update failed: {r.status_code} {r.text[:300]}")

    # -- venues ------------------------------------------------------------
    def sync_venues(self, venues: Iterable[Venue]) -> None:
        venues = list(venues)
        rows = self._post("venues", [v.to_row() for v in venues], params={"on_conflict": "slug"},
                          prefer="resolution=merge-duplicates,return=representation")
        ids = {r["slug"]: r.get("id") for r in rows}
        for v in venues:
            v.id = ids.get(v.slug)

    # -- source health -----------------------------------------------------
    def last_hash(self, source: str) -> Optional[str]:
        rows = self._get("source_runs", {"source": f"eq.{source}", "ok": "eq.true",
                                          "content_hash": "not.is.null", "order": "ran_at.desc", "limit": 1,
                                          "select": "content_hash"})
        return rows[0]["content_hash"] if rows else None

    def read_within(self, source: str, hours: Optional[int]) -> bool:
        """Whether this source was tried, successfully or not, in the last `hours`."""
        if not hours:
            return False
        since = datetime.now(TZ) - timedelta(hours=hours)
        return bool(self._get("source_runs", {"source": f"eq.{source}", "select": "ran_at", "limit": 1,
                                              "ran_at": f"gte.{since.isoformat(timespec='seconds')}"}))

    def confirm_unchanged(self, source: str, content_hash: str) -> None:
        """An unchanged page still lists what it listed when it was last read, so those shows count as
        seen again. Shows the last read didn't include keep their older date."""
        if self.dry_run:
            return
        # The run that actually read this version of the page (skipped runs record nothing found)
        read = self._get("source_runs", {"source": f"eq.{source}", "ok": "eq.true", "found": "gt.0",
                                         "content_hash": f"eq.{content_hash}",
                                         "order": "ran_at.desc", "limit": 1, "select": "ran_at"})
        if not read:
            return
        since = datetime.fromisoformat(read[0]["ran_at"].replace("Z", "+00:00")) - timedelta(hours=1)
        now = datetime.now(TZ)
        self._patch_where("events", {
            "sources": f'cs.{{"{source}"}}', "last_seen_at": f"gte.{since.isoformat(timespec='seconds')}",
            "starts_at": f"gt.{now.isoformat(timespec='seconds')}",
        }, {"last_seen_at": now.isoformat(timespec="seconds")})

    def open_report_count(self) -> int:
        try:
            return len(self._get("show_reports", {"select": "id", "status": "eq.open", "limit": 1000}))
        except Exception:
            return 0    # reports table not set up yet

    def open_person_report_count(self) -> int:
        try:
            return len(self._get("person_reports", {"select": "id", "status": "eq.open", "limit": 1000}))
        except Exception:
            return 0    # migration 014 hasn't run yet

    def log_run(self, source: str, ok: bool, found: int = 0, inserted: int = 0, updated: int = 0,
                error: str | None = None, content_hash: str | None = None) -> None:
        self._post("source_runs", {"source": source, "ok": ok, "found": found, "inserted": inserted,
                                   "updated": updated, "error": (error or "")[:1000] or None,
                                   "content_hash": content_hash}, prefer="return=minimal")

    def latest_runs(self, limit: int = 600) -> list[dict]:
        """The most recent run of each source."""
        rows = self._get("source_runs", {"select": "source,ok,found,inserted,error,ran_at",
                                          "order": "ran_at.desc", "limit": limit})
        seen, out = set(), []
        for r in rows:
            if r["source"] not in seen:
                seen.add(r["source"])
                out.append(r)
        return out

    def upcoming_venue_dates(self, until: datetime) -> list[dict]:
        """venue_id and starts_at of every published show from now until `until`."""
        rows, offset = [], 0
        while True:
            page = self._get("events", {"select": "venue_id,starts_at", "status": "eq.published",
                                        "starts_at": f"gte.{datetime.now(TZ).isoformat(timespec='seconds')}",
                                        "and": f"(starts_at.lte.{until.isoformat(timespec='seconds')})",
                                        "limit": 1000, "offset": offset})
            rows += page
            if len(page) < 1000:
                return rows
            offset += 1000

    # -- emails ------------------------------------------------------------
    def email_processed(self, message_id: str) -> bool:
        return bool(self._get("processed_emails", {"message_id": f"eq.{message_id}", "select": "message_id"}))

    def mark_email(self, message_id: str, subject: str, sender: str, shows_found: int) -> None:
        self._post("processed_emails", {"message_id": message_id, "subject": subject[:300],
                                        "sender": sender[:200], "shows_found": shows_found},
                   params={"on_conflict": "message_id"}, prefer="resolution=ignore-duplicates,return=minimal")

    # -- events ------------------------------------------------------------
    def _load_existing(self) -> dict[str, dict]:
        if self._existing is None:
            since = (datetime.now(TZ) - timedelta(days=2)).isoformat()
            rows, offset = [], 0
            while True:
                page = self._get("events", {
                    "select": "id,fingerprint,title,artists,venue_name,starts_at,status,sources,genres,raw_genres,"
                              "price_min,price_max,ticket_url,image_url,image_kind,description,age_restriction,"
                              "doors_at,venue_id,city,is_free,artist_url,source_url",
                    # rejected rows are loaded too, so a show an admin hid is never re-added
                    "starts_at": f"gte.{since}",
                    "order": "starts_at.asc", "limit": 1000, "offset": offset,
                })
                rows += page
                if len(page) < 1000:
                    break
                offset += 1000
            self._existing = {r["fingerprint"]: r for r in rows}
        return self._existing

    def _find_match(self, show: Show) -> Optional[dict]:
        existing = self._load_existing()
        night = _night(show.fingerprint)
        incoming = {"fingerprint": show.fingerprint, "title": show.title, "artists": show.artists,
                    "starts_at": show.starts_at, "description": show.description,
                    "ticket_url": show.ticket_url, "source_url": show.source_url, "sources": [show.source],
                    "time_guessed": show.time_guessed}
        # A page with only a date says nothing about the time, so it confirms the listing already made
        # from it, preferring one whose time isn't the usual 7pm we fill in
        if show.time_guessed:
            rows = [r for fp, r in existing.items() if _night(fp) == night and _event_pages(incoming) & _event_pages(r)]
            if rows:
                self._guessed.update((show.source, night, p) for p in _event_pages(incoming))
                return min(rows, key=_at_usual_time)
        # The listing for this very page comes first, so a corrected time reaches it
        if show.time_confirmed:
            for fp, row in existing.items():
                if _night(fp) == night and _event_pages(incoming) & _event_pages(row):
                    return row
        moved = self._retimed(show, incoming, night)
        if moved:
            return moved
        same = existing.get(show.fingerprint)
        if same and same_show(incoming, {**same, "fingerprint": show.fingerprint}):
            return same
        for fp, row in existing.items():
            if _night(fp) == night and same_show(incoming, {**row, "fingerprint": fp}):
                return row
        if same and "~" not in show.fingerprint:
            # A different show led by the same performer that night: keep its own fingerprint
            show.fingerprint = f"{show.fingerprint}~{_title_key(incoming)[:24] or show.starts_at.strftime('%H%M')}"
            return self._find_match(show) if show.fingerprint in existing else None
        return None

    def note_pages(self, shows: Iterable[Show]) -> None:
        """Remember the times one source's complete read gives for each event page, before saving any."""
        for s in shows:
            for p in _event_pages({"ticket_url": s.ticket_url, "source_url": s.source_url}):
                self._page_times.setdefault((s.source, _night(s.fingerprint), p), set()).add(s.starts_at)

    def _retimed(self, show: Show, incoming: dict, night: str) -> Optional[dict]:
        """The listing this source alone made from this very event page, when the page now gives a time
        too far from the stored one to match: the show was moved, so its time is corrected rather than
        a second listing added. A page that gives two times that night holds two performances."""
        pages = _event_pages(incoming)
        if show.time_guessed or not pages or any(self._page_times.get((show.source, night, p)) != {show.starts_at} for p in pages):
            return None
        for fp, row in self._load_existing().items():
            if (_night(fp) == night and set(row.get("sources") or []) == {show.source} and pages & _event_pages(row)
                    and row.get("status") != "rejected"
                    and _minutes_apart(row.get("starts_at"), show.starts_at) > SAME_SHOW_MINUTES):
                show.time_confirmed = True
                return row
        return None

    def merge_duplicates(self, venues: Iterable[Venue] | None = None) -> int:
        """Fold together upcoming listings already stored twice for one show (left by sources
        that ordered the bill differently). The listing more sources confirm is kept, gains the
        other's details, sources and saved plans, and the other is removed. A listing an admin
        hid is never touched. Returns how many listings were removed."""
        if self.dry_run:
            return 0
        existing = self._load_existing()
        venues = list(venues or load_venues())
        nights: dict[str, list[dict]] = {}
        for fp, row in existing.items():
            if not row.get("id") or row.get("status") not in ("published", "pending", "cancelled"):
                continue
            # Listings saved before a venue alias was added carry the venue's other name, so the
            # night is keyed by the venue it matches today
            venue = match_venue(row.get("venue_name"), venues, row.get("city"))
            if fp.count("|") >= 2:
                venue = moved_to(venue, *fp.split("|")[1:3], venues)
            night = f"{venue.slug}|{fp.split('|')[1]}" if venue and fp.count("|") >= 2 else _night(fp)
            nights.setdefault(night, []).append({**row, "fingerprint": fp, "_canonical": venue.name if venue else None})
        removed = 0
        for rows in nights.values():
            rows.sort(key=lambda r: (r["_canonical"] not in (None, r.get("venue_name")),
                                     -len(r.get("sources") or []), r.get("status") != "published",
                                     # The seller's own listing over a what's-on site's copy of it
                                     set(r.get("sources") or []) <= _COPIES,
                                     not r.get("image_url"), r.get("starts_at") or ""))
            gone: set[str] = set()
            for i, keep in enumerate(rows):
                if keep["id"] in gone:
                    continue
                for dup in rows[i + 1:]:
                    if dup["id"] in gone:
                        continue
                    if self._guess_beside(keep, dup):
                        self._absorb(dup, keep)     # the time the source once gave stays
                        gone.add(keep["id"])
                        removed += 1
                        break
                    if not self._guess_beside(dup, keep) and not same_show(keep, dup):
                        continue
                    self._absorb(keep, dup)
                    gone.add(dup["id"])
                    removed += 1
        return removed

    def _guess_beside(self, row: dict, other: dict) -> bool:
        """Whether `row` is only our 7pm guess for a page that gives no time, next to a listing one
        source made from the same page when it did give one."""
        pages = _event_pages(row) & _event_pages(other)
        sources = row.get("sources") or []
        return (len(sources) == 1 and sources == other.get("sources") and _at_usual_time(row) and not _at_usual_time(other)
                and any((sources[0], _night(row["fingerprint"]), p) in self._guessed for p in pages))

    def _absorb(self, keep: dict, dup: dict) -> None:
        changes: dict = {}
        for k in ("price_min", "price_max", "ticket_url", "age_restriction", "doors_at", "venue_id",
                  "city", "artist_url", "genres"):
            if dup.get(k) not in (None, "", []) and keep.get(k) in (None, "", []):
                changes[k] = dup[k]
        if not _untimed(dup) and (_untimed(keep) or (
                _only_copied(keep) and dup.get("sources") and not _only_copied(dup))):
            changes["starts_at"] = dup["starts_at"]     # the seller knows its own start time
        if dup.get("description") and (not keep.get("description") or (
                _truncated(keep["description"]) and not _truncated(dup["description"]))):
            changes["description"] = dup["description"]
        if dup.get("image_url") and (not keep.get("image_url") or (
                dup.get("image_kind") == "flyer" and keep.get("image_kind") != "flyer")):
            changes["image_url"], changes["image_kind"] = dup["image_url"], dup.get("image_kind")
        if len(dup.get("artists") or []) > len(keep.get("artists") or []):
            changes["artists"] = dup["artists"]
        raw = sorted(set(keep.get("raw_genres") or []) | set(dup.get("raw_genres") or []))
        if raw != sorted(keep.get("raw_genres") or []):
            changes["raw_genres"] = raw
        sources = sorted(set(keep.get("sources") or []) | set(dup.get("sources") or []))
        if sources != sorted(keep.get("sources") or []):
            changes["sources"] = sources
        if keep.get("status") == "pending" and dup.get("status") == "published":
            changes["status"] = "published"
        if changes:
            self._patch("events", {"id": keep["id"]}, changes)
            keep.update(changes)
        # Saved Maybe and Going picks move to the listing that stays
        try:
            plans = self._get("rsvps", {"select": "user_id,status,updated_at", "event_id": f"eq.{dup['id']}"})
            if plans:
                self._post("rsvps", [{**p, "event_id": keep["id"]} for p in plans],
                           params={"on_conflict": "user_id,event_id"},
                           prefer="resolution=ignore-duplicates,return=minimal")
        except Exception:
            pass    # plans table not set up yet
        # The removed listing's page forwards to the one that stays, as do pages already forwarding to it
        try:
            self._patch("event_redirects", {"new_id": dup["id"]}, {"new_id": keep["id"]})
            self._post("event_redirects", {"old_id": dup["id"], "new_id": keep["id"]},
                       params={"on_conflict": "old_id"}, prefer="resolution=merge-duplicates,return=minimal")
        except Exception:
            pass    # migration 012 hasn't run yet
        r = self.s.delete(f"{self.base}/events", params={"id": f"eq.{dup['id']}"}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"events delete failed: {r.status_code} {r.text[:300]}")
        self._load_existing().pop(dup["fingerprint"], None)

    def retire_unseen(self, source: str, before: datetime) -> int:
        """Remove upcoming shows that only `source` ever reported and that its latest complete
        read no longer lists: taken off the calendar, or older duplicates of a listing the
        source now reports differently. Removed rather than hidden, so a show that comes back
        is listed again; shows an admin hid are never touched. Returns how many were removed."""
        if self.dry_run:
            return 0
        r = self.s.delete(f"{self.base}/events", params={
            "sources": f'cd.{{"{source}"}}', "status": "eq.published",
            "last_seen_at": f"lt.{before.isoformat(timespec='seconds')}",
            "starts_at": f"gt.{datetime.now(TZ).isoformat(timespec='seconds')}",
        }, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"events delete failed: {r.status_code} {r.text[:300]}")
        removed = r.json() if r.text else []
        existing = self._load_existing()
        for row in removed:
            existing.pop(row.get("fingerprint"), None)
        return len(removed)

    def delete_past_pending(self, now: Optional[datetime] = None) -> int:
        """Delete shows still waiting for review once their date is over in Salt Lake. A show stays
        in the queue through its own night. Published and rejected shows are never touched.
        Returns how many were deleted."""
        if self.dry_run:
            return 0
        r = self.s.delete(f"{self.base}/events", params={
            "status": "eq.pending", "starts_at": f"lt.{_today(now).isoformat()}",
        }, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"events delete failed: {r.status_code} {r.text[:300]}")
        removed = r.json() if r.text else []
        if self._existing is not None:
            for row in removed:
                self._existing.pop(row.get("fingerprint"), None)
        return len(removed)

    def clear_past_pending(self) -> None:
        """delete_past_pending for the scheduled jobs: reports the result, and a failure never stops the job."""
        try:
            n = self.delete_past_pending()
            if n:
                print(f"ok   review queue: {n} past show{'s' if n != 1 else ''} deleted", file=sys.stderr)
        except Exception as e:
            print(f"FAIL review queue cleanup: {type(e).__name__}: {e}", file=sys.stderr)

    def drop_misread_years(self, source: str, latest: datetime) -> int:
        """Remove listings only this lineup poster reported that are further out than a poster reaches:
        last month's dates once read as next year's. Returns how many were removed."""
        if self.dry_run:
            return 0
        r = self.s.delete(f"{self.base}/events", params={
            "sources": f'cd.{{"{source}"}}', "status": "eq.published",
            "starts_at": f"gt.{latest.isoformat(timespec='seconds')}",
        }, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"events delete failed: {r.status_code} {r.text[:300]}")
        removed = r.json() if r.text else []
        for row in removed:
            self._load_existing().pop(row.get("fingerprint"), None)
        return len(removed)

    def reject_sports(self) -> int:
        """Take games and matches off the calendar and out of the queue. Returns how many."""
        from .music_filter import is_sports
        cleared = 0
        for row in self._load_existing().values():
            if row.get("status") in ("published", "pending") and "id" in row and is_sports(row.get("title")):
                self._patch("events", {"id": row["id"]},
                            {"status": "rejected", "review_notes": "Filtered automatically as sports"})
                row["status"] = "rejected"
                cleared += 1
        return cleared

    def tidy_stored(self) -> tuple[int, int]:
        """Fix listings stored before a cleaning rule existed: decode HTML codes left in names, move
        a start listed before its doors to the door time, and take ticket products (season tickets, waitlists)
        off the calendar. Returns (listings fixed, products removed)."""
        fixed = removed = 0
        for row in self._load_existing().values():
            if "id" not in row or row.get("status") not in ("published", "pending"):
                continue
            title, artists = row.get("title") or "", row.get("artists") or []
            if TICKET_PRODUCT.search(title) and "submission" not in (row.get("sources") or []):
                self._patch("events", {"id": row["id"]},
                            {"status": "rejected", "review_notes": "Filtered automatically: not a show"})
                row["status"] = "rejected"
                removed += 1
                continue
            try:
                starts, doors = (datetime.fromisoformat(row[k]) if row.get(k) else None for k in ("starts_at", "doors_at"))
            except (TypeError, ValueError):
                starts = doors = None
            if starts and start_after_doors(starts, doors):
                changes = {"starts_at": row["doors_at"], "doors_at": None}
                self._patch("events", {"id": row["id"]}, changes)
                row.update(changes)
                fixed += 1
            if unescape(title) != title or any(unescape(a) != a for a in artists):
                changes = {"title": clean(title), "artists": [clean(a) for a in artists]}
                self._patch("events", {"id": row["id"]}, changes)
                row.update(changes)
                fixed += 1
        return fixed, removed

    def clear_false_free(self) -> int:
        """Take the Free label off stored listings whose tickets are sold by a paid seller, leaving the
        price blank. Returns how many were corrected."""
        cleared = 0
        for row in self._load_existing().values():
            if "id" not in row or row.get("status") not in ("published", "pending"):
                continue
            if false_free(row.get("ticket_url"), row.get("price_min"), row.get("is_free"), row.get("sources")):
                changes = {"is_free": False, "price_min": row.get("price_min") or None}
                self._patch("events", {"id": row["id"]}, changes)
                row.update(changes)
                cleared += 1
        return cleared

    def has_own_genres(self, show: Show, venue: Optional[Venue]) -> bool:
        """True when the stored listing already has genres that aren't just a venue default, so the
        artist doesn't need looking up again."""
        if self.dry_run:
            return False
        match = self._find_match(show)
        return bool(match and match.get("genres") and not is_venue_default(match, venue))

    def upsert_show(self, show: Show, venue: Optional[Venue] = None) -> str:
        """Insert or merge one show. Returns 'inserted', 'updated', 'unchanged' or 'past'."""
        match = self._find_match(show)
        if not match and show.status == "pending" and show.starts_at < _today():
            return "past"   # the queue drops shows once their date is over, so don't put one back
        row = show.to_row()
        row["last_seen_at"] = datetime.now(TZ).isoformat()
        if not match:
            created = self._post("events", row, params={"on_conflict": "fingerprint"},
                                 prefer="resolution=merge-duplicates,return=representation")
            stored = created[0] if created else row
            self._load_existing()[show.fingerprint] = stored
            self.stats["inserted"] += 1
            return "inserted"

        changes: dict = {"last_seen_at": row["last_seen_at"]}
        # Fill blanks, never overwrite what an admin or earlier source already set
        for k in ("price_min", "price_max", "ticket_url", "description", "age_restriction",
                  "doors_at", "venue_id", "city", "artist_url"):
            if row.get(k) not in (None, "", []) and match.get(k) in (None, "", []):
                changes[k] = row[k]
        if _untimed(match) and not _untimed(row):
            changes["starts_at"] = row["starts_at"]
        if show.time_confirmed:
            if _minutes_apart(match.get("starts_at"), row["starts_at"]):
                changes["starts_at"] = row["starts_at"]
            if row.get("doors_at") and (not match.get("doors_at") or _minutes_apart(match["doors_at"], row["doors_at"])):
                changes["doors_at"] = row["doors_at"]
        # A full description replaces a cut-off teaser
        if (row.get("description") and _truncated(match.get("description"))
                and not _truncated(row["description"])):
            changes["description"] = row["description"]
        # An image fills a blank, and a flyer replaces an artist photo. An unreviewed email
        # can't change the picture on a show that is already public.
        unreviewed = row["status"] == "pending" and match.get("status") == "published"
        if row.get("image_url") and not unreviewed and row["image_url"] != match.get("image_url") and (
                not match.get("image_url") or (row.get("image_kind") == "flyer" and match.get("image_kind") != "flyer")):
            changes["image_url"] = row["image_url"]
            changes["image_kind"] = row.get("image_kind")
        if row.get("genres") and (not match.get("genres") or (
                not (row["status"] == "pending" and match.get("status") == "published")
                and replaces_default(show, match, venue))):
            changes["genres"] = row["genres"]
        if row.get("artists") and len(row["artists"]) > len(match.get("artists") or []):
            changes["artists"] = row["artists"]
        merged_raw = sorted(set(match.get("raw_genres") or []) | set(row.get("raw_genres") or []))
        if merged_raw != sorted(match.get("raw_genres") or []):
            changes["raw_genres"] = merged_raw
        sources = sorted(set(match.get("sources") or []) | {show.source})
        if sources != sorted(match.get("sources") or []):
            changes["sources"] = sources
        # A trusted scraper confirming a pending email/submission publishes it
        if match.get("status") == "pending" and row["status"] == "published":
            changes["status"] = "published"
        if row["status"] == "cancelled" and match.get("status") != "cancelled":
            changes["status"] = "cancelled"

        if len(changes) == 1:
            if "id" in match:
                self._patch("events", {"id": match["id"]}, changes)
            return "unchanged"
        if "id" in match:
            self._patch("events", {"id": match["id"]}, changes)
        match.update(changes)
        self.stats["updated"] += 1
        return "updated"

    # -- flyers ------------------------------------------------------------
    def shows_missing_images(self, limit: int, days_ahead: int = 365,
                             recheck_hosts: tuple[str, ...] = (), checked_before: Optional[str] = None) -> list[dict]:
        """Upcoming published shows with no image: pages on recheck_hosts checked before checked_before (when a
        site rule was added), then pages never checked, then pages last checked more than two weeks ago."""
        now = datetime.now(TZ)
        window = f"(starts_at.lte.{(now + timedelta(days=days_ahead)).isoformat(timespec='seconds')})"
        base = {
            "select": "id,title,artists,source_url,ticket_url,starts_at",
            "status": "eq.published", "image_url": "is.null",
            "starts_at": f"gte.{now.isoformat(timespec='seconds')}",
            "and": window, "order": "starts_at.asc", "limit": limit,
        }
        rows = []
        if recheck_hosts and checked_before:
            hosts = ",".join(f"source_url.ilike.*{h}*" for h in recheck_hosts)
            rows = self._get("events", {**base, "image_checked_at": f"lt.{checked_before}", "or": f"({hosts})"})
        if len(rows) < limit:
            rows += self._get("events", {**base, "image_checked_at": "is.null", "limit": limit - len(rows)})
        # Flyers often go up after a show is announced, so a page with nothing is read again every two weeks
        if len(rows) < limit:
            seen = {r["id"] for r in rows}
            stale = (now - timedelta(days=14)).isoformat(timespec="seconds")
            more = self._get("events", {**base, "image_checked_at": f"lt.{stale}", "limit": limit - len(rows)})
            rows += [r for r in more if r["id"] not in seen]
        return rows

    # -- descriptions ------------------------------------------------------
    def shows_with_cut_descriptions(self, limit: int) -> list[dict]:
        """Upcoming listings whose description is a teaser ending in an ellipsis."""
        return self._get("events", {
            "select": "id,title,artists,description,source_url,ticket_url",
            "status": "in.(published,pending)",
            "starts_at": f"gte.{datetime.now(TZ).isoformat(timespec='seconds')}",
            "or": "(description.like.*...,description.like.*\u2026)",
            "order": "starts_at.asc", "limit": limit,
        })

    def set_description(self, event_id: str, text: Optional[str]) -> None:
        self._patch("events", {"id": event_id}, {"description": text})
        for row in self._load_existing().values() if self._existing is not None else []:
            if row.get("id") == event_id:
                row["description"] = text

    def shows_with_image(self, url: str) -> list[dict]:
        return self._get("events", {"select": "title,artists", "image_url": f"eq.{url}", "limit": 10})

    def set_image(self, event_id: str, url: Optional[str], kind: Optional[str]) -> None:
        values = {"image_checked_at": datetime.now(TZ).isoformat()}
        if url:
            values.update(image_url=url, image_kind=kind)
        self._patch("events", {"id": event_id}, values)

    def upload_flyer(self, data: bytes, media_type: str) -> Optional[str]:
        """Store an emailed flyer in the public 'flyers' bucket; returns its public address."""
        if self.dry_run:
            return None
        ext = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}.get(media_type, "img")
        name = f"{hashlib.sha256(data).hexdigest()[:24]}.{ext}"
        r = self.s.post(f"{self.url}/storage/v1/object/flyers/{name}", data=data, timeout=60,
                        headers={"Content-Type": media_type, "x-upsert": "true", "Prefer": ""})
        if r.status_code >= 400:
            raise RuntimeError(f"flyer upload failed: {r.status_code} {r.text[:300]}")
        return f"{self.url}/storage/v1/object/public/flyers/{name}"

    # -- band links --------------------------------------------------------
    def artists(self) -> dict[str, dict]:
        if self._artists is None:
            rows, offset = [], 0
            while True:
                page = self._get("artists", {"select": "key,name,homepage,links,source,locked,checked_at",
                                             "order": "key.asc", "limit": 1000, "offset": offset})
                rows += page
                if len(page) < 1000:
                    break
                offset += 1000
            self._artists = {r["key"]: r for r in rows}
        return self._artists

    def save_artist(self, name: str, links: dict, source: str, checked: bool = False) -> bool:
        """Add band links for `name`, filling kinds it doesn't have yet. An admin-locked artist is
        never changed. `checked` records a MusicBrainz lookup even when nothing was found.
        Returns True when something was written."""
        key = artist_key(name)
        if not key:
            return False
        links = clean_links(links or {})
        current = self.artists().get(key)
        if current and current.get("locked"):
            return False
        have = dict(current.get("links") or {}) if current else {}
        if current and current.get("homepage"):
            have["homepage"] = current["homepage"]
        merged = {**links, **have}
        merged = {k: merged[k] for k in KINDS if k in merged}
        if current and merged == have and not checked:
            return False
        if not current and not merged and not checked:
            return False
        row = {
            "key": key, "name": (current or {}).get("name") or name,
            "homepage": merged.pop("homepage", None), "links": merged,
            "source": (current or {}).get("source") if current and have else source,
        }
        if checked:
            row["checked_at"] = datetime.now(TZ).isoformat()
        elif current and current.get("checked_at"):
            row["checked_at"] = current["checked_at"]
        self._post("artists", row, params={"on_conflict": "key"}, prefer="resolution=merge-duplicates,return=minimal")
        self.artists()[key] = {**(current or {}), **row}
        return True

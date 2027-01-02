"""Writes a page for every show and venue, plus sitemap.xml, so search engines and link
previews can read them. The calendar draws shows with JavaScript from one address; these are
real pages, each with its own address, and show pages carry schema.org event data.

Runs during the Publish website workflow, writing into web/ before it is uploaded. It reads
with the public (anon) key from web/config.js, so it can only see what any visitor can.
Standard library only.

    python ingest/build_pages.py --web web --version abc1234
    python ingest/build_pages.py --web /tmp/out --data fixtures.json     # no network
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

SITE = "https://musicinslc.com"
TZ = ZoneInfo("America/Denver")
PAST_DAYS = 30        # a shared link keeps working for a while after the show
MIN_UPCOMING = 20     # fewer than this means something is wrong: keep the last good site
ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
SLUG_RE = re.compile(r"^[a-z0-9-]{1,80}$")
AGE = {"all_ages": "All ages", "18_plus": "18+", "21_plus": "21+"}
VENUE_AGE = {"all_ages": "All ages", "21_plus": "21+", "18_plus": "18+", "varies": "Age varies by show"}
LINK_LABELS = {
    "homepage": "Website", "bandcamp": "Bandcamp", "instagram": "Instagram", "spotify": "Spotify",
    "youtube": "YouTube", "soundcloud": "SoundCloud", "tiktok": "TikTok", "facebook": "Facebook",
    "twitter": "X", "linktree": "Links",
}
TILE_COLORS = ["#6A2BD9", "#A3127A", "#0B6F80", "#3B1E8A", "#8A1FB0", "#1D4FA8"]
EVENT_COLS = ("id,title,artists,venue_id,venue_name,city,starts_at,doors_at,price_min,price_max,"
              "is_free,age_restriction,genres,ticket_url,image_url,image_kind,status,description,updated_at,"
              "last_seen_at,sources")


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def read_config(web: Path) -> tuple[str, str]:
    text = (web / "config.js").read_text(encoding="utf-8")
    url = re.search(r'supabaseUrl:\s*"([^"]*)"', text)
    key = re.search(r'supabaseAnonKey:\s*"([^"]*)"', text)
    if not (url and key and url.group(1) and key.group(1)):
        raise SystemExit("web/config.js has no Supabase URL and key")
    return url.group(1), key.group(1)


def fetch_all(base: str, key: str, path: str) -> list[dict]:
    rows: list[dict] = []
    for offset in range(0, 20000, 1000):
        req = urllib.request.Request(f"{base}/rest/v1/{path}&limit=1000&offset={offset}",
                                     headers={"apikey": key, "Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=60) as res:
            page = json.load(res)
        rows.extend(page)
        if len(page) < 1000:
            break
    return rows


def load_live(web: Path, now: datetime) -> dict:
    base, key = read_config(web)
    since = urllib.parse.quote((now - timedelta(days=PAST_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return {
        "events": fetch_all(base, key, f"events?select={EVENT_COLS}&status=in.(published,cancelled)"
                                       f"&starts_at=gte.{since}&order=starts_at.asc,id.asc"),
        "venues": fetch_all(base, key, "venues?select=id,name,address,city&order=id.asc"),
        "artists": load_artists(base, key),
        "redirects": load_redirects(base, key),
    }


def load_redirects(base: str, key: str) -> list[dict]:
    try:
        return fetch_all(base, key, "event_redirects?select=old_id,new_id&order=old_id.asc")
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
        return []    # the table isn't there until migration 012 has run


def load_artists(base: str, key: str) -> list[dict]:
    try:
        return fetch_all(base, key, "artists?select=key,homepage,links,utah"
                                    "&or=(homepage.not.is.null,links.neq.{},utah.is.true)&order=key.asc")
    except urllib.error.HTTPError as err:
        if err.code != 400:
            raise
        # The Utah column isn't there until migration 009 has run
        return fetch_all(base, key, "artists?select=key,homepage,links"
                                    "&or=(homepage.not.is.null,links.neq.{})&order=key.asc")


# ---------------------------------------------------------------------------
# Formatting (matches web/data.js)
# ---------------------------------------------------------------------------
def esc(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def safe_url(url) -> str | None:
    if not isinstance(url, str):
        return None
    url = url.strip()
    if any(c.isspace() or ord(c) < 32 for c in url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    return url if parts.scheme in ("http", "https") and parts.netloc else None


def json_in_html(data) -> str:
    """JSON that cannot close its <script> element."""
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def when(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(TZ)


def time_label(dt: datetime) -> str:
    minutes = f":{dt.minute:02d}" if dt.minute else ""
    return f"{dt.hour % 12 or 12}{minutes}{'am' if dt.hour < 12 else 'pm'}"


def long_date(dt: datetime) -> str:
    return f"{dt:%A}, {dt:%B} {dt.day}"


def short_date(dt: datetime) -> str:
    return f"{dt:%a}, {dt:%b} {dt.day}"


def money(n) -> str:
    return str(int(float(n) + 0.5))


def price_label(e: dict) -> str:
    low, high = e.get("price_min"), e.get("price_max")
    if e.get("is_free") or low == 0:
        return "Free"
    if low is None:
        return ""
    return f"${money(low)}–{money(high)}" if high and high > low else f"${money(low)}"


SELLERS = ("ticketmaster.com", "livenation.com", "axs.com", "24tix.com", "eventbrite.com", "seatgeek.com",
           "ticketsauce.com", "tixr.com", "etix.com", "dice.fm", "seetickets.us", "ticketweb.com", "showclix.com",
           "tickettailor.com", "ticketleap.com", "holdmyticket.com", "universe.com", "prekindle.com", "stubhub.com")


def link_label(url: str) -> str:
    """Matches linkLabel() in web/data.js."""
    u = urllib.parse.urlsplit(url)
    host = re.sub(r"^www\.", "", u.hostname or "")
    sells = (any(host == d or host.endswith("." + d) for d in SELLERS) or re.match(r"(tickets|tix)\.", host)
             or re.search(r"/(tickets|buy-tickets)\b", u.path, re.I))
    return "Tickets" if sells else "Event page"


def norm_venue(name) -> str:
    """Matches norm() in web/venues.js."""
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"^the\s+", "", str(name or "").lower()))


def artist_key(name) -> str:
    """Matches artist_key() in slclive/links.py."""
    n = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower().strip()
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"^the\s+", "", n))[:60]


def initials(name) -> str:
    words = [w for w in re.split(r"[\s&/+-]+", re.sub(r"^the\s+", "", str(name or ""), flags=re.I))
             if re.search(r"[a-z0-9]", w, re.I)]
    return ("".join(re.search(r"[a-z0-9]", w, re.I).group(0) for w in words[:2]) or "♪").upper()


def tile_color(name) -> str:
    h = 0
    for c in str(name or ""):
        h = (h * 31 + ord(c)) & 0xFFFFFFFF
    return TILE_COLORS[h % len(TILE_COLORS)]


def clip(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def utah_badge(name: str) -> str:
    """Matches utahBadge() in web/data.js."""
    label = esc(f"Local Utah band: {name}")
    return (f'<svg class="utah-badge" viewBox="0 0 44 56" role="img" aria-label="{label}"><title>{label}</title>'
            '<path d="M2 2H28V13H42V54H2Z"/><text x="22" y="38" text-anchor="middle" textLength="35" '
            'lengthAdjust="spacingAndGlyphs">LOCAL</text></svg>')


def confirmed_label(e: dict) -> str:
    """Matches confirmedLabel() in web/data.js, with the date spelled out since the page is saved."""
    if not e.get("last_seen_at") or not any(s != "submission" for s in e.get("sources") or []):
        return ""
    seen = when(e["last_seen_at"])
    return f"Last confirmed {seen:%b} {seen.day}"


# ---------------------------------------------------------------------------
# Page frame
# ---------------------------------------------------------------------------
SCRIPTS_BASE = ["config.js", "analytics.js", "data.js", "pwa.js"]
SUPABASE_LIB = "https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2.45.4/dist/umd/supabase.js"
SCRIPTS_SHOW = [SUPABASE_LIB, "config.js", "analytics.js", "data.js", "pwa.js", "report.js", "details.js",
                "share.js", "plans.js", "showpage.js"]
SCRIPTS_VENUE = [SUPABASE_LIB, *SCRIPTS_BASE, "plans.js", "venuepage.js"]


GUIDE_LINKS = (("tonight.html", "Tonight"), ("this-weekend.html", "This weekend"), ("free.html", "Free shows"),
               ("all-ages.html", "All-ages shows"))
NYE_LINK = ("new-years-eve.html", "New Year's Eve")     # joins the lists in November and December
GUIDE_FOOTER = ('<p class="footer-links guide-links">'
                + " ".join(f'<a href="{href}">{label}</a>' for href, label in GUIDE_LINKS) + "</p>")


def frame(*, title: str, description: str, path: str, main: str, version: str, scripts: list[str],
          image: str | None = None, large_image: bool = False, head: str = "", current: str = "") -> str:
    v = f"?v={version}" if version else ""
    url = f"{SITE}{path}"
    image = image or f"{SITE}/icons/icon-512.png"
    here = ' aria-current="page"'
    nav = "".join(
        f'<a href="{href}"{here if href == current else ""}>{label}</a>'
        for href, label in (("./", "Calendar"), ("venues.html", "Venues"), ("me.html", "My Plans")))
    tags = "\n".join(f'<script src="{s if s.startswith("https:") else s + v}"></script>' for s in scripts)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<base href="/">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{esc(url)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Music in SLC">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(url)}">
<meta property="og:image" content="{esc(image)}">
<meta name="twitter:card" content="{'summary_large_image' if large_image else 'summary'}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Sora:wght@600;700;800&family=Inter:wght@400;500;600;700&family=Permanent+Marker&display=block">
<link rel="stylesheet" href="styles.css{v}">
<link rel="icon" href="favicon.svg" type="image/svg+xml">
<link rel="manifest" href="manifest.webmanifest">
<link rel="apple-touch-icon" href="icons/apple-touch-icon.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Music in SLC">
<meta name="theme-color" content="#0B0614">
{head}</head>
<body>
<header class="site-header">
  <div class="wrap">
    <a class="wordmark" href="./" aria-label="Music in SLC, home"><img class="wm-ridge" src="ridge.svg" alt="" width="64" height="29"><span class="wm-in" aria-hidden="true">Music in</span><span class="wm-slc" aria-hidden="true">SLC</span></a>
    <nav class="nav" aria-label="Site">
      {nav}
      <a class="cta" href="submit.html">Submit a show</a>
    </nav>
  </div>
</header>

<main class="wrap">
{main}
</main>

<footer class="site-footer">
  <div class="wrap">
    <p>Times are Mountain time. Always confirm with the venue before you go.</p>
    {GUIDE_FOOTER}
    <p class="footer-links"><a href="me.html#weekly-email" data-weekly-email hidden>Weekly email</a> <a href="privacy.html">Privacy</a> <a href="rules.html">Terms and rules</a></p>
  </div>
</footer>

{tags}
</body>
</html>
"""


def show_row(e: dict, with_venue: bool = False) -> str:
    start = when(e["starts_at"])
    meta = [time_label(start)]
    if with_venue:
        meta.append(e.get("venue_name") or "")
    meta += [m for m in (price_label(e), AGE.get(e.get("age_restriction"))) if m]
    cancelled = '<span class="tag status">Cancelled</span> ' if e.get("status") == "cancelled" else ""
    return (f'<li><a href="show/{e["id"]}.html"><span class="pd-date">{esc(short_date(start))}</span>'
            f'<span class="pd-show">{cancelled}{esc(e["title"])}</span>'
            f'<span class="pd-venue">{esc(" · ".join(m for m in meta if m))}</span></a></li>')


# ---------------------------------------------------------------------------
# Show pages
# ---------------------------------------------------------------------------
class Places:
    """Venue facts for a show: the directory (web/venues.json) and the database's venue rows."""

    def __init__(self, directory: list[dict], rows: list[dict]):
        self.directory = [v for v in directory if SLUG_RE.match(v.get("slug") or "")]
        self.by_name: dict[str, dict] = {}
        for v in self.directory:
            for name in [v.get("name"), *(v.get("aliases") or [])]:
                self.by_name.setdefault(norm_venue(name), v)
        self.rows = {r["id"]: r for r in rows}
        self.rows_by_name = {norm_venue(r.get("name")): r for r in rows}

    def listed(self, e: dict) -> dict | None:
        return self.by_name.get(norm_venue(e.get("venue_name")))

    def address(self, e: dict) -> tuple[str | None, str | None]:
        """(street address, city), or (None, city) when no street address is on file."""
        for v in (self.rows.get(e.get("venue_id")), self.rows_by_name.get(norm_venue(e.get("venue_name"))),
                  self.listed(e)):
            if v and v.get("address"):
                return v["address"], v.get("city") or e.get("city") or "Salt Lake City"
        return None, e.get("city")


def event_data(e: dict, places: Places) -> dict | None:
    """schema.org data, or None when a property Google requires (a street address) is missing."""
    street, city = places.address(e)
    if not street or not e.get("title") or not e.get("venue_name"):
        return None
    start = when(e["starts_at"])
    data = {
        "@context": "https://schema.org",
        "@type": "MusicEvent",
        "name": e["title"],
        "startDate": start.isoformat(timespec="seconds"),
        "eventStatus": "https://schema.org/" + ("EventCancelled" if e.get("status") == "cancelled" else "EventScheduled"),
        "eventAttendanceMode": "https://schema.org/OfflineEventAttendanceMode",
        "location": {
            "@type": "MusicVenue", "name": e["venue_name"],
            "address": {"@type": "PostalAddress", "streetAddress": street, "addressLocality": city,
                        "addressRegion": "UT", "addressCountry": "US"},
        },
        "url": f"{SITE}/show/{e['id']}.html",
        "description": description_for(e, start),
    }
    if e.get("doors_at"):
        data["doorTime"] = when(e["doors_at"]).isoformat(timespec="seconds")
    if safe_url(e.get("image_url")):
        data["image"] = [safe_url(e["image_url"])]
    acts = [a for a in (e.get("artists") or []) if a]
    if acts:
        data["performer"] = [{"@type": "PerformingGroup", "name": a} for a in acts]
    ticket = safe_url(e.get("ticket_url"))
    # A bare home page isn't a ticket page for this show
    if ticket and urllib.parse.urlsplit(ticket).path.strip("/"):
        offer = {"@type": "Offer", "url": ticket}
        low = 0 if e.get("is_free") else e.get("price_min")
        if low is not None:
            offer.update(price=low, priceCurrency="USD")
        data["offers"] = offer
    return data


def description_for(e: dict, start: datetime) -> str:
    if e.get("description"):
        return clip(e["description"], 500)
    support = [a for a in (e.get("artists") or [])[1:] if a and a.lower() != e["title"].lower()]
    with_ = f" with {', '.join(support)}" if support else ""
    return f"{e['title']}{with_} at {e['venue_name']}, {long_date(start)} at {time_label(start)}."


def show_page(e: dict, places: Places, artists: dict, more: list[dict], genres: dict,
              now: datetime, version: str) -> str:
    start = when(e["starts_at"])
    past = when(e["starts_at"]) < now - timedelta(hours=6)
    cancelled = e.get("status") == "cancelled"
    venue = places.listed(e)
    street, city = places.address(e)
    ticket = safe_url(e.get("ticket_url"))
    image = safe_url(e.get("image_url"))
    price, age = price_label(e), AGE.get(e.get("age_restriction"))

    head_name = (e.get("artists") or [e["title"]])[0] or e["title"]
    tile = (f'<span class="tile sd-img" style="--tile:{tile_color(head_name)}" aria-hidden="true">'
            f'{esc(initials(head_name))}</span>')
    if image:
        photo = " is-photo" if e.get("image_kind") == "photo" else ""
        art = (f'<img class="sd-img{photo}" src="{esc(image)}" alt="{esc(e["title"])}" decoding="async" '
               f'referrerpolicy="no-referrer" onerror="this.outerHTML=this.nextElementSibling.innerHTML">'
               f'<template>{tile}</template>')
    else:
        art = tile
    credit = ""
    if image and ticket:
        host = re.sub(r"^www\.", "", urllib.parse.urlsplit(ticket).hostname or "")
        kind = "Photo" if e.get("image_kind") == "photo" else "Flyer"
        credit = (f'<figcaption class="sd-credit">{kind} via <a href="{esc(ticket)}" target="_blank" '
                  f'rel="noopener">{esc(host)}</a></figcaption>')

    acts = []
    for a in [*(e.get("artists") or [])[:1],
              *[a for a in (e.get("artists") or []) if a and a.lower() != e["title"].lower()]]:
        if a and a not in acts:
            acts.append(a)
    act_rows = []
    for i, name in enumerate(acts):
        entry = artists.get(artist_key(name)) or {}
        links = dict(entry.get("links") or {})
        if entry.get("homepage"):
            links["homepage"] = entry["homepage"]
        chips = "".join(
            f'<a class="blink blink-{k}" href="{esc(safe_url(links[k]))}" target="_blank" rel="noopener">{label}</a>'
            for k, label in LINK_LABELS.items() if safe_url(links.get(k)))
        act_rows.append(f'<li><span class="sd-act{" head" if i == 0 else ""}">{esc(name)}</span>'
                        + (utah_badge(name) if entry.get("utah") else "")
                        + (f'<span class="blinks">{chips}</span>' if chips else "") + "</li>")

    tags = []
    if cancelled:
        tags.append('<span class="tag status">Cancelled</span>')
    if price:
        tags.append(f'<span class="tag price-tag{" free" if price == "Free" else ""}">{esc(price)}</span>')
    if age:
        tags.append(f'<span class="tag age">{age}</span>')
    tags += [f'<span class="tag">{esc(genres.get(g, g))}</span>' for g in e.get("genres") or []]

    where = esc(e["venue_name"])
    if venue:
        where = f'<a href="venue/{venue["slug"]}.html">{where}</a>'
    if city:
        where += f' <span>· {esc(city)}</span>'
    when_line = f"{long_date(start)} · {time_label(start)}"
    if e.get("doors_at"):
        when_line += f" (doors {time_label(when(e['doors_at']))})"

    query = urllib.parse.quote_plus(", ".join(p for p in (e["venue_name"], street, city or "Salt Lake City", "UT") if p))
    shown_address = ", ".join(p for p in (street, city) if p) if street else e["venue_name"]
    actions = []
    if ticket and not cancelled and not past:
        actions.append(f'<a class="btn primary" href="{esc(ticket)}" target="_blank" rel="noopener" data-out>{link_label(ticket)}</a>')
    if not cancelled and not past:
        actions.append('<button class="btn" type="button" data-act="ics">Add to calendar</button>')
    actions.append('<button class="btn" type="button" data-act="share">Share</button>')

    status_note = ""
    if past:
        status_note = '<p class="sp-notice">This show has passed. <a href="./">See what\'s coming up.</a></p>'
    elif cancelled:
        status_note = '<p class="sp-notice">This show was cancelled.</p>'

    more_html = ""
    if more:
        all_link = (f'<p><a class="vshows" href="venue/{venue["slug"]}.html">All shows at {esc(venue["name"])} →</a></p>'
                    if venue else "")
        more_html = (f'<section class="sp-more"><h2 class="section-title">More at {esc(e["venue_name"])}</h2>'
                     f'<ul class="pd-list">{"".join(show_row(m) for m in more)}</ul>{all_link}</section>')

    main = f"""<p class="sp-back"><a href="./">← All shows</a></p>
<article class="showpage">
  <div class="sd-grid">
    <figure class="sd-art">{art}{credit}</figure>
    <div class="sd-info">
      <p class="sd-when">{esc(when_line)}</p>
      <h1 class="sd-title">{esc(e["title"])}</h1>
      <p class="sd-where">{where}</p>
      {status_note}
      <div class="tags">{"".join(tags)}</div>
      {f'<h2 class="sd-label">On the bill</h2><ul class="sd-acts">{"".join(act_rows)}</ul>' if act_rows else ""}
      {f'<p class="sd-desc">{esc(e["description"])}</p>' if e.get("description") else ""}
      <div class="sp-plans"></div>
      <div class="sd-actions">{"".join(actions)}</div>
      {f'<p class="confirmed">{esc(confirmed_label(e))}</p>' if confirmed_label(e) else ""}
      <div class="sp-report"></div>
      <div class="sd-map-text sp-address">
        <span class="sd-map-addr">{esc(shown_address)}</span>
        <a class="sd-map-dirs" href="https://www.google.com/maps/dir/?api=1&amp;destination={query}" target="_blank" rel="noopener">Directions</a>
      </div>
    </div>
  </div>
</article>
{more_html}"""

    page_data = {k: e.get(k) for k in ("id", "title", "artists", "venue_name", "city", "starts_at", "doors_at",
                                       "price_min", "price_max", "is_free", "age_restriction", "genres",
                                       "ticket_url", "image_url", "image_kind", "status", "last_seen_at", "sources")}
    head = ""
    structured = None if past else event_data(e, places)
    if structured:
        head += f'<script type="application/ld+json">{json_in_html(structured)}</script>\n'
    if past:
        head += '<meta name="robots" content="noindex">\n'
    head += f'<script type="application/json" id="show-data">{json_in_html(page_data)}</script>\n'

    lead = "Cancelled: " if cancelled else ""
    price_words = f" {price}." if price else ""
    return frame(
        title=f"{lead}{e['title']} at {e['venue_name']}, {start:%b} {start.day} · Music in SLC",
        description=clip(f"{long_date(start)} at {time_label(start)}, {e['venue_name']}.{price_words} "
                         f"{e.get('description') or description_for(e, start)}"),
        path=f"/show/{e['id']}.html", main=main, version=version, scripts=SCRIPTS_SHOW,
        image=image, large_image=bool(image), head=head)


def calendar_file(e: dict, now: datetime) -> str:
    """One show as an .ics file. Keep in step with icsText() in web/details.js."""
    def stamp(d: datetime) -> str:
        return d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def text(value: str) -> str:
        return re.sub(r"\r\n|\r|\n", r"\\n", re.sub(r"([\\;,])", r"\\\1", value))

    def fold(line: str) -> str:
        # Lines over 75 bytes continue on the next line after a space
        out, size = "", 0
        for ch in line:
            n = len(ch.encode("utf-8"))
            if size + n > 75:
                out, size = out + "\r\n ", 1
            out, size = out + ch, size + n
        return out

    start = when(e["starts_at"])
    page = f"{SITE}/show/{e['id']}.html"
    notes = [", ".join(a for a in e.get("artists") or [] if a), safe_url(e.get("ticket_url")) or "", page]
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Music in SLC//EN", "METHOD:PUBLISH", "BEGIN:VEVENT",
             f"UID:{e['id']}@musicinslc", f"DTSTAMP:{stamp(now)}", f"DTSTART:{stamp(start)}",
             f"DTEND:{stamp(start + timedelta(hours=3))}", f"SUMMARY:{text(e['title'])}",
             f"LOCATION:{text(', '.join(p for p in (e['venue_name'], e.get('city')) if p))}",
             f"DESCRIPTION:{text(chr(10).join(n for n in notes if n))}", f"URL:{page}", "END:VEVENT", "END:VCALENDAR"]
    return "".join(fold(line) + "\r\n" for line in lines)


# ---------------------------------------------------------------------------
# Venue pages
# ---------------------------------------------------------------------------
def venue_page(v: dict, shows: list[dict], version: str) -> str:
    city = v.get("city") or "Salt Lake City"
    where = ", ".join(p for p in (v.get("address"), city) if p)
    site, map_url, picture = safe_url(v.get("website")), safe_url(v.get("map")), safe_url(v.get("image"))
    facts = [f for f in (v.get("kind"),
                         f"Holds about {v['capacity']:,}" if v.get("capacity") else "",
                         VENUE_AGE.get(v.get("age_policy"))) if f]
    links = []
    if shows:
        links.append(f'<a class="btn primary" href="./?venue={urllib.parse.quote(shows[0]["venue_name"])}">'
                     "Filter the calendar</a>")
    if site:
        links.append(f'<a class="btn" href="{esc(site)}" target="_blank" rel="noopener">Website</a>')
    if map_url:
        links.append(f'<a class="btn" href="{esc(map_url)}" target="_blank" rel="noopener">Map</a>')
    elsewhere = safe_url(v.get("listings")) or site or safe_url(v.get("social"))
    listing = (f'<ul class="pd-list">{"".join(show_row(e) for e in shows)}</ul>' if shows
               else '<div class="empty"><strong>No shows listed right now</strong>'
                    + (f'<a class="btn" href="{esc(elsewhere)}" target="_blank" rel="noopener">Check their listings</a>'
                       if elsewhere else "") + "</div>")
    art = (f'<img class="sp-venue-pic" src="{esc(picture)}" alt="" referrerpolicy="no-referrer" '
           'onerror="this.remove()">' if picture else "")
    main = f"""<p class="sp-back"><a href="venues.html">← All venues</a></p>
<div class="sp-venue">
  <h1 class="sd-title">{esc(v["name"])}</h1>
  <p class="vfacts">{esc(" · ".join(facts))}</p>
  {f'<p class="vwhere">{esc(where)}</p>' if where else ""}
  <div class="sd-actions">{"".join(links)}<span data-venue-slot="{v["slug"]}"></span></div>
  {art}
</div>
<h2 class="section-title">Upcoming shows</h2>
{listing}"""
    data = {"@context": "https://schema.org", "@type": "MusicVenue", "name": v["name"],
            "address": {"@type": "PostalAddress", "addressLocality": city, "addressRegion": "UT",
                        "addressCountry": "US", **({"streetAddress": v["address"]} if v.get("address") else {})}}
    if site:
        data["url"] = site
    count = f"{len(shows)} upcoming show{'' if len(shows) == 1 else 's'}" if shows else "Live music venue"
    return frame(
        title=f"{v['name']}: upcoming shows · Music in SLC",
        description=clip(f"{count} at {v['name']}{f', {where}' if where else ''}. Dates, times and tickets."),
        path=f"/venue/{v['slug']}.html", main=main, version=version, scripts=SCRIPTS_VENUE,
        image=picture, large_image=bool(picture), current="venues.html",
        head=f'<script type="application/ld+json">{json_in_html(data)}</script>\n')


# ---------------------------------------------------------------------------
# Guide pages: lists people search for, with the shows written into the page
# ---------------------------------------------------------------------------
GUIDE_DAYS = 30        # how far ahead the Free and All-ages pages look
STARTED_GRACE = timedelta(hours=3)


def local_day(e: dict):
    return when(e["starts_at"]).date()


def weekend_days(now: datetime) -> list:
    """Friday to Sunday: this weekend while it's on, otherwise the coming one."""
    today = now.date()
    friday = today + timedelta(days=4 - today.weekday()) if today.weekday() < 4 else today - timedelta(days=today.weekday() - 4)
    return [friday + timedelta(days=i) for i in range(3)]


def guide_specs(now: datetime) -> list[dict]:
    today = now.date()
    fri, _, sun = weekend_days(now)
    nye = today.replace(month=12, day=31)
    horizon = today + timedelta(days=GUIDE_DAYS)
    return [
        {"slug": "tonight", "h1": "Live music tonight in Salt Lake City",
         "title": "Live Music Tonight in Salt Lake City · Music in SLC",
         "lede": f"Every show we know of for {long_date(now)}, across Salt Lake County, Park City, Utah County and Ogden.",
         "description": f"Concerts and live music tonight in Salt Lake City, {short_date(now)}: times, venues, "
                        "prices and ages for every show.",
         "keep": lambda e: local_day(e) == today, "dated": True},
        {"slug": "this-weekend", "h1": "Live music this weekend in Salt Lake City",
         "title": "Concerts This Weekend in Salt Lake City · Music in SLC",
         "lede": f"Friday through Sunday, {fri:%B} {fri.day} to {sun:%B} {sun.day}.",
         "description": f"Every concert and live music show in Salt Lake City this weekend, {fri:%b} {fri.day} to "
                        f"{sun:%b} {sun.day}, from bar stages to arenas.",
         "keep": lambda e: fri <= local_day(e) <= sun, "dated": True},
        {"slug": "free", "h1": "Free live music in Salt Lake City",
         "title": "Free Concerts and Live Music in Salt Lake City · Music in SLC",
         "lede": f"Free shows for the next {GUIDE_DAYS} days. Some venues have a drink minimum or a cover at the door, so check before you go.",
         "description": f"Free live music in Salt Lake City for the next {GUIDE_DAYS} days: no-cover shows at bars, "
                        "breweries, coffee shops and parks.",
         "keep": lambda e: (e.get("is_free") or e.get("price_min") == 0) and local_day(e) <= horizon},
        {"slug": "all-ages", "h1": "All-ages shows in Salt Lake City",
         "title": "All-Ages Concerts in Salt Lake City · Music in SLC",
         "lede": f"Shows open to every age for the next {GUIDE_DAYS} days. Age rules come from the venue or ticket seller.",
         "description": f"All-ages concerts and shows in Salt Lake City for the next {GUIDE_DAYS} days, at Kilby "
                        "Court, The Complex, the Delta Center and more.",
         "keep": lambda e: e.get("age_restriction") == "all_ages" and local_day(e) <= horizon},
        {"slug": "new-years-eve", "h1": f"New Year's Eve {nye.year} in Salt Lake City",
         "title": f"New Year's Eve {nye.year} Concerts and Parties in Salt Lake City · Music in SLC",
         "lede": f"Every New Year's Eve show we know of, {long_date(datetime.combine(nye, datetime.min.time()))}.",
         "description": f"New Year's Eve {nye.year} in Salt Lake City: every concert, DJ night and party with live "
                        "music, with times, prices and ages.",
         "keep": lambda e: local_day(e) == nye},
    ]


def guide_row(e: dict) -> str:
    start = when(e["starts_at"])
    city = re.sub(r",?\s*\b(ut|utah)\.?\s*$", "", e.get("city") or "", flags=re.I)
    meta = [m for m in (time_label(start), e.get("venue_name"), city, price_label(e), AGE.get(e.get("age_restriction"))) if m]
    support = [a for a in (e.get("artists") or [])[1:] if a and a.lower() != e["title"].lower()]
    with_ = f'<span class="pd-with">with {esc(", ".join(support[:4]))}</span>' if support else ""
    return (f'<li data-start="{esc(start.isoformat(timespec="seconds"))}"><a href="show/{e["id"]}.html">'
            f'<span class="pd-date">{esc(time_label(start))}</span>'
            f'<span class="pd-show">{esc(e["title"])}</span>{with_}'
            f'<span class="pd-venue">{esc(" · ".join(meta[1:]))}</span></a></li>')


def guide_page(spec: dict, shows: list[dict], now: datetime, version: str) -> str:
    days: dict = {}
    for e in shows:
        days.setdefault(local_day(e), []).append(e)
    sections = "".join(
        f'<section class="guide-day"><h2 class="section-title">'
        f'{"Tonight" if d == now.date() else esc(long_date(datetime.combine(d, datetime.min.time())))}</h2>'
        f'<ul class="pd-list">{"".join(guide_row(e) for e in rows)}</ul></section>'
        for d, rows in days.items())
    count = f"{len(shows)} show{'' if len(shows) == 1 else 's'}"
    if not shows:
        sections = ('<p class="empty">Nothing is listed yet. New shows are added several times a day, '
                    'so check back or <a href="./">browse the full calendar</a>.</p>')
    current = ' aria-current="page"'
    chips = "".join(f'<a class="chip"{current if href == spec["slug"] + ".html" else ""} href="{href}">{label}</a>'
                    for href, label in (*GUIDE_LINKS, *([NYE_LINK] if now.month >= 11 else [])))
    main = f"""<div class="guide" data-built="{esc(now.date().isoformat())}"{' data-dated="true"' if spec.get("dated") else ""}>
  <nav class="guide-nav" aria-label="Show lists">{chips}</nav>
  <h1 class="guide-title">{esc(spec["h1"])}</h1>
  <p class="guide-lede">{esc(spec["lede"])} <span class="guide-count">{count}.</span></p>
  <p class="notice guide-stale" hidden>This list was made on an earlier day. <a href="./">See today's shows on the calendar.</a></p>
  {sections}
  <aside class="guide-signup" data-weekly-email hidden>
    <p><strong>Get the week's best shows by email.</strong> One email on Thursdays with picks, free shows and the weekend lineup.</p>
    <a class="btn primary" href="me.html#weekly-email">Sign up</a>
  </aside>
  <p class="sp-back"><a href="./">Full calendar with filters →</a></p>
</div>"""
    return frame(title=spec["title"], description=clip(spec["description"]), path=f"/{spec['slug']}.html",
                 main=main, version=version, scripts=[*SCRIPTS_BASE, "guide.js"])


def build_guides(web: Path, upcoming: list[dict], now: datetime, version: str) -> dict:
    live = [e for e in upcoming if e["status"] != "cancelled" and when(e["starts_at"]) >= now - STARTED_GRACE]
    counts = {}
    for spec in guide_specs(now):
        shows = [e for e in live if spec["keep"](e)]
        (web / f"{spec['slug']}.html").write_text(guide_page(spec, shows, now, version), encoding="utf-8")
        counts[spec["slug"]] = len(shows)
    return counts


WEEK_PLACEHOLDER = '<section class="week-grid" id="week" aria-label="Shows by day"><p class="empty">Loading shows…</p></section>'


def prerender_week(web: Path, upcoming: list[dict], now: datetime) -> int:
    """Writes the next seven days into week.html, so the list is there before the script runs.
    week.js replaces it with the full interactive view."""
    page = web / "week.html"
    if not page.exists():
        return 0
    text = page.read_text(encoding="utf-8")
    if WEEK_PLACEHOLDER not in text:
        return 0
    today = now.date()
    days = [today + timedelta(days=i) for i in range(7)]
    total, html = 0, ""
    for d in days:
        rows = [e for e in upcoming if e["status"] != "cancelled" and local_day(e) == d]
        total += len(rows)
        label = "Tonight" if d == today else ("Tomorrow" if d == today + timedelta(days=1) else "")
        heading = esc(long_date(datetime.combine(d, datetime.min.time())))
        body = (f'<ul class="pd-list">{"".join(guide_row(e) for e in rows)}</ul>' if rows
                else '<p class="none">No shows listed</p>')
        html += (f'<section class="wday prerender" data-day="{d.isoformat()}"><h2 class="wday-title">'
                 f'{label + ": " if label else ""}{heading}</h2>{body}</section>')
    page.write_text(text.replace(
        WEEK_PLACEHOLDER, f'<section class="week-grid" id="week" aria-label="Shows by day">{html}</section>'),
        encoding="utf-8")
    return total


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
def sitemap(entries: list[tuple[str, str | None]]) -> str:
    rows = "".join(
        f"  <url><loc>{esc(SITE + path)}</loc>{f'<lastmod>{mod[:10]}</lastmod>' if mod else ''}</url>\n"
        for path, mod in entries)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{rows}</urlset>\n')


def forward_page(e: dict) -> str:
    """A merged listing's old address: sends people and search engines to the listing that was kept."""
    path = f"/show/{e['id']}.html"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(e['title'])} · Music in SLC</title>
<link rel="canonical" href="{esc(SITE + path)}">
<meta http-equiv="refresh" content="0; url={esc(path)}">
</head>
<body><p>This listing moved: <a href="{esc(path)}">{esc(e['title'])} at {esc(e['venue_name'])}</a></p></body>
</html>
"""


def build(web: Path, data: dict, now: datetime, version: str = "", min_upcoming: int = MIN_UPCOMING) -> dict:
    directory = json.loads((web / "venues.json").read_text(encoding="utf-8"))["venues"]
    genres = {g["id"]: g["label"] for g in json.loads((web / "genres.json").read_text(encoding="utf-8"))["genres"]}
    places = Places(directory, data.get("venues") or [])
    artists = {a["key"]: a for a in data.get("artists") or []}

    events = []
    for e in data["events"]:
        if (ID_RE.match(str(e.get("id") or "")) and e.get("title") and e.get("venue_name") and e.get("starts_at")
                and e.get("status") in ("published", "cancelled")):
            events.append(e)
    events.sort(key=lambda e: (when(e["starts_at"]), str(e["id"])))
    upcoming = [e for e in events if when(e["starts_at"]) >= now - timedelta(hours=6)]
    if len(upcoming) < min_upcoming:
        raise SystemExit(f"Only {len(upcoming)} upcoming shows came back; not publishing, so the last good site stays up")

    at_venue: dict[str, list[dict]] = {}
    by_listed: dict[str, list[dict]] = {}
    for e in upcoming:
        if e["status"] == "cancelled":
            continue
        at_venue.setdefault(norm_venue(e["venue_name"]), []).append(e)
        listed = places.listed(e)
        if listed:
            by_listed.setdefault(listed["slug"], []).append(e)

    for folder in ("show", "venue"):
        shutil.rmtree(web / folder, ignore_errors=True)
        (web / folder).mkdir(parents=True)

    with_data = 0
    for e in events:
        listed = places.listed(e)
        pool = by_listed.get(listed["slug"], []) if listed else at_venue.get(norm_venue(e["venue_name"]), [])
        more = [m for m in pool if m["id"] != e["id"]][:5]
        html = show_page(e, places, artists, more, genres, now, version)
        with_data += 'type="application/ld+json"' in html
        (web / "show" / f"{e['id']}.html").write_text(html, encoding="utf-8")
        (web / "show" / f"{e['id']}.ics").write_bytes(calendar_file(e, now).encode("utf-8"))
    by_id = {str(e["id"]): e for e in events}
    forwards = 0
    for r in data.get("redirects") or []:
        old, target = str(r.get("old_id") or ""), by_id.get(str(r.get("new_id")))
        if target and ID_RE.match(old) and old not in by_id:
            (web / "show" / f"{old}.html").write_text(forward_page(target), encoding="utf-8")
            forwards += 1
    # The site only shares a show's own address once that page exists
    (web / "show" / "index.json").write_text(json.dumps([str(e["id"]) for e in events]), encoding="utf-8")

    for v in places.directory:
        (web / "venue" / f"{v['slug']}.html").write_text(
            venue_page(v, by_listed.get(v["slug"], []), version), encoding="utf-8")

    guides = build_guides(web, upcoming, now, version)
    week_shows = prerender_week(web, upcoming, now)

    built = now.date().isoformat()
    entries = [("/", None), ("/week.html", built), ("/venues.html", None), ("/submit.html", None)]
    entries += [(f"/{slug}.html", built) for slug in guides]
    entries += [(f"/venue/{v['slug']}.html", None) for v in places.directory]
    entries += [(f"/show/{e['id']}.html", e.get("updated_at")) for e in upcoming]
    (web / "sitemap.xml").write_text(sitemap(entries), encoding="utf-8")

    return {"show_pages": len(events), "upcoming": len(upcoming), "with_event_data": with_data,
            "without_street_address": sum(1 for e in upcoming if not places.address(e)[0]),
            "cancelled": sum(1 for e in upcoming if e["status"] == "cancelled"),
            "forwards": forwards, "venue_pages": len(places.directory), "sitemap_urls": len(entries),
            "week_prerendered": week_shows, **{f"guide_{k.replace('-', '_')}": n for k, n in guides.items()}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--web", default="web", type=Path)
    ap.add_argument("--data", type=Path, help="JSON file with events, venues and artists, instead of the database")
    ap.add_argument("--version", default="", help="stamped on scripts and styles")
    args = ap.parse_args(argv)
    now = datetime.now(TZ)
    data = json.loads(args.data.read_text(encoding="utf-8")) if args.data else load_live(args.web, now)
    stats = build(args.web, data, now, args.version[:8])
    print(" ".join(f"{k}={v}" for k, v in stats.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())

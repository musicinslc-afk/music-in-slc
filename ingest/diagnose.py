"""Diagnose sources from GitHub Actions: fetch pages, render JavaScript ones, list the requests
they make, and dry-run chosen scrapers. Results go to Actions annotations so they can be read
from the API without downloading logs.

    python diagnose.py --url https://example.com/events --render
    python diagnose.py --scrape soundwell
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import traceback

from slclive import fetch
from slclive.sources import jsonld


def notice(title: str, text: str) -> None:
    # Annotations hold about 4,000 characters, so long output goes out in numbered parts
    chunks = [text[i:i + 3900] for i in range(0, min(len(text), 3900 * 5), 3900)] or [""]
    for n, chunk in enumerate(chunks, 1):
        body = chunk.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::notice title={title} ({n}/{len(chunks)})::{body}")


def body_markup(html: str, start: str | None) -> str:
    """The page body with scripts, styles and attributes other than href/class removed."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "head", "link", "meta", "iframe"]):
        t.decompose()
    for t in soup.find_all(True):
        t.attrs = {k: v for k, v in t.attrs.items() if k in ("href", "class", "datetime")}
    text = re.sub(r"\n\s*\n+", "\n", str(soup.body or soup))
    if start and start in text:
        text = text[text.index(start) - 300:]
    return text


START: str | None = None
LINKS: str | None = None


def check_url(url: str, render: bool) -> None:
    out = []
    try:
        allowed = fetch._allowed(url)
        out.append(f"robots allows: {allowed}")
        r = fetch._get(url, timeout=30)
        out.append(f"status {r.status_code}, {len(r.text)} chars, type {r.headers.get('content-type')}")
        out.append(f"json-ld events: {len(jsonld.parse(r.text, url, source='diag'))}")
        if LINKS:
            from bs4 import BeautifulSoup
            from urllib.parse import urljoin
            hrefs = sorted({urljoin(url, a["href"]) for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True)
                            if re.search(LINKS, a["href"])})
            out.append(f"--- {len(hrefs)} links ---\n" + "\n".join(hrefs))
        elif "json" in (r.headers.get("content-type") or "") or r.text.lstrip()[:1] in "[{":
            out.append("--- json ---\n" + r.text[:16000])
        elif not render:
            out.append("--- body ---\n" + body_markup(r.text, START)[:16000])
    except Exception as e:
        out.append(f"fetch error: {type(e).__name__}: {e}")
    if render:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                b = p.chromium.launch()
                page = b.new_page(user_agent=fetch.settings.USER_AGENT)
                reqs = []
                page.on("request", lambda q: reqs.append(f"{q.resource_type} {q.method} {q.url[:300]}"))
                page.goto(url, wait_until="networkidle", timeout=60000)
                html = page.content()
                b.close()
            interesting = [q for q in reqs if q.split()[0] in ("xhr", "fetch", "document")
                           or (q.split()[0] == "script" and not re.search(r"squarespace|google|facebook|tiktok|gstatic", q))]
            out.append("--- requests ---\n" + "\n".join(interesting[:120]))
            out.append(f"--- rendered: {len(html)} chars, json-ld events {len(jsonld.parse(html, url, source='diag'))} ---")
            from slclive.sources.venue_page import page_text
            out.append(body_markup(html, START)[:12000])
        except Exception:
            out.append("render error:\n" + traceback.format_exc()[-2000:])
    notice(url[:80], "\n".join(out))


GREP: str | None = None


def scrape(slug: str) -> None:
    env = dict(os.environ, DRY_RUN="1")
    p = subprocess.run([sys.executable, "run_scrapers.py", "--only", slug], env=env,
                       capture_output=True, text=True, timeout=900)
    lines = []
    for ln in p.stdout.splitlines():
        try:   # one compact line per show
            d = __import__("json").loads(ln)
            ln = f"{d['starts_at'][:16]} {d['title'][:60]} | {d.get('venue_name')} [{d.get('status')}] {','.join(d.get('genres') or [])}"
        except ValueError:
            pass
        lines.append(ln)
    if GREP:
        lines = [ln for ln in lines if re.search(GREP, ln, re.I)]
    text = f"{len(p.stdout.splitlines())} shows, {len(lines)} matching\n" + "\n".join(lines)[-14000:] \
        + "\n--- stderr ---\n" + p.stderr[-3000:]
    notice(f"scrape {slug}", text)


def db_report() -> None:
    """Upcoming shows per venue and status, plus the latest run of each source."""
    from collections import Counter
    from datetime import datetime
    from slclive.db import DB
    from slclive.normalize import TZ
    db = DB(dry_run=False)
    rows, offset = [], 0
    while True:
        page = db._get("events", {"select": "venue_name,status,sources", "starts_at": f"gte.{datetime.now(TZ).isoformat()}",
                                  "limit": 1000, "offset": offset})
        rows += page
        if len(page) < 1000:
            break
        offset += 1000
    c = Counter((r["venue_name"], r["status"]) for r in rows)
    lines = [f"{n:4} {v} [{st}]" for (v, st), n in sorted(c.items(), key=lambda x: x[0][0].lower())]
    runs = db._get("source_runs", {"select": "source,ok,found,inserted,error,ran_at", "order": "ran_at.desc", "limit": 400})
    seen, rl = set(), []
    for r in runs:
        if r["source"] in seen:
            continue
        seen.add(r["source"])
        rl.append(f"{r['source']}: ok={r['ok']} found={r['found']} new={r['inserted']} {r['ran_at'][:16]} {(r['error'] or '')[:150]}")
    notice("db", f"{len(rows)} upcoming\n" + "\n".join(lines) + "\n--- latest runs ---\n" + "\n".join(sorted(rl)))


def db_venue(name: str) -> None:
    """Every upcoming show stored for one venue, with its sources and fingerprint."""
    from datetime import datetime
    from slclive.db import DB
    from slclive.normalize import TZ
    rows = DB(dry_run=False)._get("events", {
        "select": "starts_at,title,status,sources,fingerprint", "venue_name": f"eq.{name}",
        "starts_at": f"gte.{datetime.now(TZ).isoformat(timespec='seconds')}", "order": "starts_at.asc", "limit": 500})
    notice(f"venue {name}", "\n".join(f"{r['starts_at'][:16]} [{r['status']}] {r['title'][:50]} | "
                                      f"{','.join(r['sources'] or [])} | {r['fingerprint']}" for r in rows))


def db_title(pattern: str) -> None:
    """Every show from two days ago on whose title matches (case-insensitive), with sources and links."""
    from datetime import datetime, timedelta
    from slclive.db import DB
    from slclive.normalize import TZ
    rows = DB(dry_run=False)._get("events", {
        "select": "starts_at,title,venue_name,city,status,sources,fingerprint,source_url,ticket_url,description",
        "title": f"ilike.*{pattern}*",
        "starts_at": f"gte.{(datetime.now(TZ) - timedelta(days=2)).isoformat(timespec='seconds')}", "order": "starts_at.asc", "limit": 200})
    notice(f"title {pattern}", "\n".join(
        f"{r['starts_at'][:16]} [{r['status']}] {r['title'][:60]} @ {r['venue_name']} ({r.get('city')}) | "
        f"{','.join(r['sources'] or [])} | {r['fingerprint']} | {r.get('source_url')} | {r.get('ticket_url')} | "
        f"{(r.get('description') or '')[:160]}" for r in rows) or "none")


def dupes() -> None:
    """What the merge would fold together now, and what it leaves for a person to judge. Writes nothing."""
    from slclive.db import DB, _night, possible_duplicates, same_show
    rows = [{**r, "fingerprint": fp} for fp, r in DB(dry_run=False)._load_existing().items() if r.get("status") == "published"]
    nights: dict[str, list[dict]] = {}
    for r in rows:
        nights.setdefault(_night(r["fingerprint"]), []).append(r)
    line = lambda a, b: f"{a['starts_at'][:16]} {a['venue_name']}: {a['title'][:70]} [{','.join(a['sources'] or [])}] <> {b['title'][:70]} [{','.join(b['sources'] or [])}] {b['starts_at'][11:16]}"
    merges = [line(a, b) for g in nights.values() for i, a in enumerate(g) for b in g[i + 1:] if same_show(a, b)]
    left = [line(a, b) for a, b in possible_duplicates(rows)]
    from datetime import datetime
    from slclive.db import SAME_SHOW_MINUTES, _event_pages, _minutes_apart
    from slclive.normalize import false_free, start_after_doors
    at = lambda r, k: datetime.fromisoformat(r[k]) if r.get(k) else None
    early = [f"{r['starts_at'][:16]} doors {r['doors_at'][11:16]} {r['venue_name']}: {r['title'][:70]}" for r in rows
             if start_after_doors(at(r, "starts_at"), at(r, "doors_at"))]
    free = [f"{r['starts_at'][:16]} {r['venue_name']}: {r['title'][:70]} {r['ticket_url']}" for r in rows
            if false_free(r.get("ticket_url"), r.get("price_min"), r.get("is_free"), r.get("sources"))]
    moved = [line(a, b) for g in nights.values() for i, a in enumerate(g) for b in g[i + 1:]
             if len(a["sources"] or []) == 1 and a["sources"] == b["sources"] and _event_pages(a) & _event_pages(b)
             and _minutes_apart(a["starts_at"], b["starts_at"]) > SAME_SHOW_MINUTES]
    for name, found in (("start before doors", early), ("wrongly free", free), ("one page, two times", moved)):
        notice(name, f"{len(found)}\n" + "\n".join(found))
    notice("would merge", f"{len(rows)} published, {len(merges)} pairs\n" + "\n".join(merges))
    notice("possible", f"{len(left)} pairs\n" + "\n".join(left))


def band_links() -> None:
    """How many performers on upcoming shows have each kind of link. Writes nothing."""
    from collections import Counter
    from datetime import datetime
    from slclive.db import DB
    from slclive.links import artist_key
    from slclive.normalize import TZ
    db = DB(dry_run=False)
    known, now = db.artists(), datetime.now(TZ)
    rows = sorted((r for r in db._load_existing().values() if r.get("status") == "published"
                   and datetime.fromisoformat(r["starts_at"]) >= now), key=lambda r: r["starts_at"])
    heads, supports, shows = {}, {}, Counter()
    for r in rows:
        acts = r.get("artists") or [r["title"]]
        for i, name in enumerate(acts):
            k = artist_key(name)
            if k:
                (heads if i == 0 else supports).setdefault(k, name)
        shows["total"] += 1
        a = known.get(artist_key(acts[0])) or {}
        shows["headliner linked"] += bool(a.get("homepage") or a.get("links"))
    supports = {k: v for k, v in supports.items() if k not in heads}
    out = [f"shows {dict(shows)}"]
    for label, group in (("headliners", heads), ("support only", supports)):
        c, src, missing = Counter(), Counter(), []
        for k, name in group.items():
            a = known.get(k) or {}
            kinds = set(a.get("links") or {}) | ({"homepage"} if a.get("homepage") else set())
            c.update(kinds)
            c["any"] += bool(kinds)
            c["website+spotify+instagram"] += {"homepage", "spotify", "instagram"} <= kinds
            c["utah"] += bool(a.get("utah"))
            c["looked up, nothing"] += bool(not kinds and a.get("checked_at"))
            c["never looked up"] += bool(not kinds and not a.get("checked_at"))
            if kinds:
                src[(a.get("source") or "?").split(":")[0]] += 1
            else:
                missing.append(name)
        out.append(f"{label}: {len(group)} acts {dict(c.most_common())} from {dict(src.most_common())}")
        out.append("  soonest without links: " + " | ".join(m[:40] for m in missing[:60]))
    notice("band links", "\n".join(out))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", action="append", default=[])
    ap.add_argument("--render", action="store_true")
    ap.add_argument("--scrape", action="append", default=[])
    ap.add_argument("--grep", help="with --scrape, keep only output lines matching this pattern")
    ap.add_argument("--db", action="store_true", help="report what the database holds")
    ap.add_argument("--venue", action="append", default=[], help="list stored upcoming shows for this venue name")
    ap.add_argument("--title", action="append", default=[], help="list stored upcoming shows whose title matches")
    ap.add_argument("--links", help="list the page's links matching this pattern instead of its markup")
    ap.add_argument("--start", help="show page markup from the first occurrence of this text")
    ap.add_argument("--dupes", action="store_true", help="pairs the merge would fold, and same-time pairs it leaves alone")
    ap.add_argument("--band-links", action="store_true", help="how many performers on upcoming shows have each kind of link")
    a = ap.parse_args()
    global START, GREP, LINKS
    START, GREP, LINKS = a.start, a.grep, a.links
    for u in a.url:
        check_url(u, a.render)
    for s in a.scrape:
        scrape(s)
    if a.db:
        db_report()
    if a.dupes:
        dupes()
    if a.band_links:
        band_links()
    for v in a.venue:
        db_venue(v)
    for t in a.title:
        db_title(t)


if __name__ == "__main__":
    main()

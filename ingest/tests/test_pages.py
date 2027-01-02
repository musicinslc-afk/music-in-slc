"""Tests for build_pages.py. Standard library only, so the publish job can run them."""
import json
import re
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ingest"))

import build_pages as bp  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=bp.TZ)
NASTY = 'Bad </script><script>alert(1)</script> "Band" & <b>Co</b>'


def event(n, **over):
    row = {
        "id": f"00000000-0000-0000-0000-{n:012d}", "title": f"Band {n}", "artists": [f"Band {n}", "Opener"],
        "venue_id": "v1", "venue_name": "Kilby Court", "city": "Salt Lake City",
        "starts_at": (NOW + timedelta(days=n)).astimezone(bp.timezone.utc).isoformat(), "doors_at": None,
        "price_min": 15, "price_max": None, "is_free": False, "age_restriction": "all_ages", "genres": ["indie"],
        "ticket_url": f"https://tickets.example.com/e/{n}", "image_url": "https://img.example.com/a.jpg",
        "image_kind": "flyer", "status": "published", "description": None, "updated_at": "2026-11-27T10:00:00+00:00",
    }
    row.update(over)
    return row


class Scripts(HTMLParser):
    """Every <script> as (type, src, text), the way a browser would split the page."""

    def __init__(self, html):
        super().__init__()
        self.found, self._open = [], None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            a = dict(attrs)
            self._open = [a.get("type"), a.get("src"), ""]

    def handle_data(self, data):
        if self._open:
            self._open[2] += data

    def handle_endtag(self, tag):
        if tag == "script" and self._open:
            self.found.append(tuple(self._open))
            self._open = None


def block(html, kind):
    return [json.loads(text) for type_, _, text in Scripts(html).found if type_ == kind]


class TestPages(unittest.TestCase):
    def setUp(self):
        self.web = Path(tempfile.mkdtemp())
        for name in ("venues.json", "genres.json"):
            shutil.copy(ROOT / "web" / name, self.web / name)
        self.addCleanup(shutil.rmtree, self.web)

    def build(self, events, venues=None, artists=None):
        rows = venues if venues is not None else [
            {"id": "v1", "name": "Kilby Court", "address": "748 W Kilby Ct", "city": "Salt Lake City"}]
        return bp.build(self.web, {"events": events, "venues": rows, "artists": artists or []}, NOW,
                        "abc12345", min_upcoming=1)

    def page(self, e):
        return (self.web / "show" / f"{e['id']}.html").read_text()

    def test_event_data_has_what_google_requires(self):
        e = event(1)
        self.build([e])
        (data,) = block(self.page(e), "application/ld+json")
        self.assertEqual(data["@type"], "MusicEvent")
        self.assertEqual(data["name"], "Band 1")
        self.assertEqual(data["startDate"], "2026-11-29T12:00:00-07:00")
        self.assertEqual(data["location"]["address"]["streetAddress"], "748 W Kilby Ct")
        self.assertEqual(data["offers"], {"@type": "Offer", "url": e["ticket_url"], "price": 15, "priceCurrency": "USD"})
        html = self.page(e)
        self.assertIn(f'<link rel="canonical" href="https://musicinslc.com/show/{e["id"]}.html">', html)
        self.assertIn('<meta property="og:image" content="https://img.example.com/a.jpg">', html)
        self.assertIn('src="plans.js?v=abc12345"', html)

    def test_daylight_time_offset(self):
        e = event(1, starts_at="2027-07-04T02:00:00+00:00")
        self.build([e])
        self.assertEqual(block(self.page(e), "application/ld+json")[0]["startDate"], "2027-07-03T20:00:00-06:00")

    def test_no_street_address_means_no_event_data(self):
        e = event(1, venue_id=None, venue_name="Somebody's Basement")
        stats = self.build([e], venues=[])
        self.assertEqual(block(self.page(e), "application/ld+json"), [])
        self.assertEqual((stats["with_event_data"], stats["without_street_address"]), (0, 1))

    def test_hostile_text_stays_text(self):
        e = event(1, title=NASTY, artists=[NASTY], venue_name=NASTY, description=NASTY, venue_id="v1",
                  ticket_url="javascript:alert(1)", image_url='https://x.example/a.jpg" onload="alert(1)')
        self.build([e], artists=[{"key": bp.artist_key(NASTY), "homepage": "javascript:alert(2)", "links": {}}])
        html = self.page(e)
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("javascript:alert(1)\"", html.split('id="show-data"')[0])
        self.assertNotIn('href="javascript', html)
        self.assertNotIn('onload="alert', html)
        kinds = [(t, s) for t, s, _ in Scripts(html).found]
        self.assertEqual([k for k in kinds if k[1] is None],
                         [("application/ld+json", None), ("application/json", None)])
        self.assertEqual(block(html, "application/json")[0]["title"], NASTY)

    def test_bad_ids_never_become_files(self):
        stats = self.build([event(1), event(2, id="../../evil")])
        self.assertEqual(stats["show_pages"], 1)

    def test_cancelled_and_past(self):
        gone = event(1, status="cancelled")
        old = event(2, starts_at=(NOW - timedelta(days=3)).isoformat())
        live = event(3)
        self.build([gone, old, live])
        self.assertTrue(block(self.page(gone), "application/ld+json")[0]["eventStatus"].endswith("EventCancelled"))
        self.assertNotIn("data-out", self.page(gone))
        self.assertIn("data-out>Tickets</a>", self.page(live))
        self.assertIn("This show has passed", self.page(old))
        self.assertIn('content="noindex"', self.page(old))
        self.assertEqual(block(self.page(old), "application/ld+json"), [])
        urls = [u.text for u in ET.parse(self.web / "sitemap.xml").iter() if u.tag.endswith("loc")]
        self.assertIn(f"https://musicinslc.com/show/{live['id']}.html", urls)
        self.assertNotIn(f"https://musicinslc.com/show/{old['id']}.html", urls)

    def test_venue_pages_and_index(self):
        events = [event(n) for n in range(1, 4)]
        self.build(events)
        venue = (self.web / "venue" / "kilby-court.html").read_text()
        for e in events:
            self.assertIn(f'href="show/{e["id"]}.html"', venue)
        self.assertIn('href="venue/kilby-court.html"', self.page(events[0]))
        self.assertEqual(sorted(json.loads((self.web / "show" / "index.json").read_text())),
                         sorted(e["id"] for e in events))
        directory = json.loads((self.web / "venues.json").read_text())["venues"]
        for v in directory:
            self.assertTrue((self.web / "venue" / f"{v['slug']}.html").exists(), v["slug"])

    def test_every_show_has_a_calendar_file(self):
        e = event(1, title="Salt, Lake; Band\nLive " + "é" * 80, starts_at="2026-12-05T03:00:00+00:00")
        self.build([e])
        raw = (self.web / "show" / f"{e['id']}.ics").read_bytes()
        self.assertTrue(all(len(line) <= 75 for line in raw.split(b"\r\n")))
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        text = raw.decode().replace("\r\n ", "")
        for line in ("DTSTART:20261205T030000Z", "DTEND:20261205T060000Z", "LOCATION:Kilby Court\\, Salt Lake City",
                     "SUMMARY:Salt\\, Lake\\; Band\\nLive " + "é" * 80):
            self.assertIn(line + "\r\n", text)

    def test_removed_shows_lose_their_pages(self):
        self.build([event(1), event(2)])
        self.build([event(1)])
        self.assertFalse((self.web / "show" / f"{event(2)['id']}.html").exists())

    def test_merged_listing_forwards(self):
        kept, other = event(1, title=NASTY), event(2)
        gone = {**event(3)}
        data = {"events": [kept, other], "venues": [], "artists": [], "redirects": [
            {"old_id": gone["id"], "new_id": kept["id"]},          # merged
            {"old_id": other["id"], "new_id": kept["id"]},         # still has its own page
            {"old_id": "../x", "new_id": kept["id"]},              # not an id
            {"old_id": event(4)["id"], "new_id": event(5)["id"]}]}  # target isn't public
        self.assertEqual(bp.build(self.web, data, NOW, "abc12345", min_upcoming=1)["forwards"], 1)
        page = self.page(gone)
        self.assertIn(f'content="0; url=/show/{kept["id"]}.html"', page)
        self.assertIn(f'<link rel="canonical" href="https://musicinslc.com/show/{kept["id"]}.html">', page)
        self.assertNotIn("<script", page)
        self.assertIn("Band 2", self.page(other))
        self.assertFalse((self.web / "show" / f"{event(4)['id']}.html").exists())
        self.assertNotIn(gone["id"], (self.web / "sitemap.xml").read_text() + (self.web / "show" / "index.json").read_text())

    def test_too_few_shows_stops_the_publish(self):
        with self.assertRaises(SystemExit):
            bp.build(self.web, {"events": [event(1)], "venues": [], "artists": []}, NOW)

    def test_homepage_ticket_link_is_not_an_offer(self):
        e = event(1, ticket_url="https://venue.example.com/")
        self.build([e])
        self.assertNotIn("offers", block(self.page(e), "application/ld+json")[0])

    def test_utah_badge_and_last_confirmed(self):
        local = event(1, last_seen_at="2026-11-27T10:00:00+00:00", sources=["venue:kilby-court"])
        form = event(2, artists=["Away Band"], title="Away Band",
                     last_seen_at="2026-11-27T10:00:00+00:00", sources=["submission"])
        self.build([local, form], artists=[{"key": bp.artist_key("Band 1"), "homepage": None, "links": {}, "utah": True}])
        self.assertEqual(self.page(local).count('class="utah-badge"'), 1)
        self.assertIn(">LOCAL</text>", self.page(local))
        self.assertIn("Last confirmed Nov 27", self.page(local))
        self.assertIn('class="sp-report"', self.page(local))
        self.assertIn('src="report.js?v=abc12345"', self.page(local))
        self.assertNotIn("utah-badge", self.page(form))
        self.assertNotIn("Last confirmed", self.page(form))
        venue = (self.web / "venue" / "kilby-court.html").read_text()
        self.assertIn('data-venue-slot="kilby-court"', venue)
        self.assertIn('src="venuepage.js?v=abc12345"', venue)

    def test_show_lists(self):
        at = lambda d, h: (datetime(2026, 11, 28, h, tzinfo=bp.TZ) + timedelta(days=d)).astimezone(bp.timezone.utc).isoformat()
        tonight = event(1, starts_at=at(0, 20), title=NASTY)
        sunday = event(2, starts_at=at(1, 20), is_free=True, price_min=0)
        monday = event(3, starts_at=at(2, 20), age_restriction="21_plus")
        nye = event(4, starts_at=datetime(2026, 12, 31, 21, tzinfo=bp.TZ).astimezone(bp.timezone.utc).isoformat())
        gone = event(5, starts_at=at(0, 20), status="cancelled")
        stats = self.build([tonight, sunday, monday, nye, gone])
        read = lambda slug: (self.web / f"{slug}.html").read_text()
        self.assertEqual((stats["guide_tonight"], stats["guide_this_weekend"], stats["guide_free"],
                          stats["guide_all_ages"], stats["guide_new_years_eve"]), (1, 2, 1, 2, 1))
        self.assertIn(f'show/{tonight["id"]}.html', read("tonight"))
        self.assertNotIn("<script>alert", read("tonight"))
        self.assertNotIn(f'show/{gone["id"]}.html', read("tonight"))
        self.assertIn(f'show/{sunday["id"]}.html', read("this-weekend"))
        self.assertNotIn(f'show/{monday["id"]}.html', read("this-weekend"))
        self.assertNotIn(f'show/{monday["id"]}.html', read("all-ages"))
        self.assertIn("Eve 2026 in Salt Lake City", read("new-years-eve"))
        self.assertIn('href="new-years-eve.html"', read("tonight"))
        self.assertNotIn('href="new-years-eve.html"', read("tonight").split("site-footer")[1])
        self.assertIn('class="guide-signup" data-weekly-email hidden', read("tonight"))
        self.assertIn('<link rel="canonical" href="https://musicinslc.com/free.html">', read("free"))
        locs = [el.text for el in ET.parse(self.web / "sitemap.xml").getroot().iter() if el.tag.endswith("loc")]
        for slug in ("tonight", "this-weekend", "free", "all-ages", "new-years-eve"):
            self.assertIn(f"https://musicinslc.com/{slug}.html", locs)

    def test_empty_list_still_gets_a_page(self):
        self.build([event(3, age_restriction="21_plus")])
        self.assertIn("Nothing is listed yet", (self.web / "tonight.html").read_text())

    def test_weekend_is_the_coming_one_midweek(self):
        thu = datetime(2026, 12, 24, 9, tzinfo=bp.TZ)
        self.assertEqual([d.day for d in bp.weekend_days(thu)], [25, 26, 27])
        sun = datetime(2026, 12, 27, 9, tzinfo=bp.TZ)
        self.assertEqual([d.day for d in bp.weekend_days(sun)], [25, 26, 27])

    def test_week_page_is_prerendered(self):
        shutil.copy(ROOT / "web" / "week.html", self.web / "week.html")
        e = event(1)
        stats = self.build([e, event(9)])
        html = (self.web / "week.html").read_text()
        self.assertNotIn("Loading shows…", html)
        self.assertIn(f'show/{e["id"]}.html', html)
        self.assertNotIn(f'show/{event(9)["id"]}.html', html)
        self.assertEqual(stats["week_prerendered"], 1)

    def test_link_labels(self):
        for url, label in {"https://www.ticketmaster.com/event/1": "Tickets", "https://slc.ticketsauce.com/e/x": "Tickets",
                           "https://tickets.example.com/e/1": "Tickets", "https://ma.to/event/x": "Event page",
                           "https://notaxs.com/x": "Event page", "https://www.facebook.com/events/1": "Event page"}.items():
            self.assertEqual(bp.link_label(url), label, url)

    def test_labels_match_the_site(self):
        self.assertEqual(bp.price_label({"price_min": 0}), "Free")
        self.assertEqual(bp.price_label({"price_min": 25, "price_max": 35}), "$25–35")
        self.assertEqual(bp.time_label(datetime(2026, 1, 1, 19, 30)), "7:30pm")
        self.assertEqual(bp.time_label(datetime(2026, 1, 1, 0, 0)), "12am")


if __name__ == "__main__":
    unittest.main()

"""Run with:  python -m unittest discover -s tests   (or pytest, if installed)."""
import os
import sys
import unittest
from unittest import mock
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
os.environ.setdefault("DRY_RUN", "1")

from slclive.db import DB, same_show  # noqa: E402
from slclive.genres import map_genres  # noqa: E402
from slclive import enrich  # noqa: E402
from slclive.db import replaces_default  # noqa: E402
from slclive.models import Show  # noqa: E402
from slclive.normalize import TZ, Venue, headliner_key, load_venues, match_venue, parse_dt, resolve, split_artists  # noqa: E402
import json  # noqa: E402

from slclive.sources import jsonld, krcl, listing, seatgeek, stateroom, ticketmaster, ticketsauce  # noqa: E402
from slclive.sources.venue_parsers import event_calendar_app, gcal_links, hogwallow, next_date, parse_clock, recurring, soundwell, wix_events  # noqa: E402
from slclive import music_filter  # noqa: E402
from slclive.sources import mato  # noqa: E402
from slclive import coverage  # noqa: E402
from datetime import date, timedelta  # noqa: E402
import run_email  # noqa: E402
import run_digest  # noqa: E402


class TestJsonLd(unittest.TestCase):
    def setUp(self):
        html = (HERE / "fixtures" / "venue_jsonld.html").read_text()
        self.shows = jsonld.parse(html, "https://kilbycourt.com/", "venue:kilby-court", default_venue="Kilby Court")

    def test_finds_events_and_skips_dateless(self):
        self.assertEqual(len(self.shows), 2)

    def test_fields(self):
        s = self.shows[0]
        self.assertEqual(s.artists, ["Sun Valley Static", "Paper Kites Local", "Junebug"])
        self.assertEqual(s.price_min, 18.0)
        self.assertEqual(s.ticket_url, "https://kilbycourt.com/tickets/sun-valley-static")
        self.assertEqual(s.age_restriction, "all_ages")
        self.assertEqual(s.doors_at.hour, 18)
        self.assertEqual(s.starts_at.tzinfo.key if hasattr(s.starts_at.tzinfo, "key") else "", "America/Denver")

    def test_cancelled_and_price_range(self):
        s = self.shows[1]
        self.assertTrue(s.cancelled)
        self.assertEqual((s.price_min, s.price_max), (22.0, 25.0))


class TestMicrodata(unittest.TestCase):
    def setUp(self):
        html = (HERE / "fixtures" / "24tix_event.html").read_text()
        url = "https://www.24tix.com/event/bwdgcmgicrc77lh5edang63i4y"
        self.shows = jsonld.parse(html, url, "venue:kilby-court")

    def test_reads_main_event_and_skips_sidebar_teasers(self):
        self.assertEqual(len(self.shows), 1)
        s = self.shows[0]
        self.assertEqual(s.title, "Kilby Court Halloween")
        self.assertEqual(s.artists, ["Kilby Court Halloween", "BLEACHER BABE", "Stage Fright", "CAMO"])
        self.assertEqual(s.starts_at.astimezone(TZ).strftime("%Y-%m-%d %H:%M"), "2026-10-23 19:00")

    def test_venue_price_age(self):
        s = self.shows[0]
        self.assertEqual(s.venue_name, "Kilby Court")
        self.assertEqual(s.city, "Salt Lake City")
        self.assertEqual((s.price_min, s.price_max), (12.15, 13.99))
        self.assertEqual(s.age_restriction, "all_ages")
        self.assertEqual(s.ticket_url, "https://www.24tix.com/event/bwdgcmgicrc77lh5edang63i4y")
        self.assertIsNone(s.description)  # venue rules are not a show description

    def test_event_links_are_deduplicated(self):
        from slclive.sources import venue_page
        html = ('<a href="https://www.24tix.com/event/abc123">x</a><a href="https://www.24tix.com/events/abc123">y</a>'
                '<a href="https://www.axs.com/events/1/z">z</a><a href="/about">a</a>')
        self.assertEqual(venue_page.event_links(html, "https://kilbycourt.com/"),
                         ["https://www.24tix.com/event/abc123"])

    def test_passes_are_not_shows(self):
        s = Show(title="Golden Ticket 2027", starts_at=parse_dt("2027-01-01"),
                 venue_name="Various Locations in Downtown SLC", source="x")
        self.assertIsNone(resolve(s))


class TestScheduleImages(unittest.TestCase):
    PAGE = """<html><body><header><img src="/hdr.jpg"></header>
      <img src="/media/logo.png"><img src="data:image/png;base64,AA">
      <img src="/small.jpg" srcset="/a-400.jpg 400w, /a-1200.jpg 1200w" alt="December lineup">
      <img data-src="/lazy.webp"><img src="/icon-cart.png"></body></html>"""

    def test_image_urls_skip_logos_and_prefer_large_srcset(self):
        from slclive.sources import venue_page
        self.assertEqual(venue_page.image_urls(self.PAGE, "https://bar.example/live/"),
                         ["https://bar.example/a-1200.jpg", "https://bar.example/lazy.webp"])

    def test_schedule_images_keep_large_images_only(self):
        from slclive.sources import venue_page

        def fake_get(url, **kw):
            r = mock.Mock()
            r.headers = {"content-type": "image/jpeg"}
            r.content = b"x" * (200_000 if "1200" in url else 1_000)
            return r
        with mock.patch.object(venue_page.fetch, "get", side_effect=fake_get):
            images = venue_page.schedule_images(self.PAGE, "https://bar.example/")
        self.assertEqual([len(d) for _, d in images], [200_000])

    def test_poster_shows_have_no_flyer(self):
        from slclive.sources import venue_page
        from slclive.normalize import Venue
        v = Venue(slug="bar", name="Bar", calendar_urls=["https://bar.example/"], schedule_images=True)
        show = Show(title="Band", artists=["Band"], starts_at=datetime.now(TZ) + timedelta(days=5),
                    venue_name="Bar", source="venue:bar", flyer_index=1)
        page = mock.Mock(text="<html><body><p>Live music this month</p></body></html>")
        with mock.patch.object(venue_page.fetch, "get", return_value=page), \
             mock.patch.object(venue_page, "schedule_images", return_value=[("image/jpeg", b"x")]), \
             mock.patch.object(venue_page.ai_extract, "available", return_value=True), \
             mock.patch.object(venue_page.ai_extract, "extract", return_value=[show]) as extract:
            result = venue_page.scrape(v, lambda s: None)
        self.assertEqual(extract.call_args.kwargs["images"], [("image/jpeg", b"x")])
        self.assertEqual(result.shows[0].flyer_index, 0)
        self.assertEqual(result.method, "ai (1 schedule images)")


class TestCalendarFeed(unittest.TestCase):
    def setUp(self):
        from slclive.sources import ics
        self.shows = ics.parse((HERE / "fixtures" / "24tix_calendar.ics").read_text(), "feed:24tix")

    def test_reads_upcoming_events_despite_malformed_header(self):
        self.assertEqual([s.title for s in self.shows],
                         ["The Black Angels", "Bayonne - The ‘Filters’ Tour", "Night Market Showcase"])

    def test_room_age_rule_and_time(self):
        s = self.shows[0]
        self.assertEqual(s.venue_name, "Metro Music Hall")
        self.assertEqual(s.age_restriction, "21_plus")
        self.assertEqual(s.starts_at.strftime("%Y-%m-%d %H:%M"), "2099-11-13 19:00")
        self.assertIsNone(s.description)  # 24tix repeats the title as the description

    def test_feed_venues_resolve_and_unknown_ones_are_kept_for_review(self):
        import run_scrapers
        db = DB(dry_run=True)
        resolved = [resolve(s) for s in self.shows]
        self.assertEqual(resolved[0].venue_slug, "metro-music-hall")
        self.assertEqual(resolved[1].artists, ["Bayonne"])
        self.assertIsNone(resolved[2].venue_slug)
        found, _, _ = run_scrapers.store(db, ics_shows := __import__("slclive.sources.ics", fromlist=["parse"]).parse(
            (HERE / "fixtures" / "24tix_calendar.ics").read_text(), "feed:24tix"), list(load_venues()), "feed:24tix",
            dry_run=True, review_unknown_venues=True)
        self.assertEqual(found, 3)
        self.assertEqual([s.status for s in ics_shows], ["published", "published", "pending"])


class TestNormalize(unittest.TestCase):
    def test_split_artists(self):
        self.assertEqual(split_artists("S&S Presents: Mt. Joy with Lily Seabird, Local Natives"),
                         ["Mt. Joy", "Lily Seabird", "Local Natives"])
        self.assertEqual(split_artists("Hall & Oates"), ["Hall & Oates"])
        self.assertEqual(split_artists("Turnstile - Never Enough Tour 2026"), ["Turnstile"])

    def test_headliner_key(self):
        self.assertEqual(headliner_key("The Beths w/ Hand Habits"), "beths")

    def test_venue_aliases(self):
        self.assertEqual(match_venue("The Grand at The Complex SLC - Complex").slug, "the-complex")
        self.assertEqual(match_venue("Utah First Credit Union Amphitheatre (formerly USANA Amphitheatre)").slug,
                         "utah-first-amphitheatre")
        self.assertEqual(match_venue("Urban Lounge").slug, "urban-lounge")
        self.assertIsNone(match_venue("Some Unlisted Room"))
        self.assertEqual(match_venue("Velour Live Music Gallery").slug, "velour")

    def test_venues_match_inside_their_region(self):
        self.assertEqual(match_venue("Egyptian Theatre", city="Ogden").slug, "peerys-egyptian-theater")
        self.assertEqual(match_venue("Egyptian Theatre", city="Park City").slug, "egyptian-theatre-park-city")
        self.assertEqual(match_venue("Egyptian Theatre", city="Salt Lake City").slug, "egyptian-theatre-park-city")
        self.assertEqual(match_venue("Egyptian Theatre").slug, "egyptian-theatre-park-city")
        self.assertIsNone(match_venue("The Break", city="Saratoga Springs"))
        self.assertEqual(match_venue("The Break", city="Murray").slug, "the-break-murray")
        self.assertIsNone(match_venue("The Boiler Room", city="Ogden, UT"))
        self.assertIsNone(match_venue("Outlaw Country Night"))
        self.assertEqual(match_venue("The Speakeasy", city="Salt Lake City").slug, "edison-house")
        self.assertEqual(match_venue("The Speakeasy", city="Provo").slug, "the-speakeasy-provo")
        self.assertEqual(match_venue("The Monarch - Ogden").slug, "the-monarch")
        self.assertIsNone(match_venue("Ogden"))

    def test_namesake_in_another_town_keeps_its_town(self):
        s = resolve(Show(title="Kaleb Harris", starts_at=parse_dt("2026-12-30T20:00:00-07:00"),
                         venue_name="The Break", city="Saratoga Springs", source="x"))
        self.assertIsNone(s.venue_slug)
        self.assertEqual(s.venue_name, "The Break (Saratoga Springs)")

    def test_website_area_filters_use_the_same_towns(self):
        import re
        from slclive import settings
        from pathlib import Path
        js = (Path(__file__).resolve().parents[2] / "web" / "data.js").read_text()
        block = js.split("const AREA_TOWNS = {")[1].split("};")[0]
        for area, towns in re.findall(r"(\w+): \[(.*?)\]", block, re.S):
            self.assertEqual(set(re.findall(r'"([^"]+)"', towns)), settings.REGIONS[area], area)

    def test_utah_county_and_ogden_kept(self):
        for venue, city, slug in (("Velour", "Provo", "velour"), ("Ogden Amphitheatre", "Ogden", "ogden-amphitheater"),
                                  ("A Backyard", "Springville", None)):
            s = resolve(Show(title="Band", starts_at=parse_dt("2026-12-30"), venue_name=venue, city=city, source="x"))
            self.assertEqual((s.city, s.venue_slug), (city, slug))

    def test_bare_date_gets_evening_time(self):
        self.assertEqual(parse_dt("2026-12-01").hour, 19)

    def test_out_of_county_dropped(self):
        s = Show(title="Band", starts_at=parse_dt("2026-12-01"), venue_name="Kenley Amphitheater", city="Layton", source="x")
        self.assertIsNone(resolve(s))

    def test_resolve_fills_venue_and_fingerprint(self):
        s = Show(title="Mt. Joy w/ Lily Seabird", starts_at=parse_dt("2026-12-01T20:00:00-07:00"),
                 venue_name="The State Room", source="x", raw_genres=["Folk", "Indie Rock"])
        s = resolve(s)
        self.assertEqual(s.fingerprint, "the-state-room|2026-12-01|mtjoy")
        self.assertEqual(s.age_restriction, "21_plus")
        self.assertEqual(s.genres[0], "folk")

    def test_resolve_corrects_known_band_name_typos(self):
        s = Show(title="Marmalde Chill", starts_at=parse_dt("2026-12-12T21:00:00-07:00"),
                 venue_name="Lake Effect", source="x")
        s = resolve(s)
        self.assertEqual(s.title, "Marmalade Chill")
        self.assertEqual(s.artists, ["Marmalade Chill"])
        self.assertTrue(s.fingerprint.endswith("|marmaladechill"))


class TestGenres(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(map_genres(["Hip-Hop/Rap"]), ["hiphop"])
        self.assertIn("electronic", map_genres(["Dance/Electronic"]))
        self.assertEqual(map_genres(["Dancehall"]), ["world"])
        self.assertEqual(map_genres(["Metalcore", "Rock"]), ["metal", "rock"])
        self.assertEqual(map_genres(["undefined"]), [])

    def test_short_keywords_need_word_boundary(self):
        self.assertNotIn("hiphop", map_genres(["Grapefruit Moon"]))


class TestTicketmaster(unittest.TestCase):
    def test_mapping(self):
        e = {
            "name": "Evanescence", "url": "https://tm.example/e/1",
            "dates": {"start": {"dateTime": "2027-07-25T01:00:00Z"}, "status": {"code": "onsale"}},
            "classifications": [{"genre": {"name": "Rock"}, "subGenre": {"name": "Alternative Rock"}}],
            "priceRanges": [{"min": 39.5, "max": 129}],
            "_embedded": {"venues": [{"name": "Utah First Credit Union Amphitheatre", "city": {"name": "West Valley City"}}],
                          "attractions": [{"name": "Evanescence"}]},
            "images": [{"url": "a.jpg", "width": 100, "ratio": "4_3"}, {"url": "b.jpg", "width": 1024, "ratio": "16_9"}],
        }
        s = ticketmaster._to_show(e)
        self.assertEqual(s.starts_at.astimezone(TZ).strftime("%Y-%m-%d %H:%M"), "2027-07-24 19:00")
        self.assertEqual(s.image_url, "b.jpg")
        s = resolve(s)
        self.assertEqual(s.venue_slug, "utah-first-amphitheatre")
        self.assertIn("indie", s.genres)


class TestEmail(unittest.TestCase):
    def test_html_email_keeps_links_and_images(self):
        msg = EmailMessage()
        msg["Subject"] = "Show at Diabolical Records Friday"
        msg.set_content("plain fallback")
        msg.add_alternative('<p>Free show! <a href="https://tix.example/1">RSVP</a></p>', subtype="html")
        msg.add_attachment(b"\x89PNG" + b"0" * 5000, maintype="image", subtype="png", filename="flyer.png")
        text, images = run_email.message_parts(msg)
        self.assertIn("plain fallback", text)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0][0], "image/png")

    def test_trusted_senders(self):
        run_email.settings.TRUSTED_SENDERS[:] = ["@thestateroompresents.com", "booking@kilbycourt.com"]
        self.assertTrue(run_email.is_trusted("events@thestateroompresents.com"))
        self.assertTrue(run_email.is_trusted("Booking@kilbycourt.com"))
        self.assertFalse(run_email.is_trusted("someone@gmail.com"))


class TestPastedLists(unittest.TestCase):
    def test_reads_list_into_queue_and_closes_it(self):
        venues = list(load_venues())
        now = datetime.now(TZ)
        pasted = now.replace(hour=5, minute=19)

        def at(days, hour, venue, city=None):
            return Show(title="Kaleb Harris", artists=["Kaleb Harris"], venue_name=venue, city=city,
                        starts_at=(now + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0),
                        source="pasted", status="pending")

        found = [
            at(-6, 19, "Culinary Dropout", "Salt Lake City"),      # already past
            at(1, 19, "Culinary Dropout", "Salt Lake City"),
            at(3, 20, "Tailgate Tavern"),
            at(0, 20, "The Break", "Tooele"),                      # outside the area
            at(358, 19, "Culinary Dropout", "Salt Lake City"),     # a past date pushed to next year
        ]
        db = mock.MagicMock()
        db.dry_run = False
        db._get.return_value = [{"id": "r1", "name": "Kaleb", "email": "admin@example.com",
                                 "message": "Dec 12th, 7-10, Kaleb Harris @ Culinary Dropout",
                                 "details": {"pasted": "yes"}, "created_at": pasted.isoformat()}]
        with mock.patch.object(run_email.ai_extract, "extract", return_value=found) as extract, \
                mock.patch.object(run_email.enrich, "fill_genres"):
            n = run_email.read_pasted_lists(db, venues)
        self.assertEqual(extract.call_args.kwargs["status"], "pending")
        saved = [c.args[0] for c in db.upsert_show.call_args_list]
        self.assertEqual(n, 2)
        self.assertEqual([s.status for s in saved], ["pending", "pending"])
        self.assertTrue(all(s.submitter_notes == "Pasted list from Kaleb" for s in saved))
        table, match, values = db._patch.call_args.args
        self.assertEqual((table, match, values["status"]), ("requests", {"id": "r1"}, "done"))
        self.assertEqual(values["details"]["shows_found"], 2)
        self.assertEqual(values["details"]["already_past"], 2)
        self.assertEqual(values["details"]["left_out"], 1)
        self.assertEqual(values["details"]["pasted"], "yes")

    def test_outside_area(self):
        for city in ("Layton", "Tooele, UT", "North Salt Lake", "Logan"):
            self.assertTrue(run_email.outside_area(city), city)
        for city in (None, "", "SLC", "Salt Lake City, UT", "Murray", "Park City", "South Salt Lake", "Lehi, UT", "Ogden"):
            self.assertFalse(run_email.outside_area(city), city)

    def test_failed_read_stays_open(self):
        db = mock.MagicMock()
        db._get.return_value = [{"id": "r2", "name": "Admin", "email": "a@b.c", "message": "Dec 12 show",
                                 "details": {"pasted": "yes"}, "created_at": datetime.now(TZ).isoformat()}]
        with mock.patch.object(run_email.ai_extract, "extract", side_effect=RuntimeError("busy")):
            self.assertEqual(run_email.read_pasted_lists(db, []), 0)
        db._patch.assert_not_called()


class TestListingPage(unittest.TestCase):
    PAGE = """<main><h1>Events in Ogden</h1><h3>Monday, Dec. 28</h3><p>7 PM Open Mic, Roosters B Street Brewery</p>
    <h3>Saturday, Jan. 2</h3><p>9 PM Max Steele, Brewskis, $5</p></main>"""

    def run_read(self, previous=None):
        now = parse_dt("2026-12-27T12:00:00-07:00")

        def show(title, when, venue, city=None):
            return Show(title=title, artists=[title], starts_at=parse_dt(when), venue_name=venue, city=city, source="feed:o")
        found = [show("Max Steele", "2027-01-02T21:00:00-07:00", "Brewskis"),
                 show("Kip Congo", "2027-12-26T19:00:00-07:00", "Angry Goat"),   # a past date read as next year's
                 show("Karaoke", "2026-12-31T20:00:00-07:00", "Kamikazes"),
                 show("Nate Cook", "2026-12-30T19:00:00-07:00", "Saddlebag Saloon", "Eden")]
        with mock.patch.object(listing.fetch, "get", return_value=mock.Mock(text=self.PAGE)), \
                mock.patch.object(listing.ai_extract, "available", return_value=True), \
                mock.patch.object(listing.ai_extract, "extract", return_value=found):
            return listing.read({"url": "https://o.example/list", "city": "Ogden"}, "feed:o", lambda s: previous, now)

    def test_reads_week_and_drops_the_rest(self):
        res = self.run_read()
        self.assertEqual([(s.title, s.city) for s in res.shows], [("Max Steele", "Ogden"), ("Nate Cook", "Eden")])
        self.assertEqual(resolve(res.shows[0]).venue_slug, "brewskis")
        self.assertIsNone(resolve(res.shows[1]))       # Eden isn't covered
        self.assertTrue(self.run_read(res.content_hash).skipped_unchanged)

    def test_chunks_start_at_day_headings(self):
        text = "Intro\n" + "".join(f"{d}, Dec. {n}\n" + "x" * 3000 + "\n" for n, d in enumerate(["Monday", "Tuesday", "Friday"], 20))
        self.assertEqual([c.split(",")[0] for c in listing.by_day(text)], ["Monday", "Tuesday", "Friday"])


class TestEventCalendarApp(unittest.TestCase):
    def test_reads_every_page_and_skips_closed_nights(self):
        def ev(title, start):
            return {"summary": title, "timezoneStart": start, "description": "<p>*</p>", "url": "https://v.example/x"}
        first = json.dumps({"pages": {"nextPage": "https://api.example/2"}, "events": [
            ev("Old Show", "2026-12-20T19:30:00"), ev("Closed / Holiday Break (Dec 21 - Jan 7)", "2026-12-28T19:30:00")]})
        second = json.dumps({"pages": {"nextPage": None}, "events": [ev("Open Mic Night", "2027-01-13T20:00:00")]})
        shows = event_calendar_app(first, "u", "Velour", "venue:velour", date(2026, 12, 26), lambda u: second)
        self.assertEqual([(s.title, s.starts_at.hour, s.description) for s in shows], [("Open Mic Night", 20, None)])

    def test_placeholders_dropped(self):
        for title in ("Owl Bar Live Music", "Closed / Holiday Break (Dec 21 - Jan 7)"):
            self.assertIsNone(resolve(Show(title=title, starts_at=parse_dt("2027-01-02"), venue_name="Velour", source="x")))


class TestArtsCenters(unittest.TestCase):
    def test_plays_dropped_and_unclear_held(self):
        shows = [Show(title=t, starts_at=parse_dt("2027-01-30"), venue_name="Covey Center", source="x") for t in (
            "Utah Metropolitan Ballet: Coppelia", "HUMBUG! The Musical", "Ted Vigil - John Denver Tribute",
            "Symphonic Band Spring Concert", "West Side Story in Concert", "Banff Film Festival 2027")]
        self.assertEqual([(s.title, s.status) for s in music_filter.hold_unclear(shows)], [
            ("Ted Vigil - John Denver Tribute", "pending"), ("Symphonic Band Spring Concert", "published"),
            ("West Side Story in Concert", "published")])

    def test_weber_state_concerts_are_not_games(self):
        self.assertFalse(music_filter.is_sports("Weber State Symphony Orchestra"))
        self.assertTrue(music_filter.is_sports("Weber State Wildcats Basketball"))
        self.assertTrue(music_filter.is_sports("Weber State vs. Utah State"))


class TestMerge(unittest.TestCase):
    def test_second_source_merges_into_first(self):
        db = DB(dry_run=True)
        db._existing = {}
        a = resolve(Show(title="The Beths", starts_at=parse_dt("2026-12-05T19:00:00-07:00"),
                         venue_name="Urban Lounge", source="venue:urban-lounge"))
        b = resolve(Show(title="The Beths w/ Hand Habits", starts_at=parse_dt("2026-12-05T20:00:00-07:00"),
                         venue_name="The Urban Lounge SLC", source="ticketmaster", price_min=25.0,
                         image_url="x.jpg"))
        self.assertEqual(db.upsert_show(a), "inserted")
        self.assertEqual(db.upsert_show(b), "updated")
        row = db._existing[a.fingerprint]
        self.assertEqual(row["price_min"], 25.0)
        self.assertEqual(row["sources"], ["ticketmaster", "venue:urban-lounge"])

    def test_fuzzy_headliner_match(self):
        db = DB(dry_run=True)
        db._existing = {}
        a = resolve(Show(title="Gregory Alan Isakov", starts_at=parse_dt("2026-12-09"), venue_name="Eccles Theater", source="a"))
        b = resolve(Show(title="Gregory Alan Isakov (Solo)", starts_at=parse_dt("2026-12-09"), venue_name="Eccles Theater", source="b"))
        db.upsert_show(a)
        self.assertNotEqual(a.fingerprint, b.fingerprint)
        self.assertEqual(db.upsert_show(b), "updated")

    def test_scraper_publishes_pending_email_show(self):
        db = DB(dry_run=True)
        db._existing = {}
        e = resolve(Show(title="Choir Boy", starts_at=parse_dt("2026-12-11"), venue_name="Kilby Court",
                         source="email", status="pending"))
        s = resolve(Show(title="Choir Boy", starts_at=parse_dt("2026-12-11"), venue_name="Kilby Court",
                         source="venue:kilby-court"))
        db.upsert_show(e)
        db.upsert_show(s)
        self.assertEqual(db._existing[e.fingerprint]["status"], "published")

    def test_short_name_is_one_listing_every_run(self):
        # A three-letter act ("SAP") used to get a new "~sap~sap..." listing on every scrape
        db = DB(dry_run=True)
        db._existing = {}
        for _ in range(4):
            db.upsert_show(resolve(Show(title="SAP", starts_at=parse_dt("2026-11-23T18:00:00-07:00"),
                                        venue_name="Kilby Court", source="feed:24tix")))
        self.assertEqual(list(db._existing), ["kilby-court|2026-11-23|sap"])

    def test_stored_short_name_copies_merge(self):
        rows = [{"fingerprint": "kilby-court|2026-11-23|sap" + "~sap" * n, "title": "SAP", "artists": ["SAP"],
                 "starts_at": "2026-11-23T18:00:00-07:00"} for n in range(3)]
        self.assertTrue(same_show(rows[0], rows[2]))

    def test_hidden_show_stays_hidden(self):
        db = DB(dry_run=True)
        a = resolve(Show(title="Lo Velo", starts_at=parse_dt("2026-12-12"), venue_name="Soundwell", source="ticketmaster"))
        db._existing = {a.fingerprint: {"fingerprint": a.fingerprint, "status": "rejected", "sources": ["ticketmaster"]}}
        db.upsert_show(a)
        self.assertEqual(db._existing[a.fingerprint]["status"], "rejected")


class TestNotAShow(unittest.TestCase):
    def test_sports_nights_from_ticket_sellers_are_dropped(self):
        for title in ("PRO WRESTLING: IWR - AGON", "Utah Roller Derby Double Header", "Golden Gloves Boxing"):
            self.assertIsNone(resolve(Show(title=title, starts_at=parse_dt("2026-11-21T18:00:00-07:00"),
                                           venue_name="Murray High School", source="feed:24tix")), title)


class TestStateRoom(unittest.TestCase):
    def setUp(self):
        data = json.loads((HERE / "fixtures" / "stateroom_events.json").read_text())
        self.shows = {s.title: s for s in stateroom.parse(data)}

    def test_reads_events_and_rooms(self):
        self.assertEqual(set(self.shows), {"Powder Blue Ween Tribute", "#IMOMSOHARD", "Pigeons Playing Ping Pong",
                                           "The Jungle Giants"})  # the 2001 show is dropped
        self.assertEqual(self.shows["Powder Blue Ween Tribute"].venue_name, "The State Room")
        self.assertEqual(self.shows["Pigeons Playing Ping Pong"].venue_name, "The Commonwealth Room")
        ween = self.shows["Powder Blue Ween Tribute"]
        self.assertEqual(ween.starts_at, datetime(2099, 10, 23, 19, 0, tzinfo=TZ))
        self.assertEqual(ween.ticket_url, "https://thestateroompresents.com/state-room-presents/ween-tribute")
        self.assertIn("Ween", ween.description)

    def test_show_at_another_room_takes_the_named_venue(self):
        data = {"data": {"events": [{
            "title": "Todd Rundgren", "start": "2099-11-21T19:00:00", "url": "/state-room-presents/todd-rundgren-2",
            "classNames": ["dp-event-calendar-15"],
            "description": '<div class="tooltip__description">Live at the Eccles presents the Todd Rundgren: '
                           'Damned If I Do Tour on November 21 at the Capitol Theatre in downtown Salt Lake City.</div>'}]}}
        show = stateroom.parse(data)[0]
        self.assertEqual(show.venue_name, "Capitol Theatre")
        self.assertEqual(show.status, "pending")
        self.assertEqual(self.shows["Powder Blue Ween Tribute"].venue_name, "The State Room")

    PAGE = """<!--<div class="tsrevent-info"><span>Show</span>5PM</div>-->
<dl class="dp-description dp-field-time-doors"><dt class="dp-description__label">Doors</dt>
<dd class="dp-description__description">
\t\t7PM\t</dd></dl>
<dl class="dp-description dp-field-time-music"><dt class="dp-description__label">Show</dt>
<dd class="dp-description__description">8 pm</dd></dl>"""

    def test_show_page_times(self):
        from unittest import mock
        from datetime import time
        self.assertEqual(stateroom.page_times(self.PAGE), (time(19), time(20)))
        self.assertEqual(stateroom.page_times("<p>No event found.</p>"), (None, None))
        shows = list(self.shows.values())
        page = type("R", (), {"text": self.PAGE})()
        with mock.patch.object(stateroom.fetch, "get", lambda url: page):
            stateroom.use_page_times(shows)
        ween = self.shows["Powder Blue Ween Tribute"]
        self.assertEqual((ween.doors_at, ween.starts_at),
                         (datetime(2099, 10, 23, 19, 0, tzinfo=TZ), datetime(2099, 10, 23, 20, 0, tzinfo=TZ)))
        self.assertTrue(ween.time_confirmed)
        self.assertFalse(self.shows["#IMOMSOHARD"].time_confirmed)     # waits for review: page not read
        self.assertNotIn("time_confirmed", ween.to_row())

    def test_lotus_listed_at_two_times_becomes_one(self):
        """January 2027: the calendar moved Lotus from 8pm to 6pm, which made a second listing."""
        page = "https://thestateroompresents.com/state-room-presents/lotus"
        base = {"venue_name": "The Commonwealth Room", "city": "South Salt Lake", "status": "published", "artists": ["Lotus"]}
        db = DB(dry_run=True)
        db._existing = {
            "commonwealth-room|2027-01-26|lotus": {**base, "id": "8pm", "title": "Lotus - 21+",
                "starts_at": "2027-01-27T03:00:00+00:00", "sources": ["stateroom", "ticketmaster"],
                "ticket_url": "https://www.ticketmaster.com/event/Z7r9jZ1AA7KGV", "source_url": "https://www.ticketmaster.com/event/Z7r9jZ1AA7KGV"},
            "commonwealth-room|2027-01-26|lotus~lotus": {**base, "id": "6pm", "title": "Lotus",
                "starts_at": "2027-01-27T01:00:00+00:00", "sources": ["stateroom"], "ticket_url": page, "source_url": page}}
        show = resolve(Show(title="Lotus", starts_at=datetime(2027, 1, 26, 20, 0, tzinfo=TZ), venue_name="The Commonwealth Room",
                            doors_at=datetime(2027, 1, 26, 19, 0, tzinfo=TZ), ticket_url=page, source_url=page,
                            source="stateroom", time_confirmed=True), load_venues())
        self.assertEqual(db.upsert_show(show), "updated")
        self.assertEqual({r["id"]: datetime.fromisoformat(r["starts_at"]).astimezone(TZ).hour for r in db._existing.values()},
                         {"8pm": 20, "6pm": 20})
        db.dry_run, gone = False, []
        db._get, db._post, db._patch = (lambda *a, **k: []), (lambda *a, **k: []), (lambda *a, **k: None)
        db.s = type("S", (), {"delete": lambda self, url, params, **k: gone.append(params["id"]) or type("R", (), {"status_code": 204})()})()
        self.assertEqual(db.merge_duplicates(list(load_venues())), 1)
        self.assertEqual(gone, ["eq.6pm"])

    def test_copied_listing_with_the_door_time_merges(self):
        venue = {"starts_at": "2027-01-01T04:00:00+00:00", "title": "Karl Denson's AfroSonic New Year's Eve", "sources": ["stateroom"]}
        copy = {"starts_at": "2027-01-01T02:00:00+00:00", "title": "Karl Denson\u2019s Afrosonic NYE", "sources": ["mato"]}
        self.assertTrue(same_show(venue, copy))
        self.assertFalse(same_show(venue, {**copy, "sources": ["ticketmaster"]}))      # two sellers: an early and a late show
        self.assertFalse(same_show(venue, {**copy, "title": "Moss Lantern NYE"}))
        self.assertFalse(same_show(venue, {**copy, "starts_at": "2026-12-31T21:00:00+00:00"}))
        # The seller's time wins even when the copy is the listing that stays
        db, sent = DB(dry_run=True), {}
        db._existing = {"x": {}}
        db._get = db._post = lambda *a, **k: []
        db._patch = lambda table, match, values: sent.update(values) if table == "events" else None
        db.s = type("S", (), {"delete": lambda self, *a, **k: type("R", (), {"status_code": 204})()})()
        db._absorb({**copy, "id": "copy", "sources": ["krcl", "mato"]}, {**venue, "id": "venue", "fingerprint": "x"})
        self.assertEqual(sent["starts_at"], venue["starts_at"])

    def test_same_page_is_one_show_whatever_the_name(self):
        page = "https://thestateroompresents.com/state-room-presents/moe-3"
        a = {"title": "moe.", "starts_at": "2027-04-04T01:00:00+00:00", "source_url": "https://krcl.org/events/", "ticket_url": page}
        self.assertTrue(same_show(a, {"title": "moe. (Night 1)", "starts_at": "2027-04-04T02:00:00+00:00", "source_url": page}))
        self.assertFalse(same_show({**a, "ticket_url": None}, {"title": "Another Act", "starts_at": a["starts_at"], "source_url": page}))

    def test_eccles_waits_for_review_and_cancelled_is_marked(self):
        self.assertEqual(self.shows["#IMOMSOHARD"].status, "pending")
        self.assertEqual(self.shows["Pigeons Playing Ping Pong"].status, "published")
        self.assertTrue(self.shows["The Jungle Giants"].cancelled)

    def test_resolves_to_known_venues(self):
        venues = list(load_venues())
        r = resolve(self.shows["Pigeons Playing Ping Pong"], venues)
        self.assertEqual(r.venue_slug, "commonwealth-room")


class TestKrcl(unittest.TestCase):
    def setUp(self):
        self.venues = list(load_venues())
        html = (HERE / "fixtures" / "krcl_live_music.html").read_text()
        self.shows = krcl.parse_page(html, self.venues)
        self.by = {s.title: s for s in self.shows}

    def test_titles_drop_venue_and_presenter(self):
        self.assertIn("The Wildwoods", self.by)
        self.assertIn("Gorillaz", self.by)
        self.assertIn("Clejan", self.by)
        self.assertIn("JD McPherson", self.by)
        self.assertNotIn("Old Show", self.by)

    def test_dates_and_times(self):
        self.assertEqual(self.by["Gorillaz"].starts_at, datetime(2099, 10, 20, 19, 30, tzinfo=TZ))
        self.assertEqual(self.by["Fall Harvest Festival"].starts_at, datetime(2099, 10, 24, 11, 0, tzinfo=TZ))

    def test_venues_and_cities(self):
        self.assertEqual(self.by["The Wildwoods"].venue_name, "The Urban Lounge")
        self.assertEqual(self.by["Clejan"].venue_name, "The DLC")
        self.assertEqual(self.by["Kilby Court Halloween: BLEACHER BABE, Stage Fright, CAMO"].venue_name, "Kilby Court")
        self.assertEqual(self.by["JD McPherson"].venue_name, "The Commonwealth Room")
        self.assertEqual(self.by["American West Symphony October Concert"].city, "Sandy")
        self.assertEqual(self.by["Fall Harvest Festival"].city, "Salt Lake City")
        self.assertEqual(self.by["The Wildwoods"].ticket_url, "https://www.24tix.com/event/58221926385")

    def test_utah_county_kept_and_outside_area_dropped(self):
        shows = [resolve(s, self.venues) for s in self.shows]
        titles = {s.title for s in shows if s}
        self.assertIn("2nd Annual Country Christmas Fundraiser Concert", titles)    # Eagle Mountain
        far = next(s for s in self.shows if s.title.startswith("2nd Annual"))
        far.venue_name, far.city = "Cedar Haven Ranch", "Layton"
        self.assertIsNone(resolve(far, self.venues))
        self.assertIn("American West Symphony October Concert", titles)


class TestVenueParsers(unittest.TestCase):
    TODAY = date(2026, 10, 21)

    def test_year_rolls_over(self):
        self.assertEqual(next_date(10, 30, self.TODAY), date(2026, 10, 30))
        self.assertEqual(next_date(1, 5, self.TODAY), date(2027, 1, 5))
        self.assertEqual(next_date(10, 18, self.TODAY), date(2026, 10, 18))   # a few days back: same year
        self.assertEqual(parse_clock(" 9:30PM to 12:30AM"), datetime(1, 1, 1, 21, 30).time())
        self.assertEqual(parse_clock("7:00 pm"), datetime(1, 1, 1, 19, 0).time())

    def test_soundwell(self):
        html = (HERE / "fixtures" / "soundwell_events.html").read_text()
        shows = soundwell(html, "https://soundwellslc.com/events/", "Soundwell", "venue:soundwell", today=self.TODAY)
        self.assertEqual(len(shows), 6)
        by = {s.title: s for s in shows}
        medium = by["Medium Build Presents The King of Having Fun on Tour"]
        self.assertEqual(medium.description, "Sold out.")
        self.assertEqual(medium.ticket_url, "https://tixr.com/e/196036")
        self.assertEqual(medium.artists, ["Medium Build"])
        self.assertEqual(by["Raynes and David Wimbish & The Collection"].artists[0], "Raynes")
        burndown = by["BurnDown"]
        self.assertEqual(burndown.artists, ["BurnDown", "Febuary", "Knumears", "Soap Box Derby"])
        self.assertEqual(burndown.doors_at, datetime(2026, 10, 25, 18, 0, tzinfo=TZ))
        self.assertEqual(by["New Constellations: It Comes In Waves Tour"].artists, ["New Constellations", "Vox Rea"])
        resolved = resolve(by["Waterparks"], load_venues())
        self.assertEqual(resolved.venue_slug, "soundwell")
        self.assertEqual(resolved.fingerprint, "soundwell|2026-10-27|waterparks")

    def test_hogwallow(self):
        html = (HERE / "fixtures" / "hogwallow_upcoming.html").read_text()
        shows = hogwallow(html, "https://thehogwallow.com/music/all-upcoming-live-music/", "The Hog Wallow Pub",
                          "venue:hog-wallow", today=self.TODAY)
        self.assertEqual(len(shows), 10)
        first = shows[0]
        self.assertEqual(first.title, "Sarah DeGraw")
        self.assertEqual(first.starts_at, datetime(2026, 10, 21, 21, 0, tzinfo=TZ))
        self.assertEqual(first.source_url, "https://thehogwallow.com/music/live/sarah-degraw1526.html")
        self.assertEqual(first.raw_genres, ["Americana", "Folk"])
        cajun = next(s for s in shows if "Cajun" in s.title)
        self.assertEqual(cajun.title, "J-Rad Cooley & The Cajun Cowboys")
        self.assertEqual(cajun.starts_at, datetime(2026, 10, 30, 21, 30, tzinfo=TZ))
        self.assertEqual(next(s for s in shows if s.title == "Reggae Thursday").starts_at.date(), date(2026, 11, 5))
        resolved = resolve(first, load_venues())
        self.assertEqual((resolved.venue_slug, resolved.city, resolved.age_restriction),
                         ("hog-wallow", "Cottonwood Heights", "21_plus"))
        self.assertIn("country", resolved.genres)


class TestWixAndMusicFilter(unittest.TestCase):
    def setUp(self):
        html = (HERE / "fixtures" / "wix_event_list.html").read_text()
        pages = json.loads((HERE / "fixtures" / "wix_event_pages.json").read_text())
        get = lambda u: pages[u.rsplit("/", 1)[1]]
        self.shows = wix_events(html, "https://www.driftloungeslc.com/event-list", "Drift Lounge",
                                "venue:drift-lounge", today=date(2026, 10, 21), get=get)

    def test_reads_event_pages_and_later_dates(self):
        jazz = [s for s in self.shows if s.title == "Brazilian Jazz Night"]
        self.assertEqual([s.starts_at for s in jazz], [datetime(2026, 10, 22, 20, 0, tzinfo=TZ),
                         datetime(2026, 11, 12, 20, 0, tzinfo=TZ), datetime(2026, 12, 30, 20, 0, tzinfo=TZ)])
        self.assertTrue(all(s.venue_name == "Drift Lounge" for s in self.shows))
        self.assertEqual(resolve(jazz[0], load_venues()).venue_slug, "drift-lounge")

    def test_music_filter(self):
        kept = {s.title: s for s in music_filter.apply(self.shows)}
        self.assertNotIn("Real Housewives Official Screening", kept)
        self.assertEqual(kept["Brazilian Jazz Night"].status, "published")
        self.assertEqual(kept["Brazilian Jazz Night"].raw_genres, ["jazz", "soul"])
        self.assertEqual(kept["THE TECHOMA X DRIFT"].status, "published")      # techno, from the description
        self.assertNotIn("HALO WEEN", kept)                                    # unclear: left off
        drag = Show(title="Divas After Dark", starts_at=datetime(2026, 10, 23, 19, 30, tzinfo=TZ),
                    venue_name="Drift Lounge", source="x", description="A drag extravaganza")
        self.assertEqual(music_filter.classify(drag), "not_music")
        for title in ("CLOSED", "NEGRONI NIGHT", "Divas After Dark - Halloween Extravaganza"):
            self.assertEqual(music_filter.classify(Show(title=title, starts_at=drag.starts_at, venue_name="x", source="x")),
                             "not_music", title)


class TestCalendarLinksAndWeekly(unittest.TestCase):
    def test_gcal_links(self):
        link = ("http://www.google.com/calendar/event?action=TEMPLATE&text={}&dates={}/20261024T030000Z"
                "&location=825%20South%20State%20Street")
        html = "".join(f'<a href="{link.format(t, d)}">add</a>' for t, d in [
            ("Live%20Music%3A%20Duncan%20Bedell", "20261024T010000Z"), ("Board%20Game%20Night", "20261024T010000Z"),
            ("Live%20Music%3A%20Wes", "20261010T010000Z")])
        shows = gcal_links(html, "https://www.epicbrewing.com/salt-lake-city-area-events", "Epic Brewing",
                           "venue:epic-brewing", today=date(2026, 10, 21))
        self.assertEqual([s.title for s in shows], ["Live Music: Duncan Bedell", "Board Game Night"])  # past one dropped
        self.assertEqual(shows[0].starts_at, datetime(2026, 10, 23, 19, 0, tzinfo=TZ))
        self.assertEqual(shows[0].artists, ["Duncan Bedell"])
        self.assertEqual([s.title for s in music_filter.apply(shows)], ["Live Music: Duncan Bedell"])

    def test_weekly(self):
        shows = recurring([{"title": "Jazz Jam", "day": "wed", "time": "20:00", "genres": ["jazz"], "free": True}],
                          "Hopkins Brewing Company", "venue:hopkins-brewing", today=date(2026, 10, 22))
        self.assertEqual([s.starts_at.date() for s in shows],
                         [date(2026, 10, 28), date(2026, 11, 4), date(2026, 11, 11), date(2026, 11, 18)])
        self.assertEqual(shows[0].starts_at.hour, 20)
        self.assertTrue(shows[0].is_free)
        self.assertIn("Every Wednesday", shows[0].description)
        self.assertEqual(resolve(shows[0], load_venues()).venue_slug, "hopkins-brewing")


class TestLakeEffect(unittest.TestCase):
    def test_week_view(self):
        from slclive.sources.venue_parsers import lake_effect
        html = ('<div class="ncf-calendar">10.22. 10.28. Today Thu. 01 Fri. 02 Wed. 21 DJ Chaseone2 10:00 pm '
                'Cherry Thomas 6:00 pm Thu. 22 Matthew &amp; the Hope 9:30 pm Max Steele 6:00 pm '
                'Wed. 28 Flamingo (RH) 8:00 pm Sun. 01 Wasatch Valley Drifters 9:30 pm Mon. 02 </div>')
        shows = lake_effect(html, "https://www.lakeeffectslc.com/calendar", "Lake Effect", "venue:lake-effect",
                            today=date(2026, 10, 22))
        by = {s.title: s for s in shows}
        self.assertEqual(set(by), {"Matthew & the Hope", "Max Steele", "Flamingo", "Wasatch Valley Drifters"})
        self.assertEqual(by["Matthew & the Hope"].starts_at, datetime(2026, 10, 22, 21, 30, tzinfo=TZ))
        self.assertEqual(by["Wasatch Valley Drifters"].starts_at.date(), date(2026, 11, 1))
        self.assertIn("Rabbit Hole", by["Flamingo"].description)


class TestMato(unittest.TestCase):
    def page(self, name, start, desc, place="Gracie's", city="Salt Lake City"):
        ld = {"@context": "https://schema.org", "@type": "Event", "name": name, "startDate": start, "description": desc,
              "location": {"@type": "Place", "name": place, "address": {"@type": "PostalAddress", "addressLocality": city}}}
        return f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head><body></body></html>'

    def test_listings_and_filter(self):
        music = '<a href="/event/bluegrass-night-27-oct-2026">x</a><a href="/event/old-show-01-oct-2026">x</a>'
        general = '<a href="/event/halloween-book-fair-24-oct-2026">x</a><a href="/event/waste-drop-off-24-oct-2026">x</a>'
        venue = ('<a href="/event/last-call-karaoke-28-oct-2026">x</a><a href="/event/bluegrass-night-27-oct-2026">x</a>'
                 '<a href="/event/the-mystery-night">x</a>')
        pages = {
            "/events/salt-lake-city/anytime/live-music": music, "/events/salt-lake-city": general,
            "/events/salt-lake-city/today": "", "/events/salt-lake-city/this-weekend": "", "/venue/graciesbar": venue,
            "/event/bluegrass-night-27-oct-2026": self.page("Bluegrass Night", "2026-10-27T20:00:00-06:00", "Pickers welcome"),
            "/event/halloween-book-fair-24-oct-2026": self.page("Halloween Book Fair", "2026-10-24T10:00:00-06:00", "Books", "Library"),
            "/event/waste-drop-off-24-oct-2026": self.page("E-Waste Drop-Off", "2026-10-24T09:00:00-06:00",
                                                           "Bring old electronics; music and food trucks on site", "Lot"),
            "/event/the-mystery-night": self.page("The Mystery Night", "2026-10-30T20:00:00-06:00", "A night out"),
            "/event/last-call-karaoke-28-oct-2026": self.page("Last Call Karaoke", "2026-10-28T21:00:00-06:00", "Sing"),
        }
        get = lambda u: pages[u.replace("https://ma.to", "")]
        self.assertEqual(mato.slug_date("https://ma.to/event/old-show-01-oct-2026"), date(2026, 10, 1))
        now = datetime(2026, 10, 21, tzinfo=TZ)
        found = mato.collect(["graciesbar"], get, now)
        self.assertNotIn("https://ma.to/event/old-show-01-oct-2026", found)
        self.assertEqual(found["https://ma.to/event/bluegrass-night-27-oct-2026"], "music")
        shows = {s.title: s for s in mato.fetch_shows(["graciesbar"], get=get, now=now)}
        self.assertEqual(set(shows), {"Bluegrass Night", "The Mystery Night"})   # music-only venue page: unclear kept
        self.assertEqual(shows["Bluegrass Night"].status, "published")
        self.assertEqual(shows["Bluegrass Night"].raw_genres, ["bluegrass"])
        mixed = {s.title for s in mato.fetch_shows(["graciesbar"], get=get, now=now, mixed_use=["graciesbar"])}
        self.assertEqual(mixed, {"Bluegrass Night"})                            # mixed-use venue: clear music only


class TestTicketsauce(unittest.TestCase):
    def test_reads_events(self):
        data = json.loads((HERE / "fixtures" / "ticketsauce_events.json").read_text())
        shows = ticketsauce.parse(data, "Liquid Joe's", "venue:liquid-joes")
        by = {s.title: s for s in shows}
        self.assertEqual(set(by), {"Stonebreed", "Friday The 13th at Liquid Joes"})
        s = by["Stonebreed"]
        self.assertEqual(s.starts_at, datetime(2026, 10, 23, 19, 0, tzinfo=TZ))
        self.assertEqual(s.ticket_url, "https://liquidjoes.ticketsauce.com/e/stonebreed/tickets")
        self.assertEqual(s.status, "published")
        self.assertEqual(by["Friday The 13th at Liquid Joes"].status, "pending")   # not filed as a concert
        self.assertEqual(resolve(s, load_venues()).venue_slug, "liquid-joes")


class TestSeatGeek(unittest.TestCase):
    def test_mapping(self):
        e = {"short_title": "Rise Against", "datetime_local": "2026-10-18T18:30:00", "url": "https://seatgeek.com/x",
             "venue": {"name": "The Union Event Center", "city": "Salt Lake City"},
             "performers": [{"name": "Support", "primary": False}, {"name": "Rise Against", "primary": True, "image": "i.jpg"}]}
        s = seatgeek.to_show(e)
        self.assertEqual(s.artists, ["Rise Against", "Support"])
        self.assertEqual(s.starts_at, datetime(2026, 10, 18, 18, 30, tzinfo=TZ))
        self.assertEqual(resolve(s, load_venues()).venue_slug, "the-union-event-center")
        tbd = seatgeek.to_show(dict(e, time_tbd=True, datetime_local="2026-12-01T03:30:00"))
        self.assertEqual(tbd.starts_at, datetime(2026, 12, 1, 19, 0, tzinfo=TZ))
        self.assertIsNone(seatgeek.to_show(dict(e, date_tbd=True)))


class TestCoverage(unittest.TestCase):
    class FakeDB:
        def __init__(self, rows):
            self.rows, self.logged = rows, []

        def upcoming_venue_dates(self, until):
            return [r for r in self.rows if datetime.fromisoformat(r["starts_at"]) <= until]

        def log_run(self, source, ok, found=0, error=None, **kw):
            self.logged.append((source, ok, found, error))

    def test_flags_quiet_venues_and_respects_seasons(self):
        venues = list(load_venues())
        for v in venues:
            v.id = v.slug
        now = datetime(2026, 10, 21, 12, 0, tzinfo=TZ)
        soon = (now + timedelta(days=3)).isoformat()
        rows = [{"venue_id": "kilby-court", "starts_at": soon},
                {"venue_id": "hog-wallow", "starts_at": (now + timedelta(days=12)).isoformat()}]
        db = self.FakeDB(rows)
        results = {v.slug: (n, p) for v, n, p in coverage.check(db, venues, now=now)}
        self.assertEqual(results["kilby-court"], (1, None))
        self.assertIsNotNone(results["hog-wallow"][1])        # a show, but outside its 7-day window
        self.assertIsNone(results["great-saltair"][1])        # seasonal venues are quiet October through March
        winter = {v.slug: p for v, n, p in coverage.check(db, venues, now=datetime(2027, 1, 10, tzinfo=TZ))}
        self.assertIsNone(winter["great-saltair"])
        summer = {v.slug: p for v, n, p in coverage.check(db, venues, now=datetime(2027, 7, 10, tzinfo=TZ))}
        self.assertIsNotNone(summer["great-saltair"])
        gaps = coverage.log(db, coverage.check(db, venues, now=now))
        self.assertEqual(gaps, sum(1 for _, ok, _, _ in db.logged if not ok))
        self.assertIn(("coverage:kilby-court", True, 1, None), db.logged)


class TestDigest(unittest.TestCase):
    def test_lists_gaps_and_failures(self):
        runs = [
            {"source": "coverage:hog-wallow", "ok": False, "error": "No published shows in the next 7 days.", "ran_at": "2026-10-21T13:00"},
            {"source": "coverage:kilby-court", "ok": True, "error": None, "ran_at": "2026-10-21T13:00"},
            {"source": "venue:the-complex", "ok": False, "error": "HTTPError: 503", "ran_at": "2026-10-21T13:00"},
            {"source": "ticketmaster", "ok": True, "error": None, "ran_at": "2026-10-21T13:00"},
        ]
        subject, body = run_digest.build(runs, pending=4)
        self.assertIn("2 to look at", subject)
        self.assertIn("hog-wallow", body)
        self.assertIn("venue:the-complex", body)
        self.assertNotIn("kilby-court", body)
        self.assertIn("Shows waiting for review: 4", body)
        self.assertIn("all sources and listings healthy", run_digest.build(runs[1:2], 0)[0])

    def test_flags_listing_mistakes(self):
        from slclive import quality
        def row(title, venue, fp, start="2026-11-23T18:00:00-07:00"):
            return {"title": title, "artists": [title], "venue_name": venue, "starts_at": start,
                    "status": "published", "fingerprint": fp}
        rows = [row("SAP", "Kilby Court", "kilby-court|2026-11-23|sap"),
                row("SAP", "Kilby Court", "kilby-court|2026-11-23|sap~sap~sap"),
                row("Todd Rundgren", "The State Room", "the-state-room|2026-11-21|toddrundgren", "2026-11-21T19:00:00-07:00"),
                row("Todd Rundgren: Damned If I Do Tour", "Capitol Theatre", "capitol-theatre|2026-11-21|toddrundgren",
                    "2026-11-21T20:00:00-07:00"),
                row("PRO WRESTLING: IWR - AGON", "Murray High School", "murray-high-school|2026-11-21|prowrestlingiwragon"),
                row("The Beths", "Urban Lounge", "urban-lounge|2026-11-23|beths")]
        found = quality.check(rows)
        self.assertEqual(len(found["duplicates"]), 1)
        self.assertIn("SAP at Kilby Court (2 listings)", found["duplicates"][0])
        self.assertIn("Capitol Theatre and The State Room", found["two_venues"][0])
        self.assertIn("WRESTLING", found["not_music"][0])
        self.assertEqual(len(found["runaway"]), 1)
        subject, body = run_digest.build([], 0, found)
        self.assertIn("4 to look at", subject)
        self.assertNotIn("Beths", body)
        self.assertIn("Hide one under Published shows", body)
        self.assertNotIn("Published shows", run_digest.build([], 0, {"duplicates": found["duplicates"]})[1])


class TestVenueDirectory(unittest.TestCase):
    def test_preview_image_and_fields(self):
        import build_venues
        html = '<head><meta property="og:image" content="http://cdn.example.com/room.jpg"></head>'
        self.assertEqual(build_venues.preview_image(html, "https://example.com/"), "https://cdn.example.com/room.jpg")
        self.assertEqual(build_venues.preview_image('<meta name="twitter:image" content="/img/a.png">', "https://x.com/p"),
                         "https://x.com/img/a.png")
        self.assertIsNone(build_venues.preview_image("<p>nothing</p>", "https://x.com/"))
        for v in load_venues():
            self.assertTrue(v.kind, f"{v.slug} needs a kind for the Venues page")
            if v.capacity is not None:
                self.assertIsInstance(v.capacity, int)


class GenreOrderTests(unittest.TestCase):
    """Source first, then the artist, then the venue's default."""

    def show(self, **kw):
        kw = {"title": "Moss Lantern", "starts_at": parse_dt("2026-12-02 20:00"),
              "venue_name": "Kilby Court", "source": "x", **kw}
        return resolve(Show(**kw), load_venues())

    def kilby(self):
        return next(v for v in load_venues() if v.slug == "kilby-court")

    def test_artist_beats_venue_default(self):
        s = self.show()
        with mock.patch.object(enrich, "artist_tags", return_value=("folk",)):
            enrich.fill_genres(s, self.kilby())
        self.assertEqual((s.genres, s.genre_from), (["folk"], "artist"))

    def test_venue_default_is_the_fallback(self):
        s = self.show()
        with mock.patch.object(enrich, "artist_tags", return_value=()):
            enrich.fill_genres(s, self.kilby())
        self.assertEqual((s.genres, s.genre_from), (["indie"], "venue"))

    def test_event_names_are_not_looked_up(self):
        s = self.show(title="Open Mic")
        with mock.patch.object(enrich, "artist_tags") as tags:
            enrich.fill_genres(s, self.kilby())
        tags.assert_not_called()

    def test_which_stored_genres_get_replaced(self):
        artist = self.show()
        artist.genres, artist.genre_from = ["folk"], "artist"
        old = {"genres": ["indie", "local"], "raw_genres": []}
        self.assertTrue(replaces_default(artist, old, self.kilby()))
        from_source = {"genres": ["indie"], "raw_genres": ["indie rock"]}
        self.assertFalse(replaces_default(artist, from_source, self.kilby()))
        edited = {"genres": ["punk"], "raw_genres": []}
        self.assertFalse(replaces_default(artist, edited, self.kilby()))
        fallback = self.show()
        fallback.genres, fallback.genre_from = ["indie"], "venue"
        self.assertTrue(replaces_default(fallback, old, self.kilby()))


class ConfirmUnchangedTests(unittest.TestCase):
    def make(self, runs):
        from slclive.db import DB
        db = DB.__new__(DB)
        db.dry_run = False
        db.asked, db.patched = [], []
        db._get = lambda table, params: db.asked.append((table, params)) or runs
        db._patch_where = lambda table, filters, values: db.patched.append((table, filters, values))
        return db

    def test_shows_from_the_last_read_count_as_seen_again(self):
        db = self.make([{"ran_at": "2026-11-20T12:00:00+00:00"}])
        db.confirm_unchanged("venue:kilby-court", "abc")
        self.assertEqual(db.asked[0][1]["content_hash"], "eq.abc")
        table, filters, values = db.patched[0]
        self.assertEqual(table, "events")
        self.assertEqual(filters["sources"], 'cs.{"venue:kilby-court"}')
        self.assertEqual(filters["last_seen_at"], "gte.2026-11-20T11:00:00+00:00")
        self.assertEqual(set(values), {"last_seen_at"})

    def test_a_page_that_listed_nothing_confirms_nothing(self):
        db = self.make([])
        db.confirm_unchanged("venue:kilby-court", "abc")
        self.assertEqual(db.patched, [])


class TestPastPending(unittest.TestCase):
    NOW = datetime(2027, 1, 1, 15, 0, tzinfo=TZ)

    def test_deletes_only_pending_shows_before_today(self):
        db = DB(dry_run=True)
        db.dry_run, db.base, db.s = False, "https://x/rest/v1", mock.MagicMock()
        gone = {"fingerprint": "a|2026-12-31|b"}
        db._existing = {gone["fingerprint"]: gone, "c|2027-01-01|d": {}}
        db.s.delete.return_value = mock.MagicMock(status_code=200, text="[1]", json=lambda: [gone])
        self.assertEqual(db.delete_past_pending(self.NOW), 1)
        self.assertEqual(db.s.delete.call_args.kwargs["params"],
                         {"status": "eq.pending", "starts_at": "lt.2027-01-01T00:00:00-07:00"})
        self.assertEqual(list(db._existing), ["c|2027-01-01|d"])

    def test_cutoff_is_salt_lake_midnight_not_utc(self):
        from slclive.db import _today
        utc = datetime.fromisoformat("2027-01-02T05:00:00+00:00")     # 10pm on January 1 in Salt Lake
        self.assertEqual(_today(utc).isoformat(), "2027-01-01T00:00:00-07:00")

    def test_dry_run_deletes_nothing(self):
        db = DB(dry_run=True)
        db.s = mock.MagicMock()
        self.assertEqual(db.delete_past_pending(self.NOW), 0)
        db.s.delete.assert_not_called()

    def test_failure_does_not_stop_the_job(self):
        db = DB(dry_run=True)
        with mock.patch.object(db, "delete_past_pending", side_effect=RuntimeError("down")):
            db.clear_past_pending()

    def test_a_past_show_is_not_put_back_in_the_queue(self):
        today = datetime.now(TZ).replace(hour=20, minute=0, second=0, microsecond=0)
        def show(day, status):
            return Show(title="Hex Lung", artists=["Hex Lung"], venue_name="Kilby Court", starts_at=day,
                        source="mato", status=status, fingerprint=f"kilby-court|{day.date()}|hexlung")
        for day, status, outcome in ((today - timedelta(days=1), "pending", "past"), (today, "pending", "inserted"),
                                     (today - timedelta(days=1), "published", "inserted")):
            db = DB(dry_run=True)
            db._existing = {}
            self.assertEqual(db.upsert_show(show(day, status)), outcome)


class TestPeopleReports(unittest.TestCase):
    def test_reports_about_people_lead_both_emails(self):
        import run_approvals
        now = datetime(2027, 1, 1, 9, 0, tzinfo=TZ)
        subject, body = run_approvals.build([], now, people=2)
        self.assertIn("2 reports about people", subject)
        self.assertTrue(body.startswith("REPORTS ABOUT PEOPLE (2 open)"))
        self.assertIn("1 open report about people", run_approvals.build_soon([], now, people=1)[1])
        self.assertIsNone(run_approvals.build_soon([], now))


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Flyers and band links
# ---------------------------------------------------------------------------
from slclive import ai_extract, flyers, links, musicbrainz  # noqa: E402
import run_scrapers  # noqa: E402


class TestBandLinks(unittest.TestCase):
    def test_link_kinds(self):
        k = links.link_kind
        self.assertEqual(k("https://rheavance.com/"), "homepage")
        self.assertEqual(k("https://rheavance.bandcamp.com/album/x"), "bandcamp")
        self.assertEqual(k("https://www.instagram.com/rheavance/"), "instagram")
        self.assertEqual(k("https://open.spotify.com/artist/0abc"), "spotify")
        self.assertIsNone(k("https://open.spotify.com/track/0abc"))
        self.assertIsNone(k("https://www.instagram.com/p/Cxyz/"))
        self.assertIsNone(k("https://www.ticketmaster.com/event/1"))
        self.assertIsNone(k("https://www.24tix.com/event/abc"))
        self.assertIsNone(k("https://kilbycourt.com/events"))
        self.assertIsNone(k("javascript:alert(1)"))

    def test_clean_links_orders_and_keeps_first_of_each_kind(self):
        got = links.clean_links(["https://a.bandcamp.com", "https://b.bandcamp.com", "https://ticketmaster.com/x"],
                                homepage="https://band.example")
        self.assertEqual(list(got.items()), [("homepage", "https://band.example"), ("bandcamp", "https://a.bandcamp.com")])

    def test_artist_key(self):
        self.assertEqual(links.artist_key("The Beths"), links.artist_key("beths"))
        self.assertEqual(links.artist_key("Sigur Rós"), "sigurros")

    def test_ticketmaster_attraction_links(self):
        a = {"name": "Evanescence", "externalLinks": {
            "homepage": [{"url": "https://www.evanescence.com/"}],
            "instagram": [{"url": "https://www.instagram.com/evanescenceofficial"}],
            "musicbrainz": [{"id": "f4a31f0a"}],
            "itunes": [{"url": "https://music.apple.com/us/artist/evanescence/42102393"}]}}
        self.assertEqual(ticketmaster.band_links(a), {
            "homepage": "https://www.evanescence.com/", "instagram": "https://www.instagram.com/evanescenceofficial"})
        e = {"name": "Evanescence", "dates": {"start": {"dateTime": "2027-07-25T01:00:00Z"}},
             "_embedded": {"venues": [{"name": "Delta Center"}], "attractions": [a, {"name": "Support"}]}}
        s = ticketmaster._to_show(e)
        self.assertEqual(list(s.artist_links), ["Evanescence"])
        self.assertNotIn("artist_links", s.to_row())

    def test_ticketmaster_image_size(self):
        imgs = [{"url": "small.jpg", "width": 305, "ratio": "16_9"}, {"url": "mid.jpg", "width": 1024, "ratio": "16_9"},
                {"url": "huge.jpg", "width": 2048, "ratio": "16_9"}, {"url": "sq.jpg", "width": 900, "ratio": "4_3"}]
        self.assertEqual(ticketmaster.pick_image(imgs), "mid.jpg")
        self.assertEqual(ticketmaster.pick_image(imgs[:1]), "small.jpg")
        self.assertIsNone(ticketmaster.pick_image([]))

    def test_save_artist_fills_blanks_and_respects_admin_lock(self):
        db = DB(dry_run=True)
        db._artists = {"rheavance": {"key": "rheavance", "name": "Rhea Vance", "homepage": "https://old.example",
                                     "links": {}, "locked": False},
                       "junebug": {"key": "junebug", "name": "Junebug", "homepage": None, "links": {}, "locked": True}}
        self.assertTrue(db.save_artist("Rhea Vance", {"homepage": "https://new.example",
                                                     "bandcamp": "https://rhea.bandcamp.com"}, "ticketmaster"))
        row = db._artists["rheavance"]
        self.assertEqual(row["homepage"], "https://old.example")
        self.assertEqual(row["links"], {"bandcamp": "https://rhea.bandcamp.com"})
        self.assertFalse(db.save_artist("Rhea Vance", {"bandcamp": "https://other.bandcamp.com"}, "ticketmaster"))
        self.assertFalse(db.save_artist("Junebug", {"homepage": "https://junebug.example"}, "ticketmaster"))


class TestMusicBrainz(unittest.TestCase):
    def cand(self, name, score=100, area=None, tags=(), ended=False, mbid="x"):
        return {"id": mbid, "name": name, "score": score, "area": {"name": area} if area else None,
                "tags": [{"name": t, "count": 3} for t in tags], "life-span": {"ended": ended}}

    def test_utah_band_wins_a_shared_name(self):
        c = [self.cand("The Moths", area="London", mbid="uk"), self.cand("The Moths", area="Salt Lake City", mbid="ut")]
        self.assertEqual(musicbrainz.pick(c, "The Moths", ["indie"])["id"], "ut")

    def test_single_match_needs_matching_genre(self):
        c = [self.cand("Lo Velo", tags=["electronic", "house"])]
        self.assertIsNotNone(musicbrainz.pick(c, "Lo Velo", ["electronic"]))
        self.assertIsNone(musicbrainz.pick(c, "Lo Velo", ["country"]))
        self.assertIsNone(musicbrainz.pick(c, "Lo Velo", ["local"]))

    def test_ambiguous_ended_or_inexact_is_skipped(self):
        two = [self.cand("Junebug", tags=["folk"], mbid="a"), self.cand("Junebug", tags=["folk"], mbid="b")]
        self.assertIsNone(musicbrainz.pick(two, "Junebug", ["folk"]))
        self.assertIsNone(musicbrainz.pick([self.cand("Junebug", tags=["folk"], ended=True)], "Junebug", ["folk"]))
        self.assertIsNone(musicbrainz.pick([self.cand("Junebug Carter", tags=["folk"])], "Junebug", ["folk"]))

    def test_recheck_schedule(self):
        now = datetime.now(TZ)
        self.assertTrue(musicbrainz.needs_lookup(None, now))
        self.assertFalse(musicbrainz.needs_lookup({"homepage": "https://x.example"}, now))
        self.assertFalse(musicbrainz.needs_lookup({"checked_at": now.isoformat()}, now))
        self.assertTrue(musicbrainz.needs_lookup({"checked_at": (now - timedelta(days=60)).isoformat()}, now))


class FakeFlyerDB:
    def __init__(self, rows, existing=()):
        self.rows, self.existing, self.saved = rows, list(existing), {}

    def shows_missing_images(self, limit, **kw):
        return self.rows[:limit]

    def shows_with_image(self, url):
        return [r for r in self.existing if r["image_url"] == url]

    def set_image(self, event_id, url, kind):
        self.saved[event_id] = (url, kind)


class TestFlyers(unittest.TestCase):
    def test_page_image_prefers_og_then_event_data(self):
        og = '<meta property="og:image" content="/img/flyer-123.jpg">'
        self.assertEqual(flyers.page_image(og, "https://venue.example/e/1"), "https://venue.example/img/flyer-123.jpg")
        ld = '<script type="application/ld+json">{"@type":"MusicEvent","image":["https://cdn.example/f.png"]}</script>'
        self.assertEqual(flyers.page_image(ld, "https://venue.example/e/1"), "https://cdn.example/f.png")
        logo = '<meta property="og:image" content="https://venue.example/logo.png">'
        self.assertIsNone(flyers.page_image(logo, "https://venue.example/e/1"))

    def test_page_image_state_room_presents_flyer(self):
        page = "https://thestateroompresents.com/state-room-presents/x"
        body = ('<img src="https://thestateroompresents.com/images/slides/Commonwealth_icon.png">'
                '<img src="https://thestateroompresents.com/media/acfupload/Pigeons-Playing-Ping-Pong_10-27-2026_564x564.jpg">')
        self.assertEqual(flyers.page_image(body, page),
                         "https://thestateroompresents.com/media/acfupload/Pigeons-Playing-Ping-Pong_10-27-2026_564x564.jpg")
        moe = '<img src="https://thestateroompresents.com/media/acfupload/564_x564_Commonwealth_Room.png">'
        self.assertEqual(flyers.page_image(moe, page), "https://thestateroompresents.com/media/acfupload/564_x564_Commonwealth_Room.png")
        # The rule is only for that site
        self.assertIsNone(flyers.page_image('<img src="/media/acfupload/a.jpg">', "https://other.example/e"))

    def test_candidate_pages_skip_listings_and_blocked_sellers(self):
        row = {"source_url": "https://krcl.org/events/?category=live-music",
               "ticket_url": "https://www.ticketmaster.com/event/1"}
        self.assertEqual(flyers.candidate_pages(row), [])
        row = {"source_url": "https://thestateroompresents.com/x", "ticket_url": "https://thestateroompresents.com/x"}
        self.assertEqual(flyers.candidate_pages(row), ["https://thestateroompresents.com/x"])

    def test_backfill_drops_shared_logo_and_records_checks(self):
        rows = [{"id": str(i), "title": t, "artists": [t], "source_url": f"https://v.example/{i}"}
                for i, t in enumerate(["A Band", "B Band", "C Band", "D Band"])]
        pages = {"https://v.example/0": "https://v.example/site.jpg", "https://v.example/1": "https://v.example/site.jpg",
                 "https://v.example/2": "https://v.example/c-flyer.jpg", "https://v.example/3": None}
        existing = [{"image_url": "https://v.example/site.jpg", "title": "Z Band", "artists": ["Z Band"]}]
        db = FakeFlyerDB(rows, existing)

        class Resp:
            def __init__(self, url):
                self.text = f'<meta property="og:image" content="{pages[url]}">' if pages[url] else ""
        orig = flyers.fetch.get
        flyers.fetch.get = lambda url, **kw: Resp(url)
        try:
            checked, found = flyers.backfill(db)
        finally:
            flyers.fetch.get = orig
        self.assertEqual((checked, found), (4, 1))
        self.assertEqual(db.saved["2"], ("https://v.example/c-flyer.jpg", "flyer"))
        self.assertEqual(db.saved["0"], (None, None))
        self.assertEqual(db.saved["3"], (None, None))

    def test_scrape_batch_drops_venue_logo(self):
        mk = lambda t, img: Show(title=t, starts_at=parse_dt("2026-12-01"), venue_name="Kilby Court", source="x",
                                 image_url=img, image_kind="flyer")
        shows = [mk("A", "logo.png"), mk("B", "logo.png"), mk("C", "logo.png"), mk("D", "d.png")]
        run_scrapers.drop_shared_images(shows)
        self.assertEqual([s.image_url for s in shows], [None, None, None, "d.png"])

    def test_flyer_replaces_photo_but_not_from_unreviewed_email(self):
        db = DB(dry_run=True)
        db._existing = {}
        tm = resolve(Show(title="Lo Velo", starts_at=parse_dt("2026-12-12"), venue_name="Soundwell",
                          source="ticketmaster", image_url="photo.jpg", image_kind="photo"))
        mail = resolve(Show(title="Lo Velo", starts_at=parse_dt("2026-12-12"), venue_name="Soundwell",
                            source="email", status="pending", image_url="spam.jpg", image_kind="flyer"))
        venue = resolve(Show(title="Lo Velo", starts_at=parse_dt("2026-12-12"), venue_name="Soundwell",
                             source="venue:soundwell", image_url="flyer.jpg", image_kind="flyer"))
        db.upsert_show(tm)
        db.upsert_show(mail)
        self.assertEqual(db._existing[tm.fingerprint]["image_url"], "photo.jpg")
        db.upsert_show(venue)
        self.assertEqual(db._existing[tm.fingerprint]["image_url"], "flyer.jpg")
        self.assertEqual(db._existing[tm.fingerprint]["image_kind"], "flyer")
        other = resolve(Show(title="Lo Velo", starts_at=parse_dt("2026-12-12"), venue_name="Soundwell",
                             source="seatgeek", image_url="p2.jpg", image_kind="photo"))
        db.upsert_show(other)
        self.assertEqual(db._existing[tm.fingerprint]["image_url"], "flyer.jpg")


class TestEmailFlyersAndLinks(unittest.TestCase):
    def test_reader_output(self):
        s = ai_extract._to_show({"title": "Rhea Vance", "date": "2026-12-01", "venue": "Kilby Court", "flyer_image": 2,
                                 "artist_links": [{"artist": "Rhea Vance", "url": "https://rheavance.bandcamp.com"},
                                                  {"artist": "Rhea Vance", "url": "https://24tix.com/event/x"}]},
                                source="email", default_venue=None, status="pending")
        self.assertEqual(s.flyer_index, 2)
        self.assertEqual(s.artist_links, {"Rhea Vance": {"bandcamp": "https://rheavance.bandcamp.com"}})

    def test_untrusted_link_waits_on_the_show(self):
        db = DB(dry_run=True)
        s = Show(title="Rhea Vance", artists=["Rhea Vance", "Junebug"], starts_at=parse_dt("2026-12-01"),
                 venue_name="Kilby Court", source="email", status="pending",
                 artist_links={"Junebug": {"homepage": "https://junebug.example"},
                               "Rhea Vance": {"instagram": "https://instagram.com/rheavance"}})
        run_email.keep_band_links(db, s, trusted=False)
        self.assertEqual(s.artist_url, "https://instagram.com/rheavance")

    def test_attach_flyer_uses_the_picked_image(self):
        class UploadDB:
            dry_run = False
            def upload_flyer(self, data, media_type):
                return f"https://store.example/{data.decode()}.{media_type.split('/')[1]}"
        s = Show(title="X", starts_at=parse_dt("2026-12-01"), venue_name="Kilby Court", source="email", flyer_index=2)
        run_email.attach_flyer(UploadDB(), s, [("image/png", b"logo"), ("image/jpeg", b"flyer")])
        self.assertEqual((s.image_url, s.image_kind), ("https://store.example/flyer.jpeg", "flyer"))
        s2 = Show(title="Y", starts_at=parse_dt("2026-12-01"), venue_name="Kilby Court", source="email", flyer_index=5)
        run_email.attach_flyer(UploadDB(), s2, [("image/png", b"logo")])
        self.assertIsNone(s2.image_url)


class TestSameShow(unittest.TestCase):
    def _stored(self, db, show):
        return resolve(show, load_venues())

    def test_bill_in_a_different_order_merges(self):
        db = DB(dry_run=True)
        venues = list(load_venues())
        cases = [
            (["Utah Symphony", "Alexandra Dariescu"], ["Alexandra Dariescu", "Utah Symphony"], "Stravinsky's Firebird Suite"),
            (["Utah Symphony", "Sarah Uriarte Berry", "Lisa Vroman", "John Riesen"],
             ["Sarah Uriarte Berry", "Lisa Vroman", "John Riesen", "Utah Symphony"], "Rodgers and Hammerstein Celebration"),
        ]
        for first, second, title in cases:
            a = resolve(Show(title=title, artists=first, starts_at=parse_dt("2026-11-13 19:30"),
                             venue_name="Abravanel Hall", source="ticketmaster"), venues)
            b = resolve(Show(title=title, artists=second, starts_at=parse_dt("2026-11-13 19:30"),
                             venue_name="Abravanel Hall", source="venue:abravanel-hall"), venues)
            self.assertNotEqual(a.fingerprint, b.fingerprint)
            self.assertEqual(db.upsert_show(a), "inserted")
            self.assertEqual(db.upsert_show(b), "updated")

    def test_billing_variants_merge(self):
        db = DB(dry_run=True)
        venues = list(load_venues())
        a = resolve(Show(title="Todd Rundgren", starts_at=parse_dt("2026-11-20 20:00"),
                         venue_name="Capitol Theatre", source="ticketmaster"), venues)
        b = resolve(Show(title="An Evening with Todd Rundgren", starts_at=parse_dt("2026-11-20 20:00"),
                         venue_name="Capitol Theater", source="krcl"), venues)
        db.upsert_show(a)
        self.assertEqual(db.upsert_show(b), "updated")

    def test_early_and_late_shows_stay_apart(self):
        db = DB(dry_run=True)
        venues = list(load_venues())
        a = resolve(Show(title="Rhea Vance", starts_at=parse_dt("2026-12-01 18:00"),
                         venue_name="Kilby Court", source="ticketmaster"), venues)
        b = resolve(Show(title="Rhea Vance (late show)", starts_at=parse_dt("2026-12-01 21:30"),
                         venue_name="Kilby Court", source="ticketmaster"), venues)
        db.upsert_show(a)
        self.assertEqual(db.upsert_show(b), "inserted")

    def test_different_shows_same_night_stay_apart(self):
        db = DB(dry_run=True)
        venues = list(load_venues())
        a = resolve(Show(title="Rhea Vance", artists=["Rhea Vance", "Junebug"], starts_at=parse_dt("2026-12-01 19:00"),
                         venue_name="Kilby Court", source="a"), venues)
        b = resolve(Show(title="Moss Lantern", artists=["Moss Lantern"], starts_at=parse_dt("2026-12-01 19:00"),
                         venue_name="Kilby Court", source="b"), venues)
        db.upsert_show(a)
        self.assertEqual(db.upsert_show(b), "inserted")


class TestRenamedDuplicates(unittest.TestCase):
    """Real Kilby Court listings from December 2026 that reached the calendar two and three times."""
    TIX = "https://www.24tix.com/events/"

    def row(self, title, when="2026-12-31 19:00", desc=None, url=None, artists=()):
        s = resolve(Show(title=title, artists=list(artists), starts_at=parse_dt(when), venue_name="Kilby Court",
                         source="x", description=desc, ticket_url=url))
        return {"title": s.title, "artists": s.artists, "starts_at": s.starts_at, "fingerprint": s.fingerprint,
                "description": desc, "ticket_url": url, "status": "published", "venue_name": s.venue_name}

    def nye(self):
        return [self.row("Hurtado Album Release", desc="Hurtado Album Release with Seeking The Sun, Stage Fright / An All Ages show at Kilby Court."),
                self.row("Seeking The Sun and Stage Fright", desc="Seeking The Sun and Stage Fright share a New Year's Eve show bill at @kilbycourt."),
                self.row("A New Years Revolution", desc="A live concert at Kilby Court featuring hurtado, Stage Fright and Seeking the Sun on December 31.")]

    def test_one_bill_under_three_names(self):
        a, b, c = self.nye()
        self.assertTrue(same_show(a, b))
        self.assertTrue(same_show(b, c))

    def test_all_three_become_one(self):
        a, b, c = self.nye()
        a["artists"] = ["Hurtado Album Release"]    # as stored before openers were read
        for order in ([a, b, c], [c, b, a], [b, c, a], [a, c, b]):
            kept = []
            for r in order:
                if not any(same_show(k, r) for k in kept):
                    kept.append(r)
            self.assertEqual(len(kept), 1)

    def test_slash_bill_and_album_release(self):
        self.assertTrue(same_show(
            self.row("Drunk In June Album Release", "2027-01-12 18:00", "Drunk In June Album Release with Herring, Fairly Often"),
            self.row("Drunk in June/Fairly Often/Herring", "2027-01-12 19:00")))

    def test_same_ticket_page_retitled(self):
        self.assertTrue(same_show(self.row("CAMO", url=self.TIX + "abc"), self.row("Something Else", url=self.TIX + "abc?ref=1")))
        self.assertFalse(same_show(self.row("CAMO", url="https://kilbycourt.com/"), self.row("Moss Lantern", url="https://kilbycourt.com/")))
        self.assertTrue(same_show(self.row("CAMO"), self.row("CAMO Live @ Kilby Court")))

    def test_different_bills_stay_apart(self):
        self.assertFalse(same_show(self.row("Moss Lantern and Junebug"), self.row("Rhea Vance", desc="Rhea Vance with Junebug")))
        self.assertFalse(same_show(self.row("Rhea Vance Album Release"), self.row("Moss Lantern Album Release")))
        self.assertFalse(same_show(self.row("Jazz and Blues"), self.row("Rhea Vance", desc="A night of jazz and blues")))
        self.assertFalse(same_show(self.row("CAMO", url=self.TIX + "abc"), self.row("CAMO", "2026-12-31 22:00", url=self.TIX + "abc")))

    def test_new_years_eve_2026_pairs(self):
        """Real pairs that were both on the calendar on December 31, 2026."""
        self.assertTrue(same_show(
            self.row("New Year's Eve Karaoke with DJ Mr White & Jamal", artists=["DJ Mr White", "Jamal"]),
            self.row("Happy New Year @ Piper Down: $100 Karaoke Contest, Midnight Toast hosted by DJ Mr White & Jaimal",
                     artists=["DJ Mr White", "Jaimal"])))
        self.assertTrue(same_show(
            self.row("New Year\u2019s Eve with Dillon Francis", artists=["New Year\u2019s Eve", "Dillon Francis"]),
            self.row("Dillon Francis, Miles Cannon B2B Boomsayer", artists=["Dillon Francis", "Miles Cannon", "Boomsayer"])))
        self.assertTrue(same_show(
            self.row("FERVOR NYE: Dollboysticky, mrgizmoe, dannyelviss", artists=["Dollboysticky", "mrgizmoe", "dannyelviss"]),
            self.row("Dani, Dollboysticky, Gizmoe", artists=["Dani", "Dollboysticky", "Gizmoe"])))
        self.assertTrue(same_show(self.row("New Years Eve House Party IV", "2026-12-31 20:00"),
                                  self.row("HOUSE PARTY IV - NEW YEAR'S EVE", "2026-12-31 21:00")))

    def test_moved_show_is_filed_at_its_new_venue(self):
        def at(venue, title="Josh Baker: SLC NYE 12/31 - Ages 18+", when="2026-12-31 19:00"):
            return resolve(Show(title=title, artists=["Josh Baker"], starts_at=parse_dt(when), venue_name=venue, source="ticketmaster"))
        self.assertEqual(at("The Complex").venue_slug, "secret-warehouse")
        self.assertEqual(at("The Complex", when="2027-03-01 19:00").venue_slug, "the-complex")

        db = DB(dry_run=True)
        db.dry_run = False
        base = {"starts_at": "2027-01-01T02:00:00+00:00", "city": "Salt Lake City", "status": "published", "artists": ["Josh Baker"]}
        db._existing = {
            "the-complex|2026-12-31|joshbaker": {**base, "id": "old", "title": "Josh Baker: SLC NYE", "venue_name": "The Complex",
                                                 "sources": ["ticketmaster"], "fingerprint": "the-complex|2026-12-31|joshbaker"},
            "secret-warehouse|2026-12-31|joshbaker": {**base, "id": "new", "title": "Josh Baker, Tommy Phillips", "venue_name": "Secret Warehouse",
                                                      "sources": ["email"], "fingerprint": "secret-warehouse|2026-12-31|joshbaker"}}
        with mock.patch.object(db, "_absorb") as absorb:
            self.assertEqual(db.merge_duplicates(list(load_venues())), 1)
        self.assertEqual([r["id"] for r in absorb.call_args.args], ["new", "old"])

    def test_holiday_nights_with_different_acts_stay_apart(self):
        a = self.row("New Year's Eve with Rhea Vance", artists=["New Year's Eve", "Rhea Vance"])
        self.assertFalse(same_show(a, self.row("Moss Lantern, Junebug", artists=["Moss Lantern", "Junebug"])))
        self.assertFalse(same_show(a, self.row("NYE: Moss Lantern", artists=["New Year's Eve", "Moss Lantern"])))
        # One resident DJ on two bills, with different guests
        self.assertFalse(same_show(self.row("Winter Formal", artists=["DJ Mr White", "Rhea Vance"]),
                                   self.row("Karaoke Contest", artists=["DJ Mr White", "Junebug"])))

    def test_check_sees_what_the_merge_misses(self):
        from slclive import quality
        rows = [self.row("Rhea Vance"), self.row("Winter Formal"), self.row("Late Set", "2026-12-31 22:30")]
        found = quality.check(rows)
        self.assertEqual(found["duplicates"], [])
        self.assertEqual(len(found["possible"]), 1)
        self.assertIn("Winter Formal", found["possible"][0])

        same_calendar = [{**r, "sources": ["venue:the-complex"]} for r in rows]
        self.assertEqual(quality.check(same_calendar)["possible"], [])
        self.assertEqual(len(quality.check([{**r, "sources": ["email"]} for r in rows])["possible"]), 1)

    def test_seat_upgrades_and_jazz_games_are_not_shows(self):
        from slclive.music_filter import is_sports
        self.assertIsNone(resolve(Show(title="Premium Seating: Creed", starts_at=parse_dt("2027-06-13"), venue_name="Kilby Court", source="x")))
        self.assertTrue(is_sports("Knicks vs Jazz"))
        self.assertFalse(is_sports("Battle of the Bands: Blues vs Jazz Night"))

    def test_openers_read_from_description(self):
        from slclive.normalize import bill_from_description as bill
        self.assertEqual(self.nye()[0]["artists"], ["Hurtado Album Release", "Seeking The Sun", "Stage Fright"])
        self.assertEqual(bill("Moss Lantern", "Moss Lantern with a full band and friends."), [])
        self.assertEqual(bill("Hurtado Album Release", "Hurtado Album Release with Seeking The Sun, Stage Fright / An All Ages show at Kilby Court."),
                         ["Hurtado Album Release", "Seeking The Sun", "Stage Fright"])
        self.assertEqual(bill("Moss Lantern", "Moss Lantern / An All Ages show at Kilby Court."), [])


class TestDescriptions(unittest.TestCase):
    PAGE = """<html><head><meta name="description" content="Trash Moon Hootenanny Fri Nov 13"></head><body>
      <h2>Description</h2><h3>Trash Moon Hootenanny</h3>
      <p>Join the Trash Moon Collective for its 4th annual Medieval Hootenanny, a night of bluegrass,
      old-time and folk from Salt Lake's own bands.</p>
      <p>Doors at 7, show at 8. Meet community partners before the show.</p>
      <h4>THE STATE ROOM</h4><p>Footer text</p></body></html>"""

    def test_full_text_from_page(self):
        from slclive import descriptions
        page = descriptions.full_text(self.PAGE)
        out = descriptions.finish("Trash Moon Collective Medieval Hootenanny IV Join the Trash Moon Collective for its 4th annual...", page)
        self.assertTrue(out.startswith("Join the Trash Moon Collective"))
        self.assertTrue(out.endswith("before the show."))
        self.assertNotIn("Footer", out)

    def test_teaser_trimmed_when_page_has_nothing(self):
        from slclive import descriptions
        self.assertEqual(descriptions.finish("A great night. Bring your friends and...", None), "A great night.")
        self.assertIsNone(descriptions.finish("Join the collective for its 4th annual...", None))

    def test_full_description_replaces_teaser_on_merge(self):
        db = DB(dry_run=True)
        venues = list(load_venues())
        a = resolve(Show(title="Moss Lantern", starts_at=parse_dt("2026-12-02 20:00"), venue_name="Kilby Court",
                         description="Moss Lantern returns for a...", source="a"), venues)
        b = resolve(Show(title="Moss Lantern", starts_at=parse_dt("2026-12-02 20:00"), venue_name="Kilby Court",
                         description="Moss Lantern returns for a winter set.", source="b"), venues)
        db.upsert_show(a)
        db.upsert_show(b)
        self.assertEqual(db._load_existing()[a.fingerprint]["description"], "Moss Lantern returns for a winter set.")


class TestMergeStored(unittest.TestCase):
    def test_old_venue_name_listing_folds_in(self):
        class FakeDB(DB):
            def __init__(self):
                super().__init__(dry_run=True)
                self.dry_run = False
                self.deleted, self.patched = [], []
                self._existing = {
                    "capitol-theatre|2026-11-21|toddrundgrendamnedifidotour": {
                        "id": "a", "title": "Todd Rundgren: Damned If I Do Tour", "artists": ["Todd Rundgren"],
                        "venue_name": "Capitol Theatre", "starts_at": "2026-11-21T20:00:00-07:00",
                        "status": "published", "sources": ["ticketmaster"]},
                    "janet-quinney-lawson-capitol-theatre|2026-11-21|toddrundgrendamnedifidotour": {
                        "id": "b", "title": "Todd Rundgren: Damned If I Do Tour", "artists": ["Todd Rundgren"],
                        "venue_name": "Janet Quinney Lawson Capitol Theatre", "starts_at": "2026-11-21T20:00:00-07:00",
                        "status": "published", "sources": ["seatgeek", "krcl"], "price_min": 49},
                }
                db = self
                class S:
                    def delete(self, url, params, timeout):
                        db.deleted.append(params["id"])
                        class R: status_code = 200
                        return R()
                self.s = S()
            def _get(self, table, params): return []
            def _post(self, *a, **k): return []
            def _patch(self, table, match, values): self.patched.append((match["id"], values))

        db = FakeDB()
        self.assertEqual(db.merge_duplicates(list(load_venues())), 1)
        self.assertEqual(db.deleted, ["eq.b"])
        self.assertEqual(db.patched[0][0], "a")
        self.assertEqual(db.patched[0][1]["price_min"], 49)
        self.assertEqual(db.patched[0][1]["sources"], ["krcl", "seatgeek", "ticketmaster"])


class TestSportsAndReviews(unittest.TestCase):
    def test_sports_titles(self):
        for t in ["Utah Jazz vs. Los Angeles Lakers", "Real Salt Lake vs Seattle Sounders", "UFC Fight Night Watch Party",
                  "Utah Mammoth Home Opener", "Monster Jam", "Roller Derby Double Header", "Utes Basketball"]:
            self.assertTrue(music_filter.is_sports(t), t)
        for t in ["American Football", "Jazz Night with the Joe McQueen Quartet", "DJ Battle: Rock vs Disco Night",
                  "Kilby Court Presents: Tennis", "Monster Truck"]:
            self.assertFalse(music_filter.is_sports(t), t)
        jazz = Show(title="Utah Jazz vs. Nuggets", starts_at=datetime(2026, 12, 1, 19, 0, tzinfo=TZ), venue_name="x", source="x")
        self.assertEqual(music_filter.classify(jazz), "not_music")

    def test_ticketmaster_skips_other_segments(self):
        game = {"name": "Utah Jazz vs. Lakers", "dates": {"start": {"dateTime": "2026-12-01T02:00:00Z"}},
                "classifications": [{"segment": {"name": "Sports"}, "genre": {"name": "Basketball"}}]}
        self.assertIsNone(ticketmaster._to_show(game))
        game["classifications"] = [{"segment": {"name": "Music"}, "genre": {"name": "Rock"}}]
        game["name"] = "Arctic Monkeys"
        self.assertIsNotNone(ticketmaster._to_show(game))

    def test_review_summary(self):
        from slclive import review_stats
        rows = ([{"review_reason": "not_music", "venue_name": "Liquid Joe's", "source": "ticketsauce:liquid-joes"}] * 3
                + [{"review_reason": "approved", "source": "email", "submitter_email": "Booking@Venue.com"}] * 3
                + [{"review_reason": "approved_edited", "source": "email", "submitter_email": "x@y.com",
                    "review_edits": ["date_time"], "review_notes": "Flyer had last year's date", "title": "Show"}])
        text = "\n".join(review_stats.summarize(rows, 30))
        self.assertIn("Not music: 3", text)
        self.assertIn("music_only: true", text)
        self.assertIn("booking@venue.com", text)
        self.assertNotIn("x@y.com: ", text)
        self.assertIn("date or time (1)", text)
        self.assertIn("last year's date", text)
        self.assertEqual(review_stats.summarize([], 30), [])


class TestCleanup(unittest.TestCase):
    def stored(self, *rows):
        db = DB(dry_run=True)
        db._existing = {str(i): {"id": str(i), "status": "published", "sources": ["x"], **r} for i, r in enumerate(rows)}
        return db

    def test_html_codes_in_names(self):
        from slclive.normalize import clean
        self.assertEqual(clean("Santa&#8217;s Afterparty"), "Santa\u2019s Afterparty")
        self.assertEqual(clean("Rock &amp;#038; Roll"), "Rock & Roll")
        self.assertEqual(clean("Q&A; R&B Night & Friends"), "Q&A; R&B Night & Friends")

    def test_stored_names_and_products(self):
        db = self.stored({"title": "Santa&#8217;s Afterparty", "artists": ["Santa&#8217;s Afterparty"]},
                         {"title": "2027 PREMIUM SEASON TICKETS WAITLIST"},
                         {"title": "Waitlist", "sources": ["submission"]}, {"title": "Ganymede"})
        self.assertEqual(db.tidy_stored(), (1, 1))
        self.assertEqual(db._existing["0"]["title"], "Santa\u2019s Afterparty")
        self.assertEqual([r["status"] for r in db._existing.values()],
                         ["published", "rejected", "published", "published"])
        self.assertEqual(db.tidy_stored(), (0, 0))

    def test_ticketmaster_shows_are_not_free(self):
        tm = "https://www.ticketmaster.com/the-interrupters-salt-lake-city-utah-04-24-2027/event/1E00652AB1E58D81"

        def show(**kw):
            return resolve(Show(**{"title": "The Interrupters", "starts_at": parse_dt("2027-04-24T18:30:00-06:00"),
                                   "venue_name": "The Union Event Center", "source": "venue:the-union-event-center",
                                   "ticket_url": tm, **kw}))
        for kw in ({"is_free": True}, {"price_min": 0}, {"is_free": True, "price_min": 0}):
            s = show(**kw)
            self.assertEqual((s.is_free, s.price_min), (False, None))
        self.assertEqual(show(price_min=35).price_min, 35)
        self.assertTrue(show(is_free=True, source="email").is_free)
        self.assertTrue(show(is_free=True, ticket_url=None).is_free)
        self.assertTrue(show(price_min=0, ticket_url="https://ma.to/event/x").is_free)
        self.assertTrue(show(is_free=True, ticket_url="https://notticketmaster.com/x").is_free)

    def test_heat_ticket_page_is_not_free(self):
        s = resolve(Show(title="New Year's Eve", starts_at=parse_dt("2026-12-31 19:00"), doors_at=parse_dt("2026-12-31 21:00"),
                         venue_name="Heat Nightclub", source="venue:heat-nightclub", is_free=True,
                         ticket_url="https://crm.heatslc.com/events/nye-early-bird"))
        self.assertFalse(s.is_free)
        self.assertEqual((s.starts_at.hour, s.doors_at), (21, None))        # no show starts before its doors

    def test_stored_start_before_doors(self):
        db = self.stored({"title": "NYE", "starts_at": "2027-01-01T02:00:00+00:00", "doors_at": "2027-01-01T04:00:00+00:00"},
                         {"title": "Lotus", "starts_at": "2027-01-27T03:00:00+00:00", "doors_at": "2027-01-27T02:00:00+00:00"},
                         {"title": "Odd", "starts_at": "2027-01-27T03:00:00+00:00", "doors_at": "2027-01-27T20:00:00+00:00"})
        db._patch = lambda *a: None
        self.assertEqual(db.tidy_stored(), (1, 0))
        self.assertEqual([r["starts_at"][11:13] for r in db._existing.values()], ["04", "03", "03"])
        self.assertIsNone(db._existing["0"]["doors_at"])

    def test_a_moved_start_time_updates_the_listing(self):
        page = "https://www.24tix.com/events/abc"

        def show(hour):
            return resolve(Show(title="BLADE RAVE", starts_at=datetime(2027, 1, 2, hour, 0, tzinfo=TZ), ticket_url=page,
                                source_url=page, venue_name="Metro Music Hall", source="feed:24tix"), load_venues())

        def run(stored_hours, read_hours, sources=("feed:24tix",)):
            db = DB(dry_run=True)
            db._post, db._patch = (lambda *a, **k: []), (lambda *a, **k: None)
            db._existing = {}
            for h in stored_hours:
                fp = show(h).fingerprint + ("" if not db._existing else f"~{h}")
                db._existing[fp] = {**show(h).to_row(), "id": str(h), "sources": list(sources), "fingerprint": fp,
                                    "starts_at": show(h).starts_at.isoformat()}
            shows = [show(h) for h in read_hours]
            db.note_pages(shows)
            for s in shows:
                db.upsert_show(s)
            return [datetime.fromisoformat(str(r["starts_at"])).hour for r in db._existing.values()]
        self.assertEqual(run([19], [21]), [21])                 # moved: one listing, new time
        self.assertEqual(run([19, 21], [21]), [21, 21])         # already added twice: both agree, then merge
        self.assertEqual(run([19, 21], [19, 21]), [19, 21])     # one page, two performances
        self.assertEqual(sorted(run([19], [21], ("feed:24tix", "stateroom"))), [19, 21])   # another source backs the old time

    def test_a_guessed_time_never_beats_a_real_one(self):
        page = "https://ma.to/event/paul-van-dyk-at-sky-slc-05-mar-2027"
        html = ('<script type="application/ld+json">{"@type":"MusicEvent","name":"Paul van Dyk at SKY SLC","startDate":"%s",'
                '"location":{"@type":"Place","name":"SKY SLC","address":{"addressLocality":"Salt Lake City"}}}</script>')

        def run(start, *stored, source="mato"):
            """Read the page giving `start` with listings already stored at these hours; hours left after the merge."""
            db, gone = DB(dry_run=True), []
            db.dry_run = False
            row = {"title": "Paul van Dyk at SKY SLC", "venue_name": "SKY SLC", "city": "Salt Lake City", "status": "published",
                   "sources": [source], "ticket_url": page, "source_url": page, "artists": ["Paul van Dyk"]}
            db._existing = {f"sky-slc|2027-03-05|paulvandykatskyslc{'~' * i}": {
                **row, "id": str(h), "starts_at": datetime(2027, 3, 5, h, 0, tzinfo=TZ).isoformat(),
                "fingerprint": f"sky-slc|2027-03-05|paulvandykatskyslc{'~' * i}"} for i, h in enumerate(stored)}
            db._get = lambda *a, **k: []
            db._post = lambda t, r, **k: [{**r, "id": "new"}] if t == "events" else []
            db._patch = lambda *a: None
            db.s = type("S", (), {"delete": lambda self, url, params, **k: type("R", (), {"status_code": 204})()})()
            shows = [resolve(s, load_venues()) for s in jsonld.parse(html % start, page, "mato")]
            self.assertEqual(shows[0].time_guessed, len(start) == 10)
            self.assertNotIn("time_guessed", shows[0].to_row())
            db.note_pages(shows)
            for s in shows:
                db.upsert_show(s)
            db.merge_duplicates(list(load_venues()))
            return sorted(datetime.fromisoformat(str(r["starts_at"])).hour for r in db._existing.values())
        self.assertEqual(run("2027-03-05"), [19])                   # nothing better: the usual time
        self.assertEqual(run("2027-03-05", 21), [21])               # the real time stays
        self.assertEqual(run("2027-03-05", 19, 21), [21])           # and the guess beside it goes
        self.assertEqual(run("2027-03-05", 21, 19), [21])
        self.assertEqual(run("2027-03-05", 21, source="stateroom"), [21])   # another source's time too
        self.assertEqual(run("2027-03-05T22:00:00-07:00", 19), [22])        # a real time replaces the guess

    def test_stored_false_free_labels(self):
        tm = "https://www.ticketmaster.com/event/1"
        db = self.stored({"title": "Meshuggah", "is_free": True, "price_min": 0, "ticket_url": tm},
                         {"title": "Submitted", "is_free": True, "ticket_url": tm, "sources": ["submission", "ticketmaster"]},
                         {"title": "Lake Effect", "is_free": True, "ticket_url": None},
                         {"title": "Paid", "is_free": False, "price_min": 30, "ticket_url": tm},
                         {"title": "Hidden", "is_free": True, "ticket_url": tm, "status": "rejected"})
        self.assertEqual(db.clear_false_free(), 1)
        self.assertEqual([r["is_free"] for r in db._existing.values()], [False, True, True, False, True])
        self.assertIsNone(db._existing["0"]["price_min"])
        self.assertEqual(db.clear_false_free(), 0)

    def test_same_event_described_differently(self):
        def row(title):
            s = resolve(Show(title=title, starts_at=parse_dt("2026-12-23T19:00:00-07:00"), venue_name="The DLC", source="x"))
            return {"title": s.title, "artists": s.artists, "starts_at": s.starts_at, "fingerprint": s.fingerprint}
        self.assertTrue(same_show(row("Holidaze: Music & Comedy"), row("Holidaze: A Holiday Comedy & Music Showcase")))
        self.assertFalse(same_show(row("Utah Symphony: Mozart & Haydn"), row("Utah Symphony: Holst The Planets")))
        self.assertFalse(same_show(row("Holidaze: Music & Comedy"), row("Holidaze: Drag Brunch")))

    def test_merge_records_a_forward(self):
        base = {"venue_name": "The DLC", "starts_at": "2026-12-23T19:00:00-07:00", "status": "published"}
        db = DB(dry_run=True)
        db.dry_run = False
        db._existing = {
            "the-dlc|2026-12-23|a": {**base, "id": "a", "title": "Holidaze: Music & Comedy", "sources": ["mato", "krcl"]},
            "the-dlc|2026-12-23|b": {**base, "id": "b", "title": "Holidaze: A Holiday Comedy & Music Showcase", "sources": ["x"]}}
        calls = []
        db._get = lambda *a: []
        db._patch = lambda table, match, values: calls.append(("patch", table, match, values))
        db._post = lambda table, rows, **k: calls.append(("post", table, rows))
        db.s = type("S", (), {"delete": lambda self, url, **k: calls.append(("delete",)) or type("R", (), {"status_code": 204})()})()
        self.assertEqual(db.merge_duplicates(list(load_venues())), 1)
        self.assertIn(("post", "event_redirects", {"old_id": "b", "new_id": "a"}), calls)
        self.assertEqual(calls[-1], ("delete",))


class TestRateLimits(unittest.TestCase):
    def run_get(self, *answers):
        from unittest import mock
        from slclive import fetch
        class R:
            def __init__(self, status, headers=None): self.status_code, self.headers = status, headers or {}
            def raise_for_status(self):
                if self.status_code >= 400: raise RuntimeError(self.status_code)
        queue, slept = [R(*a) for a in answers], []
        self.addCleanup(fetch._refused.clear)
        with mock.patch.object(fetch, "_get", lambda *a, **k: queue.pop(0)), \
                mock.patch.object(fetch.time, "sleep", slept.append):
            try:
                out = fetch.get("https://limits.example/a", check_robots=False).status_code
            except Exception as e:
                out = e
            again = None
            if isinstance(out, Exception):
                try:
                    fetch.get("https://limits.example/b", check_robots=False)
                except Exception as e:
                    again = type(e).__name__
        fetch._last_hit.pop("limits.example", None)
        return out, slept, again, len(queue)

    def test_waits_as_asked(self):
        out, slept, _, _ = self.run_get((429, {"retry-after": "30"}), (200,))
        self.assertEqual((out, slept), (200, [30]))

    def test_long_wait_stops_requests_to_that_site(self):
        out, slept, again, left = self.run_get((429, {"retry-after": "3600"}), (200,))
        self.assertIsInstance(out, Exception)
        self.assertEqual((slept, again, left), ([], "RateLimited", 1))


class TestLineupPosters(unittest.TestCase):
    def test_band_names_kept_and_past_dates_dropped(self):
        from slclive.sources import venue_page
        now = datetime.now(TZ)
        def show(title, days): return Show(title=title, starts_at=now + timedelta(days=days), venue_name="Gracie's", source="v")
        read = [show("Michelle Moonshine", 3), show("Karaoke", 4), show("Christmas Eve Open 2-10PM", 1), show("Closed Christmas Day", 2), show("Twilight Trivia", 5), show("Ky & The Jellies", 345), show("Guillotine", -17)]
        venue = Venue(slug="gracies", name="Gracie's", calendar_urls=["https://g.example/"], strategy="render",
                      schedule_images=True, music_only=True)
        with mock.patch.object(venue_page.render, "get_html", lambda u: "<p>Events</p>"), \
                mock.patch.object(venue_page, "schedule_images", lambda *a: [("image/png", b"x")]), \
                mock.patch.object(venue_page.ai_extract, "available", lambda: True), \
                mock.patch.object(venue_page.ai_extract, "extract", lambda *a, **k: read):
            out = venue_page.scrape(venue, lambda s: None)
        self.assertEqual([s.title for s in out.shows], ["Michelle Moonshine"])
        self.assertEqual(music_filter.apply([show("Michelle Moonshine", 3)]), [])

    def test_wix_poster_address(self):
        from slclive.sources import venue_page
        wix = "https://static.wixstatic.com/media/b_c~mv2.png/v1/fill/w_{},h_{},al_c,q_90,usm_1.20_1.00_0.01,blur_2,enc_avif,quality_auto/SCHEDULE%20(24).png"
        small, large = wix.format(600, 750), wix.format(1200, 1500)
        want = ["https://static.wixstatic.com/media/b_c~mv2.png/v1/fill/w_1200,h_1500,al_c,q_90/SCHEDULE%20(24).png"]
        for html in (f'<img src="{small}" srcset="{small} 1x, {large} 2x">', f'<img src="{small}">'):
            self.assertEqual(venue_page.image_urls(html, "https://bar.example/"), want)
        plain = '<img srcset="/a-300.jpg 300w, /a-1200.jpg 1200w">'
        self.assertEqual(venue_page.image_urls(plain, "https://bar.example/"), ["https://bar.example/a-1200.jpg"])

    def test_named_schedule_is_the_only_image_read(self):
        from slclive.sources import venue_page
        page = '<img src="/food.jpg"><img src="/MAIN%20PAGE%20SCHEDULE%20(24).png">'
        big = mock.Mock(headers={"content-type": "image/png"}, content=b"x" * 200_000)
        with mock.patch.object(venue_page.fetch, "get", return_value=big) as get:
            self.assertEqual(len(venue_page.schedule_images(page, "https://bar.example/")), 1)
        self.assertIn("SCHEDULE", get.call_args.args[0])

    def test_empty_poster_is_retried_and_not_remembered(self):
        from slclive.sources import venue_page
        v = Venue(slug="bar", name="Bar", calendar_urls=["https://bar.example/"], schedule_images=True)
        band = Show(title="Band", starts_at=datetime.now(TZ) + timedelta(days=3), venue_name="Bar", source="v")
        other = Show(title="Quiet Lamp", starts_at=datetime.now(TZ) + timedelta(days=3), venue_name="Bar", source="v")
        for answers, found, remembered in (([[], [band, other]], 2, True), ([[], []], 0, False)):
            with mock.patch.object(venue_page.fetch, "get", return_value=mock.Mock(text="<p>Events</p>")), \
                    mock.patch.object(venue_page, "schedule_images", return_value=[("image/png", b"x")]), \
                    mock.patch.object(venue_page.ai_extract, "available", return_value=True), \
                    mock.patch.object(venue_page.ai_extract, "extract", side_effect=answers):
                out = venue_page.scrape(v, lambda s: None)
            self.assertEqual((len(out.shows), bool(out.content_hash)), (found, remembered))


class TestMissingStartTimes(unittest.TestCase):
    def show(self, title="Santa\u2019s Afterparty", description=None, when="2026-12-25T00:00:00-07:00"):
        return Show(title=title, starts_at=parse_dt(when), venue_name="The Westerner", source="venue:the-westerner",
                    description=description)

    def test_time_from_description_or_venue(self):
        from slclive.sources.venue_page import fill_start
        for text, want in ((None, 21), ("Line Dance Lessons 7-9PM & LIVE MUSIC with Fox Brother's Band! $15 Cover.", 21),
                           ("7-8PM Beginner Line Dance Class, 8PM-close live music and open dancing", 20)):
            s = self.show(description=text)
            fill_start(s, "21:00")
            self.assertEqual((s.starts_at.day, s.starts_at.hour), (25, want), text)
        timed = self.show(when="2026-12-25T19:30:00-07:00")
        fill_start(timed, "21:00")
        self.assertEqual(timed.starts_at.hour, 19)

    def test_stored_midnight_listing_gets_the_time(self):
        db = DB(dry_run=True)
        db._existing = {}
        db.upsert_show(resolve(self.show()))
        self.assertEqual(db.upsert_show(resolve(self.show(when="2026-12-25T21:00:00-07:00"))), "updated")
        self.assertEqual(len(db._existing), 1)
        row = next(iter(db._existing.values()))
        self.assertEqual(datetime.fromisoformat(row["starts_at"]).astimezone(TZ).hour, 21)
        # A later midnight read doesn't undo it
        db.upsert_show(resolve(self.show()))
        self.assertEqual(datetime.fromisoformat(row["starts_at"]).astimezone(TZ).hour, 21)

    def test_each_night_of_a_run(self):
        from slclive.sources.venue_page import each_night
        def run(start, end, title="Colt.46"):
            s = self.show(title, when=start)
            s.ends_at = parse_dt(end)
            return s
        def nights(*shows): return [s.starts_at.day for s in each_night(list(shows))]
        self.assertEqual(nights(run("2027-01-08T00:00:00-07:00", "2027-01-09T23:59:59-07:00")), [8, 9])
        self.assertEqual(nights(run("2027-01-08T00:00:00-07:00", "2027-01-10T00:00:00-07:00")), [8, 9])
        self.assertEqual(nights(run("2027-01-08T00:00:00-07:00", "2027-01-08T23:59:59-07:00")), [8])
        self.assertEqual(nights(run("2027-01-07T00:00:00-07:00", "2027-12-23T23:30:00-07:00")), [7])
        self.assertEqual(nights(run("2027-01-08T21:00:00-07:00", "2027-01-09T01:00:00-07:00")), [8])
        both = nights(run("2027-01-08T00:00:00-07:00", "2027-01-09T23:59:59-07:00"),
                      run("2027-01-09T00:00:00-07:00", "2027-01-09T23:59:59-07:00"))
        self.assertEqual(both, [8, 9])
        self.assertNotIn("ends_at", run("2027-01-08T00:00:00-07:00", "2027-01-09T23:59:59-07:00").to_row())

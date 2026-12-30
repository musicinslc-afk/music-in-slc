"""Guide coverage check, using The Blend's December 31, 2026 lineup that showed the gaps."""
import io
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ.setdefault("DRY_RUN", "1")

import run_approvals  # noqa: E402
import run_digest  # noqa: E402
import run_email  # noqa: E402
from slclive import ai_extract, guides  # noqa: E402
from slclive.db import DB  # noqa: E402
from slclive.models import Show  # noqa: E402
from slclive.normalize import TZ, load_guides, load_venues, match_venue, resolve  # noqa: E402

VENUES = list(load_venues())


def show(title, venue, hour=21, artists=(), day=31, **kw):
    return Show(title=title, artists=list(artists), venue_name=venue, city="Salt Lake City",
                starts_at=datetime(2026, 12, day, hour, tzinfo=TZ), source="email", status="pending", **kw)


def stored(*shows):
    db = DB(dry_run=True)
    db._existing = {}
    for s in shows:
        status = s.status
        s = resolve(s, VENUES)
        db._existing[s.fingerprint] = {**s.to_row(), "status": status}
    return db


def published(*a, **kw):
    s = show(*a, **kw)
    s.status = "published"
    return s


class TestRooms(unittest.TestCase):
    def test_guide_spellings_find_their_rooms(self):
        for name, slug in {
            "OnTop Lounge": "ontop-slc", "Mutiny • Secret Warehouse": "secret-warehouse", "Boomerangs": "boomerangs",
            "Garden Event Center": "the-garden-event-center", "Edison House": "edison-house", "Sayonara": "sayonara",
            "The Green Room": "the-green-room", "The Gateway": "the-gateway", "Why Kiki": "why-kiki",
            "Metro Music Hall": "metro-music-hall", "Engine Room": "engine-room", "HK Brewing": "hk-brewing",
            "Sky SLC": "sky-slc", "Soundwell": "soundwell", "Bardoof": "bardoof", "Urban Lounge": "urban-lounge",
            "International Artist Lounge": "international-bar", "Flanker": "flanker", "The Depot": "the-depot",
            "Blue Gene's": "blue-gene-s", "Club Heat": "heat-nightclub", "Eve SLC": "eve-slc", "Eve": "eve-slc",
            "Project Pierpont": "project-pierpont", "Ibiza + Dubai": "ibiza-slc-ultra-lounge", "Ibiza SLC": "ibiza-slc-ultra-lounge",
            "Famous Karamba": "club-karamba", "Sunday School": "sunday-school", "GEM • The Chapel": "gem-event-center",
            "GEM": "gem-event-center", "Delta Center": "delta-center", "The Rest": "the-rest",
            "House of Mother": "mother-cafe-bar", "The Sanctuary": "the-sanctuary", "The Clubhouse": "clubhouse-south-temple",
        }.items():
            v = match_venue(name, VENUES, "Salt Lake City")
            self.assertEqual(v and v.slug, slug, name)

    def test_names_that_must_stay_apart(self):
        self.assertEqual(match_venue("Hopkins Brewing Company", VENUES).slug, "hopkins-brewing")
        self.assertIsNone(match_venue("Secret location", VENUES, "Salt Lake City"))


class TestCompare(unittest.TestCase):
    def run_one(self, db, raw):
        report = guides.Report()
        nameless = guides.no_lineup(raw)
        s = resolve(raw, VENUES)
        return guides.compare(db, s, nameless, report), s, report

    def test_listed_waiting_and_missing(self):
        db = stored(published("Moontricks NYE", "Soundwell", artists=["Moontricks"]),
                    show("Planet Kiki Silent Disco", "Why Kiki", 20))
        save, _, r = self.run_one(db, show("Moontricks", "Soundwell", artists=["Moontricks", "Redfoot"]))
        self.assertEqual((save, r.listed), (True, 1))
        save, _, r = self.run_one(db, show("Silent Disco", "Why Kiki", 21))
        self.assertEqual((save, r.waiting), (True, 1))
        save, s, r = self.run_one(db, show("DJ Stario", "The Depot", artists=["DJ Stario"]))
        self.assertTrue(save)
        self.assertEqual(r.missing, ["Thu Dec 31 DJ Stario at The Depot"])
        self.assertIsNone(s.submitter_notes)

    def test_same_night_under_another_name_is_flagged_and_never_published(self):
        db = stored(published("Urban New Years Eve Party", "Urban Lounge"))
        raw = show("Bo York, Matthew Fit, Guru Slim", "Urban Lounge", artists=["Bo York", "Matthew Fit", "Guru Slim"])
        raw.status = "published"      # a trusted sender
        save, s, r = self.run_one(db, raw)
        self.assertTrue(save)
        self.assertEqual(s.status, "pending")
        self.assertIn("Urban New Years Eve Party", s.submitter_notes)
        self.assertEqual(len(r.missing), 1)

    def test_no_lineup_adds_nothing_to_a_room_already_listed(self):
        db = stored(published("Sappho's New Year's Ball", "Metro Music Hall", 20))
        save, _, r = self.run_one(db, show("DJ night", "Metro Music Hall", 20, artists=["DJ lineup TBA"]))
        self.assertEqual((save, r.listed, r.missing), (False, 1, []))
        save, _, r = self.run_one(db, show("DJ night", "Club Karamba"))
        self.assertEqual((save, len(r.missing)), (True, 1))

    def test_unknown_rooms_are_named(self):
        _, _, r = self.run_one(stored(), show("Bridgerton Ball", "Utah State Capitol", artists=["DJ RUXPIN"]))
        self.assertEqual(r.rooms, ["Utah State Capitol"])
        self.assertIn("Rooms not on the venue list: Utah State Capitol.", r.summary())

    def test_only_many_rooms_make_a_guide(self):
        rooms = ["Sayonara", "The Green Room", "The green room", "Flanker", "The Rest"]
        self.assertFalse(guides.is_guide(show("x", v) for v in rooms))
        self.assertTrue(guides.is_guide(show("x", v) for v in rooms + ["Engine Room"]))


class TestReadingSlides(unittest.TestCase):
    def client(self, reply):
        calls = []

        def create(**kw):
            n = sum(1 for c in kw["messages"][0]["content"] if c["type"] == "image")
            first = kw["messages"][0]["content"][1]["source"]["data"] if n else None
            calls.append(n)
            return reply(n, first)
        fake = SimpleNamespace(Anthropic=lambda **kw: SimpleNamespace(messages=SimpleNamespace(create=create)))
        return fake, calls

    def test_every_slide_is_read_even_when_a_reply_overflows(self):
        import base64

        def reply(n, first):
            start = int(base64.b64decode(first).decode())
            shows = [{"title": f"Act {start + i}", "date": "2026-12-31", "venue": "Kilby Court", "flyer_image": i + 1}
                     for i in range(n)]
            return SimpleNamespace(stop_reason="max_tokens" if n > 3 else "tool_use",
                                   content=[SimpleNamespace(type="tool_use", input={"shows": shows})])
        fake, calls = self.client(reply)
        with mock.patch.dict(sys.modules, {"anthropic": fake}):
            got = ai_extract.extract("", source="email", images=[("image/png", str(i).encode()) for i in range(1, 10)])
        self.assertEqual(calls, [6, 3, 3, 3])
        self.assertEqual([(s.title, s.flyer_index) for s in got], [(f"Act {i}", i) for i in range(1, 10)])

    def test_text_only_is_one_read(self):
        fake, calls = self.client(lambda n, f: SimpleNamespace(stop_reason="tool_use", content=[]))
        with mock.patch.dict(sys.modules, {"anthropic": fake}):
            self.assertEqual(ai_extract.extract("hello", source="email"), [])
        self.assertEqual(calls, [0])

    def test_large_screenshot_is_shrunk_not_dropped(self):
        from PIL import Image
        out = io.BytesIO()
        Image.frombytes("RGB", (1290, 1400), os.urandom(1290 * 1400 * 3)).save(out, "PNG")
        self.assertGreater(len(out.getvalue()), run_email.MAX_IMAGE_BYTES)
        msg = EmailMessage()
        msg.set_content("slides")
        msg.add_attachment(out.getvalue(), maintype="image", subtype="png", filename="1.png")
        _, images = run_email.message_parts(msg)
        self.assertEqual(images[0][0], "image/jpeg")
        self.assertLessEqual(len(images[0][1]), run_email.MAX_IMAGE_BYTES)


class TestEmails(unittest.TestCase):
    NOW = datetime(2026, 12, 30, 15, 13, tzinfo=timezone.utc)

    def row(self, title, hours):
        return {"title": title, "venue_name": "Why Kiki", "starts_at": (self.NOW + timedelta(hours=hours)).isoformat(),
                "source": "mato"}

    def test_heads_up_only_when_a_show_is_close(self):
        self.assertIsNone(run_approvals.build_soon([self.row("Later", 24 * 9), self.row("Gone", -5)], self.NOW))
        subject, body = run_approvals.build_soon([self.row("Silent Disco", 50), self.row("Later", 24 * 9)], self.NOW)
        self.assertEqual(subject, "Music in SLC: 1 show to approve soon")
        self.assertIn("Silent Disco", body)
        self.assertNotIn("Later", body)

    def test_guide_reminder_on_thursday_only(self):
        reader = mock.MagicMock()
        reader._get.return_value = []
        self.assertIsNone(run_approvals.guide_note(reader, self.NOW))
        thursday = self.NOW + timedelta(days=1)
        self.assertIn("theblendslc", run_approvals.guide_note(reader, thursday))
        reader._get.return_value = [{"source": "guide:emailed"}]
        self.assertIsNone(run_approvals.guide_note(reader, thursday))

    def test_digest_names_the_gaps(self):
        rows = [{"venue_name": "Asher Adams", "city": "Salt Lake City"}, {"venue_name": "Asher Adams", "city": None},
                {"venue_name": "Soundwell", "city": None}, {"venue_name": "Secret location", "city": None}]
        lines = "\n".join(run_digest.coverage_section([], rows, VENUES, load_guides()))
        self.assertIn("No local guide has been read this week", lines)
        self.assertIn("Asher Adams (2 shows)", lines)
        self.assertNotIn("Secret location", lines)
        self.assertIn("Keys On Main", lines)
        _, body = run_digest.build([], 2, coverage_lines=["GAPS"])
        self.assertIn("GAPS", body)


if __name__ == "__main__":
    unittest.main()

"""Read the musicinslc@gmail.com inbox and turn show announcements into listings.

Connects over IMAP with a Gmail app password (no OAuth tokens to expire), reads mail from
the last INBOX_LOOKBACK_DAYS days without marking it read, and sends each new message's
text and flyer images to the AI reader. Shows land in the review queue on the admin page,
except mail from TRUSTED_SENDERS, which publishes directly.

It also reads lists pasted into the admin page's Paste a list box (open show_list requests
marked pasted), such as a run of dates a band texted. Those shows always wait for review.

Usage:
    python run_email.py
    DRY_RUN=1 python run_email.py     # print extracted shows, write nothing
"""
from __future__ import annotations

import email
import imaplib
import io
import json
import re
import sys
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr
from collections import Counter

from bs4 import BeautifulSoup

from slclive import ai_extract, enrich, guides, listing_extras, music_filter, settings
from slclive.db import DB
from slclive.links import artist_key
from slclive.normalize import TZ, in_coverage_area, load_venues, resolve, town

IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_IMAGE_BYTES = 3_500_000     # 5 MB once encoded for the reader; larger pictures are shrunk
MAX_MESSAGES_PER_RUN = 60
MAX_PASTED_PER_RUN = 20

PASTE_CONTEXT = (
    "This is a list of shows pasted into a local concert calendar's admin page, usually copied from "
    "a text message a band or venue sent. It was pasted on {pasted}. Dates without a year fall near "
    "that day: a date shortly before it has already happened, so leave it out rather than moving it "
    "to next year. Times such as \"7-10\" or \"8-10\" are evening start and end times (19:00, 20:00). "
    "When a line names one performer and a venue, that performer is the headliner of that show. " + guides.READER_NOTE
)


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def fit_image(media_type: str, data: bytes) -> tuple[str, bytes] | None:
    """A phone screenshot can be over the reader's size limit. Shrink it instead of losing it."""
    if len(data) <= MAX_IMAGE_BYTES:
        return media_type, data
    try:
        from PIL import Image
        picture = Image.open(io.BytesIO(data)).convert("RGB")
        picture.thumbnail((2000, 2000))
        out = io.BytesIO()
        picture.save(out, "JPEG", quality=88)
        return "image/jpeg", out.getvalue()
    except Exception as e:
        print(f"     a {len(data) // 1000} KB image couldn't be read: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def message_parts(msg: Message) -> tuple[str, list[tuple[str, bytes]]]:
    """Return (plain text, [(media_type, bytes)]) for a message, preferring text/plain."""
    plain, html, images = [], [], []
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.is_multipart():
            continue
        payload = part.get_payload(decode=True) or b""
        if ctype in IMAGE_TYPES and len(payload) > 2_000:
            image = fit_image(ctype, payload)
            if image:
                images.append(image)
        elif ctype == "text/plain" and part.get_content_disposition() != "attachment":
            plain.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
        elif ctype == "text/html" and part.get_content_disposition() != "attachment":
            soup = BeautifulSoup(payload.decode(part.get_content_charset() or "utf-8", "replace"), "html.parser")
            for a in soup.find_all("a", href=True):
                a.append(f" [{a['href']}]")
            html.append(soup.get_text("\n"))
    text = "\n".join(plain) if plain else "\n".join(html)
    return text.strip(), images


def is_trusted(sender: str) -> bool:
    sender = sender.lower()
    return any(sender == t or (t.startswith("@") and sender.endswith(t)) for t in settings.TRUSTED_SENDERS)


def attach_flyer(db: DB, show, images: list[tuple[str, bytes]]) -> None:
    """Store the attached image the reader picked as this show's flyer."""
    n = show.flyer_index
    if not (1 <= n <= len(images)):
        return
    media_type, data = images[n - 1]
    try:
        url = db.upload_flyer(data, media_type)
    except Exception as e:
        print(f"     flyer upload failed: {e}", file=sys.stderr)
        return
    if url:
        show.image_url, show.image_kind = url, "flyer"


def keep_band_links(db: DB, show, trusted: bool) -> None:
    """Links from a trusted sender go straight to the band's entry. Otherwise the headliner's
    link waits on the show for an admin to check when they review it."""
    if trusted and not db.dry_run:
        for name, links in show.artist_links.items():
            db.save_artist(name, links, "email")
        return
    head = artist_key((show.artists or [show.title])[0])
    for name, links in show.artist_links.items():
        if artist_key(name) == head and links:
            show.artist_url = next(iter(links.values()))
            return


def outside_area(city: str | None) -> bool:
    """True when the message names a town the calendar doesn't cover. Checked before venue
    matching, so a show in Tooele or Layton isn't filed under a covered venue of the same name."""
    c = town(city)
    if not c or in_coverage_area(c) or c in ("slc", "s.l.c.", "salt lake"):
        return False
    return True


def save_show(db: DB, show, venues, trusted: bool) -> None:
    venue = next((v for v in venues if v.slug == show.venue_slug), None)
    enrich.fill_genres(show, venue)
    keep_band_links(db, show, trusted)
    if db.dry_run:
        print(json.dumps({k: v for k, v in show.to_row().items() if v not in (None, [], "")}, default=str))
    else:
        db.upsert_show(show, venue)


def read_pasted_lists(db: DB, venues) -> int:
    """Turn lists pasted on the admin page into shows waiting for review."""
    try:
        rows = db._get("requests", {
            "select": "id,name,email,message,details,created_at",
            "kind": "eq.show_list", "status": "eq.open", "details->>pasted": "eq.yes",
            "order": "created_at", "limit": MAX_PASTED_PER_RUN,
        })
    except Exception as e:  # before migration 005 the table doesn't exist
        print(f"pasted lists skipped: {type(e).__name__}: {e}", file=sys.stderr)
        return 0
    today = datetime.now(TZ).date()
    total = 0
    for r in rows:
        text = (r.get("message") or "").strip()
        sender = r.get("name") or "admin"
        pasted = datetime.fromisoformat(r["created_at"]).astimezone(TZ)
        shows = []
        if text:
            try:
                shows = ai_extract.extract(
                    text, source="pasted", status="pending",
                    context=PASTE_CONTEXT.format(pasted=pasted.strftime("%A, %B %d, %Y")),
                )
            except Exception as e:
                print(f"FAIL pasted list {r['id']}: {type(e).__name__}: {e}", file=sys.stderr)
                continue  # left open, so it is retried next run
        report = guides.Report() if guides.is_guide(shows) else None
        has_year = bool(re.search(r"\b20\d\d\b", text))
        kept = past = 0
        for raw_show in shows:
            if music_filter.is_sports(raw_show.title):
                continue
            day = raw_show.starts_at.date()
            # A date already gone, or one pushed a year ahead because the list gave no year
            if day < today or (not has_year and (day - pasted.date()).days > 300):
                past += 1
                continue
            if outside_area(raw_show.city):
                continue
            nameless = guides.no_lineup(raw_show)
            show = resolve(raw_show, venues)
            if not show:
                continue
            show.submitter_email = r.get("email")
            show.submitter_notes = f"Pasted list from {sender}"[:500]
            if report and not guides.compare(db, show, nameless, report):
                kept += 1
                continue
            save_show(db, show, venues, trusted=False)
            kept += 1
        details = {**(r.get("details") or {}), "read_at": datetime.now(TZ).isoformat(timespec="seconds"),
                   "shows_found": kept, "already_past": past, "left_out": len(shows) - kept - past}
        db._patch("requests", {"id": r["id"]}, {"status": "done", "details": details})
        if report and report.total:
            guides.log(db, "pasted", report)
        total += kept
        print(f"ok   pasted list from {sender}: {kept} shows, {past} already past", file=sys.stderr)
    return total


def main() -> int:
    if not ai_extract.available():
        print("ANTHROPIC_API_KEY is not set; the inbox reader needs it", file=sys.stderr)
        return 1

    db = DB()
    venues = list(load_venues())
    db.sync_venues(venues)
    db.clear_past_pending()

    pasted_total = read_pasted_lists(db, venues)
    if not settings.INBOX_APP_PASSWORD:
        print("INBOX_APP_PASSWORD is not set; skipping inbox", file=sys.stderr)
        db.log_run("email", True, found=pasted_total, inserted=db.stats["inserted"], updated=db.stats["updated"])
        return 0

    imap = imaplib.IMAP4_SSL(settings.INBOX_IMAP_HOST)
    imap.login(settings.INBOX_ADDRESS, settings.INBOX_APP_PASSWORD)
    imap.select("INBOX", readonly=True)
    since = (datetime.now() - timedelta(days=settings.INBOX_LOOKBACK_DAYS)).strftime("%d-%b-%Y")
    _, data = imap.search(None, f'(SINCE "{since}")')
    ids = data[0].split()[-MAX_MESSAGES_PER_RUN:]

    total = pasted_total
    for num in ids:
        _, hdr = imap.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        header_bytes = hdr[0][1] if hdr and isinstance(hdr[0], tuple) else b""
        message_id = email.message_from_bytes(header_bytes).get("Message-ID", "").strip() or f"imap-{num.decode()}"
        if db.email_processed(message_id):
            continue
        _, raw = imap.fetch(num, "(BODY.PEEK[])")
        msg = email.message_from_bytes(raw[0][1])
        subject = _decode(msg.get("Subject"))
        sender = parseaddr(_decode(msg.get("From")))[1]
        text, images = message_parts(msg)
        if not text and not images or msg.get("X-MusicInSLC-Digest"):   # empty, or our own weekly digest
            db.mark_email(message_id, subject, sender, 0)
            continue

        trusted = is_trusted(sender)
        try:
            shows = ai_extract.extract(
                f"Subject: {subject}\nFrom: {sender}\n\n{text}",
                images=images,
                source="email",
                status="published" if trusted else "pending",
                context="This is an email sent to a local concert calendar's inbox. It may be a venue "
                        "newsletter, a band asking to be listed, a forwarded flyer, screenshots of a local "
                        "guide's weekly lineup, or unrelated mail. " + guides.READER_NOTE,
            )
        except Exception as e:
            print(f"FAIL {subject[:60]!r}: {type(e).__name__}: {e}", file=sys.stderr)
            continue  # not marked processed, so it is retried next run

        kept = 0
        report = guides.Report() if guides.is_guide(shows) else None
        per_image = Counter(s.flyer_index for s in shows)
        for raw_show in shows:
            if music_filter.is_sports(raw_show.title) or outside_area(raw_show.city):
                continue
            if per_image[raw_show.flyer_index] >= 3:
                raw_show.flyer_index = 0    # a page of listings, not this show's flyer
            nameless = guides.no_lineup(raw_show)
            show = resolve(raw_show, venues)
            if not show:
                continue
            show.submitter_email = sender
            show.submitter_notes = f"From email: {subject}"[:500]
            if report and not guides.compare(db, show, nameless, report):
                kept += 1
                continue
            attach_flyer(db, show, images)
            save_show(db, show, venues, trusted)
            kept += 1
        db.mark_email(message_id, subject, sender, kept)
        if report and report.total:
            guides.log(db, "emailed", report)
            print(f"     guide: {report.summary()}", file=sys.stderr)
        total += kept
        print(f"ok   {subject[:60]!r} from {sender}: {kept} shows{' (trusted)' if trusted else ''}", file=sys.stderr)

    imap.logout()
    db.log_run("email", True, found=total, inserted=db.stats["inserted"], updated=db.stats["updated"])
    # Flyers and band links for new and newly approved shows, a smaller batch each hour
    listing_extras.run(db, flyer_limit=20, link_limit=15, description_limit=10)
    print(f"done: {total} shows from email", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

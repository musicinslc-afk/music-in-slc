"""Sorts a mixed-use venue's events into live music, not music, and unclear.

Used by venues with `music_only: true` in venues.yaml (bars, breweries and lounges whose
calendars also carry drag shows, screenings, trivia, food trucks and parties). Only events that
clearly say music are kept, so the calendar and the review queue stay free of everything else."""
from __future__ import annotations

import re

from .models import Show

MUSIC = re.compile(
    r"\b(live music|live band|band|bands|concert|jazz|blues|funk|soul|r&b|hip[- ]?hop|rap|reggae|rock|punk|"
    r"metal|folk|bluegrass|country|americana|acoustic|singer|songwriter|open mic|jam|orchestra|symphony|"
    r"quartet|trio|duo|ensemble|choir|dj|djs|techno|tech house|house music|edm|electronic|disco|salsa|cumbia|"
    r"mariachi|samba|bossa|vinyl|live set|performances? by|music)\b", re.I)
NOT_MUSIC = re.compile(
    r"\b(drag|divas|screening|watch party|viewing party|housewives|trivia|bingo|comedy|comedian|stand-?up|"
    r"karaoke|costume contest|match night|speed dating|singles|dating|yoga|paint|sip and|market|brunch|"
    r"game night|board games|book club|fundraiser|networking|private event|closed|cocktail|negroni|"
    r"happy hour|tasting|wine night|food truck|painting|pumpkin|swap|charity|cinema|film|movie|pop-?up|"
    r"run club|runners|pixels|pairing|workshop|book fair|costume party)\b", re.I)

# Sports and other games. These win over music words, so "Utah Jazz vs. Lakers" is a game, not a jazz night.
SPORTS = re.compile(
    r"\b(nba|wnba|nhl|nfl|mls|nwsl|ncaa|basketball|(?<!american )football|soccer|hockey|baseball|softball|"
    r"volleyball|lacrosse|rugby|wrestling|wwe|aew|ufc|mma|boxing match|fight night|rodeo|bull riding|"
    r"monster jam|monster trucks|supercross|motocross|nascar|drag racing|roller derby|kentucky derby|derby party|"
    r"marathon|fun run|5k|10k|golf|pickleball|cornhole|esports|gymnastics|figure skating|globetrotters|"
    r"utah jazz|vs\.? (?:the )?jazz$|^jazz vs\.?|utah mammoth|utah hockey club|real salt lake|rsl|utah royals|salt lake bees|utah grizzlies|"
    r"utah utes|byu cougars|utah tech|weber state wildcats|uvu wolverines|playoffs?|tournament|championships?|game day|gameday|"
    r"tip-?off|puck drop|season opener|home opener|tailgate party|watch party|viewing party)\b", re.I)
VERSUS = re.compile(r"\b(vs\.?|versus)(\s|$)", re.I)


def is_sports(title: str) -> bool:
    """A game, match or race rather than a show. "X vs. Y" counts unless the title also says music."""
    title = title or ""
    return bool(SPORTS.search(title)) or bool(VERSUS.search(title) and not MUSIC.search(title))


GENRE_WORDS = re.compile(r"\b(jazz|blues|funk|soul|reggae|folk|bluegrass|country|americana|techno|house|"
                         r"salsa|cumbia|samba|bossa nova|hip[- ]?hop|rock|punk|metal|disco)\b", re.I)


def classify(show: Show) -> str:
    """'music', 'not_music' or 'unclear'."""
    title = show.title or ""
    if is_sports(title):
        return "not_music"
    text = f"{title} {show.description or ''}"
    music_title, music_any = MUSIC.search(title), MUSIC.search(text)
    other_title, other_any = NOT_MUSIC.search(title), NOT_MUSIC.search(text)
    if music_title and not other_title:
        return "music"
    if other_title and not music_title:
        return "not_music"
    if music_any and not other_any:
        return "music"
    if other_any and not music_any:
        return "not_music"
    return "unclear"


# On an arts center's calendar beside its concerts
STAGE = re.compile(r"\b(ballet|nutcracker|danc(e|es|ing)|choreograph\w*|the musical|musical theatre|a new musical|"
                   r"theat(re|er) (for|presents)|on stage|play|illusionist|magician|lecture|exhibition|conference|"
                   r"open gallery|bookbinding|season tickets?)\b", re.I)


def hold_unclear(shows: list[Show]) -> list[Show]:
    """For arts centers, where a title is often only the artist's name: clear music publishes,
    plays, dance and film are dropped, and the rest wait for review."""
    kept = []
    for show in shows:
        title = show.title or ""
        # "West Side Story in Concert" and "Ballet Folklorico with live mariachi" are still music
        if classify(show) == "not_music" or (STAGE.search(title) and not MUSIC.search(title)):
            continue
        if not MUSIC.search(title):
            show.status = "pending"
        add_genre_words(show)
        kept.append(show)
    return kept


def title_is_music(title: str) -> bool:
    return bool(MUSIC.search(title or "")) and not NOT_MUSIC.search(title or "") and not is_sports(title)


def add_genre_words(show: Show) -> None:
    """Genres named in the title or blurb ('Jazz Night', 'Techno, Tech House'), when a source gives none."""
    if not show.raw_genres:
        show.raw_genres = sorted({m.lower() for m in GENRE_WORDS.findall(f"{show.title} {show.description or ''}")})


# Opening hours printed among the acts on a lineup poster: "Christmas Eve Open 2-10PM", "Closed Christmas Day"
HOURS = re.compile(r"\bopen\b.*\d\s*(?:am|pm)\b|^closed\b|\bclosed$", re.I)


def apply(shows: list[Show], lineup: bool = False) -> list[Show]:
    """Keep the music. In a lineup poster most entries are just a band's name, and the AI reader was
    already told to record only live music, so there only what clearly isn't music is dropped."""
    kept = []
    for show in shows:
        kind = classify(show)
        if lineup and HOURS.search(show.title or ""):
            continue
        if kind == "not_music" or (kind == "unclear" and not lineup):
            continue
        add_genre_words(show)
        kept.append(show)
    return kept

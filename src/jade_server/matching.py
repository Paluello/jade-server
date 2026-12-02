"""Is this album already in the library? One answer for the search, the request and the worker.

Names are compared loosely: accents, case, punctuation, "The ", "&" and edition words such as
"Remastered 2011" or "Deluxe Edition" don't make two albums different. A MusicBrainz id in the tags
is the strongest proof; names are the fallback for untagged files.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jade_server.clients.jellyfin import LibraryAlbum
from jade_server.models import LibraryTrackRow
from jade_server.naming import clean

log = logging.getLogger("jade_server.matching")

EDITION_WORDS = re.compile(
    r"\b(remaster(ed)?|deluxe|expanded|edition|anniversary|bonus|reissue|re-?issue|special|collector'?s?"
    r"|legacy|super|digital|mono|stereo|version|explicit|clean)\b",
    re.IGNORECASE,
)
YEAR_SUFFIX = re.compile(r"\s*\((19|20)\d\d\)\s*$")


# Letters that don't lose their accent by decomposing.
LETTERS = str.maketrans({"æ": "ae", "œ": "oe", "ø": "o", "ß": "ss", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ı": "i"})


def normal(text: str | None) -> str:
    """Lower case, no accents, letters and digits only (any script), single spaces."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold().translate(LETTERS)
    text = text.replace("&", " and ")
    return " ".join("".join(c if c.isalnum() else " " for c in text).split())


def artist_key(name: str | None) -> str:
    """Without "The" and without spaces: "Giorgiocanali" and "Giorgio Canali" are the same."""
    key = normal(name)
    key = key[4:] if key.startswith("the ") else key
    return key.replace(" ", "")


JOINERS = ("and", "feat", "with", "con")


def same_artist(a: str, b: str) -> bool:
    """Same key, or one is the other plus guests: "Giorgio Canali" and "Giorgio Canali & Rossofuoco"."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return bool(short) and long.startswith(short) and long[len(short) :].startswith(JOINERS)


def album_key(title: str | None) -> str:
    """The album title without "(Remastered)", "[Deluxe]", " - 2011 Remaster" and the like."""
    text = YEAR_SUFFIX.sub("", title or "")
    text = re.sub(r"[(\[][^)\]]*[)\]]", " ", text)
    # "Abbey Road - Remastered 2009", "Rumours: Super Deluxe": drop a tail that only names an edition.
    for separator in (" - ", " – ", " — ", ": "):
        head, sep, tail = text.partition(separator)
        if sep and EDITION_WORDS.search(tail):
            text = head
            break
    key = normal(text) or normal(title)
    return key.replace(" ", "")


@dataclass(frozen=True)
class OwnedAlbum:
    """An album found in the library, and how we know."""

    name: str
    artist: str
    how: str  # "musicbrainz", "name" or "folder"
    album_id: str | None = None

    def json(self) -> dict:
        return {"name": self.name, "artist": self.artist, "how": self.how, "albumId": self.album_id}


@dataclass(frozen=True)
class LibraryEntry:
    album_id: str | None
    name: str
    artist: str
    release_group_id: str | None


async def indexed_albums(session: AsyncSession) -> list[LibraryEntry]:
    """One row per album of the last library index."""
    rows = await session.execute(
        select(
            LibraryTrackRow.album_id,
            func.max(LibraryTrackRow.album),
            func.max(LibraryTrackRow.album_artist),
            func.max(LibraryTrackRow.release_group_mbid),
        ).group_by(LibraryTrackRow.album_id)
    )
    return [LibraryEntry(a, n or "", r or "", g) for a, n, r, g in rows if n]


class Lookup:
    """Albums keyed by MusicBrainz id and by loose (artist, title), for many questions in a row.

    Same name with different MusicBrainz ids means different albums (Paolo Conte has four "Paolo Conte"):
    a name match only counts when one side has no id."""

    def __init__(self, entries: list[LibraryEntry], how_name: str = "name") -> None:
        self.by_id: dict[str, LibraryEntry] = {}
        self.by_title: dict[str, list[tuple[str, LibraryEntry]]] = {}
        self.how_name = how_name
        for e in entries:
            if e.release_group_id:
                self.by_id.setdefault(e.release_group_id.lower(), e)
            self.by_title.setdefault(album_key(e.name), []).append((artist_key(e.artist), e))

    def find(self, release_group_id: str | None, artist: str, title: str) -> OwnedAlbum | None:
        wanted = (release_group_id or "").lower()
        e = self.by_id.get(wanted) if wanted else None
        if e:
            return OwnedAlbum(e.name, e.artist, "musicbrainz", e.album_id)
        key = album_key(title)
        if not key:
            return None
        wanted_artist = artist_key(artist)
        candidates = [
            (artist_key_, e)
            for artist_key_, e in self.by_title.get(key, [])
            if same_artist(artist_key_, wanted_artist) and (not wanted or not e.release_group_id)
        ]
        # The exact artist first, then the same artist with guests.
        candidates.sort(key=lambda pair: pair[0] != wanted_artist)
        if candidates:
            e = candidates[0][1]
            return OwnedAlbum(e.name, e.artist, self.how_name, e.album_id)
        return None


def match(entries: list[LibraryEntry], release_group_id: str | None, artist: str, title: str) -> OwnedAlbum | None:
    return Lookup(entries).find(release_group_id, artist, title)


def match_folder(music_dir: Path, artist: str, title: str) -> OwnedAlbum | None:
    """An album folder under the artist's folder with the same title (catches albums Jellyfin hasn't seen yet)."""
    wanted_artist, wanted_title = artist_key(artist), album_key(title)
    try:
        artists = [d for d in music_dir.iterdir() if d.is_dir() and not d.name.startswith(".")]
    except OSError:
        return None
    for artist_dir in artists:
        if not same_artist(artist_key(artist_dir.name), wanted_artist) and artist_dir.name != clean(artist or ""):
            continue
        try:
            for album_dir in artist_dir.iterdir():
                if album_dir.is_dir() and album_key(album_dir.name) == wanted_title:
                    return OwnedAlbum(album_dir.name, artist_dir.name, "folder")
        except OSError:
            continue
    return None


def live_entries(albums: list[LibraryAlbum], artist: str | None = None) -> list[LibraryEntry]:
    """Albums Jellyfin returned just now; `artist` when they were listed by artist (their own tag may differ)."""
    return [LibraryEntry(None, a.name, artist or a.artist, a.release_group_id) for a in albums]


async def find_owned(
    session: AsyncSession, services, release_group_id: str | None, artist: str, title: str
) -> OwnedAlbum | None:
    """Looks in the library index, then asks Jellyfin, then looks at the folders. Never raises."""
    found = match(await indexed_albums(session), release_group_id, artist, title)
    if found:
        return found
    jellyfin = services.jellyfin
    live: list[LibraryAlbum] = []
    for lookup in (lambda: jellyfin.albums_by_artist(artist), lambda: jellyfin.search_albums(title)):
        try:
            live.extend(await lookup())
        except Exception as error:  # noqa: BLE001 - the index and the folders still answer
            log.warning("library check on Jellyfin failed: %s", error)
    found = match(live_entries(live), release_group_id, artist, title)
    if found:
        return found
    return match_folder(services.settings.music_dir, artist, title)

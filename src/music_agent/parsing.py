"""Turning names into the strings we compare, and back.

The fold lives here and nowhere else, so query building, matching and dedupe agree by construction — the
database stores NFC while `os.walk` returns NFD, so a byte comparison is not an option.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath

from anyascii import anyascii

# Artists joined into one credit. The `x` and `versus` forms need their spaces, so that an artist
# called Malcolm X is not split in two.
_CREDIT_SEP = re.compile(
    r"\s*(?:&|,|\bfeat\.|\bft\.|\bfeaturing\b|\bversus\b|\bvs\.?)\s*|\s+x\s+",
    re.IGNORECASE,
)

_PARENTHESISED = re.compile(r"\(([^()]*)\)")
_TRAILING_PARENS = re.compile(r"\s*\([^()]*\)\s*$")
_TRAILING_BRACKET = re.compile(r"\s*\[([^\]]*)\]\s*$")

# A bracket that is really a code: uppercase letters and digits, nothing else.
_CODE_LIKE = re.compile(r"[A-Z0-9][A-Z0-9 \-]*")

# The track number peers prefix a filename with: `12 Delphium`, `01 Xtal`, `A1 - Xtal`, `1-10. Title`.
_TRACK_PREFIX = re.compile(r"^\s*(?:[A-Za-z]{1,2}\s*)?\d{1,3}\s*(?:[-._)]\s*|\s+)")

# Markers peers write that are metadata rather than part of a name.
KNOWN_MARKERS = frozenset({"digi only", "vinyl only", "web"})


def fold(text: str) -> str:
    """The one comparison fold: Latin accents stripped, punctuation to spaces, case folded, whitespace
    collapsed. Only a mark following an ASCII letter is dropped, because that is what a Latin accent
    decomposes to; Japanese voicing and Cyrillic marks are parts of letters, and folding them would
    collide two different names rather than unify one.
    """
    decomposed = unicodedata.normalize("NFKD", unicodedata.normalize("NFC", text))
    kept: list[str] = []
    for ch in decomposed:
        if unicodedata.combining(ch) and kept and kept[-1].isascii():
            continue
        kept.append(ch)

    spaced = "".join(
        ch if (ch.isalnum() or unicodedata.combining(ch)) else " " for ch in kept
    )
    return unicodedata.normalize("NFC", " ".join(spaced.casefold().split()))


# A parenthetical that credits somebody is not a version. `Galbi (feat Leïla Koumiya)` is one track, with or
# without the credit, and reading the credit as a mix made a request demand a version by that name — so the
# file that *is* the track came out a wrong version and was rejected (2026-10-13).
_CREDITS = frozenset({"feat", "ft", "featuring", "with"})


def extract_mix(name: str) -> str:
    """The last parenthesised group that is not a credit — 'Original Mix', a remixer's name, or '' — wherever
    it sits in the name.

    Read from the whole string, never from a filename stem: a title holds dots of its own, and taking
    `E.T. (Tiesto Remix)` for a file name lost the version, so the request asked for the original.

    A credit is not a mix: `(feat X)` and `(ft. X)` are skipped, so `Six (Some Remix) (feat. X)` is still
    that remix.
    """
    for group in reversed(_PARENTHESISED.findall(name)):
        if not is_credit(group):
            return group.strip()
    return ""


def is_credit(group: str) -> bool:
    """Whether a parenthesised group credits somebody — `(feat. X)`, `(ft X)`, `(with X)`."""
    return fold(group).split(" ")[0] in _CREDITS


def strip_code_tail(name: str) -> str:
    """Drop a trailing bracket only when it is a code, never when it is part of the name:
    `Ø [Phase] - Burden Of Proof` keeps its bracket, or the artist would become `Ø`.
    """
    match = _TRAILING_BRACKET.search(name)
    if not match:
        return name
    inner = match.group(1).strip()
    if inner.lower() not in KNOWN_MARKERS and not _CODE_LIKE.fullmatch(inner):
        return name
    return name[: match.start()].strip() or name


def bracketed_version(name: str) -> str:
    """A trailing `[…]` on a file's stem that reads as words, not a code, a video id or a label: `Idumea
    [vocals Shirley Collins]` names its version there, and read as unnamed it passed for another singer's take."""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    match = _TRAILING_BRACKET.search(stem)
    if not match or " " not in match.group(1).strip():
        return ""
    if strip_code_tail(stem) != stem or names_the_master(match.group(1)):
        return ""
    return match.group(1).strip()


def credits(text: str) -> list[str]:
    """Every artist credited in a string, in the order written and without repeats."""
    found: list[str] = []
    seen: set[str] = set()
    for part in _CREDIT_SEP.split(text):
        part = part.strip()
        folded = fold(part)
        if part and folded not in seen:
            seen.add(folded)
            found.append(part)
    return found


def _credit_words(parts: list[str]) -> frozenset[str]:
    """Every word of every name in a credit, folded."""
    return frozenset(word for part in parts for word in fold(part).split() if word)


def same_credit(one: str, other: str) -> bool:
    """Whether two credits name the same people, one of them possibly naming fewer.

    Built on `credits`, so the separators are the ones the splitter already knows: `A x B`, `A & B`, `A, B`
    and `A feat. B` are one collaboration written four ways, and the files themselves disagree about which,
    which is how one track arrives twice.

    This is never asked on its own. It is asked beside a title and a length that already agree, and the
    length is what decides — two different recordings of one title do not land within a second of each
    other. Two shapes are allowed once that holds: the same people, or the lead artist alone against the
    full credit (`Rødhåd` against `Rødhåd & Vril`), and a pair's own name against its members written out
    (`Dettmann | Klock` against `Marcel Dettmann & Ben Klock`).

    A credit naming fewer people is only credible when the other names more than one, or the solo artist
    `X` would be the same person as `Malcolm X`. An empty credit matches only another empty one: a track
    that names nobody cannot be evidence that somebody else's track is held.
    """
    left, right = credits(one), credits(other)
    left_words, right_words = _credit_words(left), _credit_words(right)
    if not left_words or not right_words:
        return left_words == right_words
    if left_words == right_words:
        return True
    shorter, longer = ((left, right) if len(left_words) < len(right_words) else (right, left))
    return _credit_words(shorter) <= _credit_words(longer) and len(longer) > 1


def primary_artist(text: str) -> str:
    """The first artist credited — the one the credit line leads with."""
    found = credits(text)
    return found[0] if found else ""


def appears_in(wanted: str, text: str) -> bool:
    """Containment on word boundaries, not a substring: `of` must not match `often`."""
    wanted_words = fold(wanted).split()
    if not wanted_words:
        return False
    words = fold(text).split()
    span = len(wanted_words)
    return any(words[i:i + span] == wanted_words for i in range(len(words) - span + 1))


def artist_appears(wanted: str, path: str) -> bool:
    """Is an artist the request names present in the peer's path?

    One is enough. A store credits everybody — composer, ensemble, conductor, remixer — and a peer files
    the track under one of them: asking for all of them refused `Andi Otto - Six (… remix).aif` for want
    of the two other names in its credit.

    The whole path is searched rather than the basename alone, because peers routinely leave the artist
    in the folder and name the file `12 Delphium.m4a`.
    """
    return any(appears_in(artist, path) for artist in credits(wanted))


def artists_conflict(wanted: str, heard: str) -> bool:
    """Whether two credits name nobody in common. Credits in different scripts cannot be compared, so they
    never conflict: a transliterated name would otherwise reject the right file."""
    if not wanted or not heard or _latin(wanted) != _latin(heard):
        return False
    return not (artist_appears(wanted, heard) or artist_appears(heard, wanted))


def _latin(text: str) -> bool:
    return any("a" <= ch <= "z" for ch in fold(text))


def latin(name: str, source_name: str = "") -> str:
    """A name in the Latin alphabet: as it is when it already is, else the source's own name when that one is,
    else transliterated letter by letter; Latin letters, accents included, are never touched."""
    if _in_latin(name):
        return name
    if source_name and _in_latin(source_name):
        return source_name
    return "".join(letter if _latin_letter(letter) else anyascii(letter) or letter for letter in name)


def _in_latin(text: str) -> bool:
    return all(_latin_letter(letter) for letter in text)


def _latin_letter(letter: str) -> bool:
    """Khmer or Devanagari vowel signs are marks, not letters, yet belong to their script all the same."""
    if letter.isascii() or not (letter.isalpha() or unicodedata.category(letter).startswith("M")):
        return True
    return unicodedata.name(letter, "").startswith(("LATIN", "COMBINING"))


def bare_title(text: str) -> str:
    """The title with its mix suffix and any trailing label code taken off.

    One definition, because the search query, the name matching in `rules` and the tracklist reader
    must agree about where a title ends.
    """
    title = strip_code_tail(text)
    mix_taken = False
    while group := _TRAILING_PARENS.search(title):
        credit = is_credit(group.group())
        if mix_taken and not credit:
            break
        mix_taken = mix_taken or not credit
        title = title[: group.start()]
    return title.strip()


def split_version(title: str) -> tuple[str, str]:
    """A title split at the dash a shop or a video site writes its version after: (title, version).

    `Faded - Extended Mix` → (`Faded`, `Extended Mix`), so the version reaches `extract_mix` instead of being
    dropped. A tail that names the master (`Dreams - 2004 Remaster`) goes, and one that names no version at
    all (`White Wedding - Pt. 1`, `Perfect Exceeder - (Tribute To …)`) goes as before, because becoming a mix
    would ask a peer for a version nobody wrote.
    """
    title = title.strip()
    head, _, tail = title.partition(" - ")
    head, tail = head.strip(), tail.strip()
    if not tail or not names_a_version(tail) or names_the_master(tail):
        return head or title, ""
    return head, tail


def song_title(name: str) -> str:
    """A store's title with the master it was drawn from taken off: `Dreams - 2004 Remaster` → `Dreams`.

    A shop writes which master, version or source an entry came from *after a dash* inside the title —
    `Stairway to Heaven - Remaster`, `Paranoid - 2012 - Remaster`, `Danger Zone - From "Top Gun" Original
    Soundtrack`. MusicBrainz carries these as bare titles, so a title kept whole resolves no reference at
    all: the recording `Dreams - 2004 Remaster` does not exist, the query returns nothing, and with no
    reference length to settle it the track is taken unchecked. Measured over three Spotify
    editorial playlists — 450 titles — 105 carry such a tail in 52 distinct forms, every one of them a
    master, a version or a source rather than the song's name; and over ten of them the verbatim title
    matched **0** MusicBrainz recordings against **208** for the same ten once the tail was off.

    So a master naming goes, a version of the track is written as `(version)` — the same reading
    `track_title` gives a parenthetical — and a tail that names no version goes as it always has.
    """
    title, version = split_version(name)
    return f"{title} ({version})" if version else title


# A version a shop or a video site appends that names the record's own master (`Original Mix`,
# `Album Version`), where it was taken from (`From "Men In Black" Soundtrack`), or the video that carried it
# (`Official Music Video`, `Remastered 2018`, `Full Album Stream`, `Mixed`). Not one of those is a recording
# on MusicBrainz, so carried as the mix it resolves no reference and matches no file a peer holds.
_MASTER_NAMINGS = frozenset({
    "original", "original mix", "original version", "album version", "album mix", "single version",
    "remaster", "remastered", "explicit", "clean", "mixed", "hd", "hq", "4k",
})

_SOURCE_PREFIXES = ("from ", "music from ", "theme from ")

# Whole words, never substrings: `Videodrome` holds `video` and `Alive` holds `live`, and reading either as
# the video's own label dropped a remix's version.
_NOISE_WORDS = frozenset({
    "official", "video", "audio", "lyric", "lyrics", "stream", "live", "topic",
    "remaster", "remastered", "visual", "visualiser", "visualizer",
})


def names_the_master(version: str) -> bool:
    """Whether a version names the record's own master, its source, or the video — not another recording."""
    if is_remix(version):
        return False
    text = fold(version)
    return (
        text in _MASTER_NAMINGS
        or text.startswith(_SOURCE_PREFIXES)
        or any(word in _NOISE_WORDS for word in text.split())
    )


def track_title(name: str) -> str:
    """A shop's or a video site's title as a request reads it: the bare name, plus a version when it is its
    own edit.

    A master naming has to come off, because carried as the mix it demands a file written `(Album Version)`,
    which is a spelling most peers do not use; a source and the video's own labels have to come off for a
    harder reason — no MusicBrainz recording carries one, so the request resolves nothing at all.

    A version that *is* its own edit has to stay, because dropping it is worse: the reference then resolves
    to the original's length, the entry's own file arrives at another length, and `rules` refuses it as
    `runs +78 s against the reference`. `23 (Zinc VIP)` under the original's length is a track nobody ever
    fetches.
    """
    title = song_title(name)
    # A video says what it is in brackets as often as in parentheses — `Ardina [Official Video]` — and a
    # bracket is also where a peer writes a label code, so only one that names the video comes off.
    bracketed = _TRAILING_BRACKET.search(title)
    if bracketed and names_the_master(bracketed.group(1)):
        title = title[: bracketed.start()].strip()
    if not title:
        return ""
    version = extract_mix(title)
    bare = bare_title(title)
    # The whole title was parenthesised, so it is the title and not a version suffix — the same reading
    # `tracklist.request_for` makes. Appending the version there would write it twice.
    if not bare:
        return title
    # A title can hold a bracket that is part of its name and a version besides — `Very Never (My Mind
    # Extends) (feat. …)` reports `My Mind Extends` as the version — so a version the bare name already
    # says is not written again.
    if not version or names_the_master(version) or fold(version) in fold(bare):
        return bare
    return f"{bare} ({version})"


# A bare title is the same version as `… (Original Mix)` / `… (Original Version)`, and every other suffix
# is its own version. Peers write one version a dozen ways — `original_mix`, `Original Mix`, `ORIGINAL MIX`
# — so the equivalence is on the folded text rather than on the spelling.
_ORIGINAL_MIXES = frozenset({"", "original", "original mix", "original version"})

# What makes a version somebody else's version rather than one of its own edits. Compared against folded
# text as whole words, so the entries are written folded — `re-edit` folds to `re edit`, and `flipside` is
# not a flip. A word list rather than a rule about who is named, because both spellings count: `(Made by
# Pete Remix)` and `(suray_remix)`.
_REMIX_MARKERS = ("remix", "rmx", "bootleg", "refix", "rework", "re edit", "reedit", "flip", "mashup")


def is_original(mix: str) -> bool:
    """Whether this names the original — `(Original Mix)`, `(Original Version)`, or nothing."""
    return fold(mix) in _ORIGINAL_MIXES


def is_remix(mix: str) -> bool:
    """Whether this names somebody else's version of the track."""
    padded = f" {fold(mix)} "
    return any(f" {marker} " in padded for marker in _REMIX_MARKERS)


# What a version calls itself when nobody else is credited: `Extended Mix`, `Radio Edit`, `Acoustic
# Version`. A tail holding none of these words (`Pt. 1`) is not a version to ask a peer for.
_VERSION_WORDS = frozenset({
    "mix", "version", "edit", "dub", "instrumental", "acapella", "cappella", "vip",
    "bootleg", "mashup", "flip", "rework", "refix", "remix",
})


def names_a_version(version: str) -> bool:
    """Whether a version names a version of the track — its own re-cut, or somebody else's edit."""
    return is_remix(version) or any(word in _VERSION_WORDS for word in fold(version).split())


def mix_matches(wanted: str, have: str) -> bool:
    """A bare request means the original, and a named version must be that version.

    `ENERGY` matches `ENERGY (Original Mix)` but not `ENERGY (Victor Ruiz Remix)`, and a remix satisfies
    only a request that names it. Text is compared folded, so `(Kate Stein Remix)` and
    `(kate_stein_remix)` are one remix.

    This is the *equivalence*, and it is what reference resolution filters with: a bare request has to
    resolve to the original's length, or the window it sets would reject the files that are the original.
    What a bare request is willing to *take* is wider, and lives in `rules.version_matches`.
    """
    if is_original(wanted):
        return is_original(have)
    return fold(wanted) == fold(have)


def search_query(artist: str, title: str) -> str:
    """`artist title`, and nothing else, folded.

    The mix suffix and any trailing label code come off, and no genre word is added — extra words
    return zero results, and peers routinely drop accents.
    """
    return fold(f"{artist} {bare_title(title)}")


def search_queries(artist: str, title: str) -> list[str]:
    """The queries worth asking, in order: the whole credit, then each credited artist on its own.

    A peer's path has to hold every word of a query, and a store credits more names than a peer writes —
    composer, ensemble, conductor, remixer. The whole credit of `Soundwalk Collective, Alif Hilal` answered
    nothing where the first name alone answered sixteen files.
    """
    named = credits(artist)
    alone = [search_query(one, title) for one in named] if len(named) > 1 else []
    return list(dict.fromkeys([search_query(artist, title), *alone]))


def fallback_query(artist: str, title: str) -> str | None:
    """The longest word of the first credited artist, and the title: asked when the whole credit answered nothing.

    The Soulseek server answers some multi-word artist phrases with nothing at all (`kendrick lamar`,
    `depeche mode`) while one word of the name and the title find the files. A single-word artist has
    nothing to drop.
    """
    named = credits(artist)
    words = fold(named[0]).split() if named else []
    if len(words) <= 1:
        return None
    return fold(f"{max(words, key=len)} {bare_title(title)}")


@dataclass(frozen=True)
class ParsedName:
    """What a peer's path says about itself."""

    artist: str
    title: str
    mix: str
    album_hint: str = ""
    # The title before a leading track number came off. A number is not always a track number —
    # `99 Luftballons` — so a caller that has the request title can check both readings.
    raw_title: str = ""


def parse_filename(path: str) -> ParsedName:
    """Read a peer's path back into its parts.

    Peers organise a share as `Artist/Album/Track`, so the leading track number comes off the basename
    and the folder above it becomes an album hint — shown to a human, never used to decide a match. An
    unnamed artist is left empty rather than guessed: the caller searches the whole path, because that is
    where it usually is.
    """
    source = PurePosixPath(path.replace("\\", "/"))
    name = source.name
    stem = name.rsplit(".", 1)[0] if "." in name else name
    mix = extract_mix(name)
    if mix:
        stem = _TRAILING_PARENS.sub("", stem).strip()

    artist, separator, title = stem.partition(" - ")
    if not separator:
        artist, title = "", stem
    title = strip_code_tail(title.strip())

    raw_title = title
    without_number = _TRACK_PREFIX.sub("", title).strip()
    if without_number:
        title = without_number
    return ParsedName(artist.strip(), title, mix, source.parent.name, raw_title)


def render(text: str) -> str:
    """What a peer sent, safe to print: control and format characters are dropped, not escaped.

    A share name is untrusted. Left raw it can move the cursor or reorder the line the human is choosing from.
    """
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))

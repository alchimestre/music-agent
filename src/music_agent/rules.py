"""The matching rule: what a candidate file is, and which one the system takes.

Ported from `tests/rules_reference.py`, the reference this rule is checked against track by track. Vocabulary
follows GLOSSARY.md: a candidate carries a *label* (what would happen to it), a track carries a
*decision* (what the human did) — the rule knows only about labels.

Pure by construction: no clock, no disk, no network, so every branch the map settled is testable
without a peer or a database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property
from pathlib import PurePosixPath

from .parsing import (
    appears_in,
    artist_appears,
    artists_conflict,
    bracketed_version,
    credits,
    extract_mix,
    fold,
    is_original,
    is_remix,
    mix_matches,
    parse_filename,
)

# A candidate's length may differ from the reference by this much and no more. Anything
# wider is not a near miss, it is a different file, and it is rejected rather than offered.
DURATION_WINDOW = 1

# Below this a lossy file is not worth taking, whatever its length says.
QUALITY_FLOOR = 192

# Below this a file is a preview clip, not a track. Tested before anything else, so a preview is
# never explained away as a wrong mix.
MIN_SECONDS = 60

# The extension decides, nothing is probed, and an ALAC-in-m4a is taken as lossy. Lossless is the lane
# that reaches the AIFF pipeline.
LOSSLESS_EXTENSIONS = frozenset({"flac", "wav", "aiff", "aif"})

# Everything else we take, as-is. `.aif` is listed because it is the same format as `.aiff` and peers use
# both — `place` renames it on the way into the lane, so `.aiff` is the only name the collection ever sees.
# Lossy means MP3 or AAC-in-m4a and nothing else, because those are the only two a rekordbox row can point
# at: a `.ogg` or an `.opus` is refused here rather than fetched and refused again at the import.
AUDIO_EXTENSIONS = LOSSLESS_EXTENSIONS | frozenset({"m4a", "mp3"})

# A folder named for these credits nobody, so it says nothing about who made the file inside it.
NO_ARTIST = frozenset({"va", "v a", "various", "various artists"})


class Label(Enum):
    """What would happen to a candidate if it were left alone."""

    READY = "Ready"
    UNCHECKED = "Unchecked length"
    NEEDS_YOU = "Needs you"
    REJECTED = "Rejected"


@dataclass(frozen=True)
class Request:
    """What is being asked for.

    `ref_duration` is the track's length in whole seconds — the source's own when it gives one, else the
    MusicBrainz recording length — or None when nothing could be resolved, and a None reference can never
    settle a track.

    `replaces` is the lossy copy the collection already holds, when this track is an upgrade. It makes the
    request *optional*: the collection already plays the track, so a file that cannot improve on that copy —
    or that nobody can check against it — is worth refusing rather than asking about.
    """

    artist: str
    title: str
    mix: str = ""
    ref_duration: int | None = None
    replaces: str = ""


@dataclass(frozen=True)
class Candidate:
    """One file a peer offered. `path` is the peer's own path, which is not a local path."""

    user: str
    path: str
    duration: int | None = None
    bitrate: int | None = None
    slots: bool = True
    size_bytes: int | None = None
    # The peer's advertised upload speed, from the search answer. A peer reporting none is usually firewalled
    # or a paid mirror, and is ordered last rather than spending a connect budget to prove it.
    speed: int | None = None

    @property
    def name(self) -> str:
        """The basename under either separator, since peers announce Windows paths."""
        return PurePosixPath(self.path.replace("\\", "/")).name

    @property
    def ext(self) -> str:
        return self.name.rsplit(".", 1)[-1].lower() if "." in self.name else ""

    @property
    def is_audio(self) -> bool:
        """A format we take. Anything else in a result — artwork, cue sheets, logs — is refused."""
        return self.ext in AUDIO_EXTENSIONS

    @property
    def lossless(self) -> bool:
        return self.ext in LOSSLESS_EXTENSIONS

    @property
    def mix(self) -> str:
        """The trailing parenthesised mix, defined once in `parsing` so that matching and query
        building cannot drift apart."""
        return extract_mix(self.name)


@dataclass(frozen=True)
class Verdict:
    """A candidate together with what the rule says about it."""

    candidate: Candidate
    label: Label
    reason: str

    @property
    def rejected(self) -> bool:
        return self.label is Label.REJECTED


@dataclass
class Track:
    """A request and everything offered against it."""

    request: Request
    candidates: list[Candidate] = field(default_factory=list)

    @cached_property
    def verdicts(self) -> tuple[Verdict, ...]:
        """Every candidate with its label, rejections included.

        Computed once per track, so asking four questions about a track does not classify its candidates
        four times. The cache is safe because a `Track` is a snapshot: the record it came from is what
        changes, and it builds a new `Track` when it does.
        """
        return tuple(classify(c, self.request) for c in self.candidates)


def hms(seconds: int | None) -> str:
    return "  ?  " if seconds is None else "%d:%02d" % (seconds // 60, seconds % 60)


def version_matches(candidate: Candidate, request: Request, *, length_agrees: bool = False) -> bool:
    """What a request is willing to take.

    A named version takes only that version. A bare request takes any version that is not somebody else's
    remix, which is wider than `parsing.mix_matches` — that one is the equivalence reference resolution
    filters with, and it has to stay narrow or a bare request would resolve to an extended mix's length.

    A store writes `Aeri (Remix)` and names the remixer in the credit, where a peer writes `Aeri (Vanoni
    Remix)`: a version prefixed with a credited artist is the version asked for.

    A file that names no version, at the length of the version asked for, is that version: the reference is
    the named version's own length, and a store's `(Versión Maxi)` is a label few peers copy.
    """
    if is_original(request.mix):
        return not is_remix(candidate.mix)
    named = candidate.mix or bracketed_version(candidate.name)
    if length_agrees and not named:
        return True
    if mix_matches(request.mix, named):
        return True
    return any(mix_matches(f"{artist} {request.mix}", named) for artist in credits(request.artist))


def _names_the_track(request: Request, path: str) -> bool:
    """Whether the basename carries the title, in either order: `Artist - Title` or `Title - Artist`."""
    parsed = parse_filename(path)
    if appears_in(request.title, parsed.title):
        return True
    if parsed.raw_title and appears_in(request.title, parsed.raw_title):
        return True
    return appears_in(request.title, parsed.artist) and artist_appears(request.artist, parsed.title)


def _judged_by_name(candidate: Candidate, request: Request, *, length_agrees: bool = False) -> Verdict | None:
    """What the file itself says, which no reference length is needed to read.

    A wrong artist, a wrong track, a wrong version, or a lossy file under the quality floor is not a question
    worth putting to a person, whether or not a length could have checked it. On 2026-10-13 a request for one
    remix was offered fifteen files of the same EP — six of them other tracks, most of the rest the original —
    because the queue's one question was asked before the name was read.
    """
    if not parse_filename(candidate.path).title:
        return Verdict(candidate, Label.NEEDS_YOU, "the filename names no track")

    if not artist_appears(request.artist, candidate.path):
        return Verdict(candidate, Label.REJECTED, "a different artist")

    # The artist is searched across the whole path, so a collector's `APOLLO\` folder once vouched for
    # `Guts - RETROSPECTIVE\05 Don't Sleep (Jamais À L'Heure).flac`. The name closest to the file decides.
    parsed = parse_filename(candidate.path)
    if artists_conflict(request.artist, parsed.artist) and not artist_appears(request.artist, parsed.title):
        return Verdict(candidate, Label.REJECTED, f"credited to {parsed.artist}")

    if not _names_the_track(request, candidate.path):
        return Verdict(candidate, Label.REJECTED, "a different track")

    # Below the floor a lossy file is ruled out rather than offered: 2026-10-12, these went to review
    # instead, and the queue that was read and answered is why this rule is here.
    if not candidate.lossless and candidate.bitrate is not None and candidate.bitrate < QUALITY_FLOOR:
        return Verdict(candidate, Label.REJECTED, f"{candidate.bitrate} kbps — below the quality floor")

    if not version_matches(candidate, request, length_agrees=length_agrees):
        return Verdict(candidate, Label.REJECTED, f"a different mix — {candidate.mix or 'unnamed'}")

    folder_artist = _folder_artist(parsed.album_hint)
    if not parsed.artist and artists_conflict(request.artist, folder_artist):
        return Verdict(candidate, Label.NEEDS_YOU, f"filed under {folder_artist}")
    return None


def _folder_artist(folder: str) -> str:
    """The artist an `Artist - Album` folder names, or '' when it names none."""
    artist, separator, _ = folder.partition(" - ")
    if not separator or fold(artist) in NO_ARTIST:
        return ""
    return artist.strip()


def classify(candidate: Candidate, request: Request) -> Verdict:
    """What would happen to this candidate if it were left alone.

    Order matters: a preview would otherwise be judged as a wrong mix, a length outside the window
    says more than a name ever could — the duration is the arbiter — and a wrong track outranks a
    wrong mix.
    """
    if not candidate.is_audio:
        return Verdict(candidate, Label.REJECTED, f"a .{candidate.ext} file, not one we take")

    if candidate.duration is not None and candidate.duration < MIN_SECONDS:
        return Verdict(candidate, Label.REJECTED, f"{hms(candidate.duration)} — a preview clip")

    if request.replaces:
        # An upgrade is optional: the collection already plays this track. So an offer that cannot improve on
        # the copy it holds, or that nobody can check against that copy, is ruled out rather than offered.
        # The pass has always refused a lossy upgrade — a lossy file is not better than the lossy one held —
        # and the queue used to show them anyway, which is what was read on 2026-10-12.
        if not candidate.lossless:
            return Verdict(candidate, Label.REJECTED,
                           "lossy, and the copy it would replace is lossy too")
        if candidate.duration is None or request.ref_duration is None:
            return Verdict(candidate, Label.REJECTED,
                           "nothing to check it against, and the copy held already plays")

    if candidate.duration is None or request.ref_duration is None:
        # Nothing can check the length, so the file stands on its name alone and is taken rather than asked
        # about: one offer is accepted as it is, and several are settled by the ladder. The length keeps its
        # job where it can do it — telling offers apart when the reference is known.
        named = _judged_by_name(candidate, request)
        if named is not None:
            return named
        if candidate.duration is None:
            return Verdict(candidate, Label.UNCHECKED, "the peer reports no length")
        return Verdict(candidate, Label.UNCHECKED, "no reference length for this track")

    offset = candidate.duration - request.ref_duration
    if abs(offset) > DURATION_WINDOW:
        return Verdict(candidate, Label.REJECTED, "runs %+d s against the reference" % offset)

    # The length says how big it is; the name says what it is. A run of the right duration is still the wrong
    # track. The artist is looked for across the whole path because peers keep it in the folder — `…\Aphex
    # Twin\Selected Ambient Works 85-92\12 Delphium.m4a` — and the title is looked for in the basename, which
    # is the one place a title is always written.
    named = _judged_by_name(candidate, request, length_agrees=True)
    if named is not None:
        return named

    if mix_matches(request.mix, candidate.mix):
        return Verdict(candidate, Label.READY, "same mix, length matches")
    # A bare request takes a non-remix version, so name the version that was taken rather than claiming the
    # two are the same mix.
    return Verdict(candidate, Label.READY, f"{candidate.mix or 'unnamed'}, same length as the reference")


def visible(track: Track) -> list[Verdict]:
    """The candidates worth showing. A rejection is never shown, so it needs no reason to read."""
    return [v for v in track.verdicts if not v.rejected]


def ready(track: Track) -> list[Verdict]:
    """The candidates that could be taken unattended."""
    return [v for v in track.verdicts if v.label is Label.READY]


def takeable(track: Track) -> list[Verdict]:
    """The candidates the system takes unattended: a checked one, and one whose length nobody could check."""
    return [v for v in track.verdicts if v.label in (Label.READY, Label.UNCHECKED)]


def taken(track: Track) -> bool:
    """Whether the system settles this track itself, picking between the takeable candidates by the ladder."""
    return bool(takeable(track))


def rank(candidate: Candidate) -> tuple[int, int, int]:
    """The ladder when several candidates are takeable: lossless, then the higher bitrate, then the faster
    peer.

    `slots` is not in the ladder: a peer with no free slot is a wait rather than a failure, and the search
    answer does not say how deep its queue is.
    """
    return (0 if candidate.lossless else 1, -(candidate.bitrate or 0), -(candidate.speed or 0))


def pick(track: Track) -> Verdict | None:
    """The candidate the system takes on its own, or None when nothing is takeable.

    A length checked against the reference outranks one that could not be checked at all; below that the
    ladder is blind to everything but lossless, bitrate and peer speed, so a tie goes to the first as
    offered. The choice is logged, and that log is what makes an arbitrary tie visible afterwards.
    """
    return min(takeable(track), key=ladder, default=None)


def ladder(verdict: Verdict) -> tuple[int, tuple[int, int, int]]:
    """The order in which the pass tries takeable offers."""
    return (0 if verdict.label is Label.READY else 1, rank(verdict.candidate))


def in_review(track: Track) -> bool:
    """A track a person has to settle: something is plausible and nothing is Ready."""
    return bool(visible(track)) and not taken(track)


def nothing_usable(track: Track) -> bool:
    """Every candidate was ruled out. The track is reported, never closed by itself."""
    return not visible(track)

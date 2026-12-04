"""The processing stage: staged downloads into the collection, identified and tagged on the way.

Identification fingerprints the download before conversion. Tags are written after placement and
normalization. Lossy files are never converted.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from mutagen import MutagenError

from . import genre, identify, state, tag
from .config import Config
from .lanes import Lanes, filename_for, own_script_name
from .parsing import artists_conflict, fold
from .rules import LOSSLESS_EXTENSIONS


class ProcessError(RuntimeError):
    """A file could not be taken from staging to the collection."""


class Unreadable(ProcessError):
    """The file is not audio this machine can decode — a download the peer delivered damaged."""


class WrongTrack(ProcessError):
    """The download is not the track asked for: its fingerprint or its length says so."""


# How far a measured length may sit from the requested one. Wider than `rules.DURATION_WINDOW`, because both
# sides are rounded here: fpcalc's length and the store's.
MEASURED_WINDOW = 2


# Identification is a fingerprint, an AcoustID lookup and a MusicBrainz lookup per file: network waits, not
# CPU. MusicBrainz keeps its one request a second behind its own lock, so more here only queues there.
IDENTIFIERS = 4


class NameTaken(ProcessError):
    """The lane already holds a file of that name, so this copy cannot be placed there."""

    def __init__(self, target: Path) -> None:
        super().__init__(f"a file of that name is already there: {target}")
        self.target = target


class Runner(Protocol):
    """How a canonical tool is invoked. Injected, so the tests can read the command line."""

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess: ...


# A converter or normalizer that accepts the file and then says nothing holds the whole stage with no line
# printed. Fifteen minutes is the same ceiling the Traktor import gets.
TOOL_TIMEOUT = 900.0


def execute(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=TOOL_TIMEOUT)
    except subprocess.TimeoutExpired as error:
        raise ProcessError(f"{Path(argv[0]).name} gave no answer in {int(TOOL_TIMEOUT)} s") from error
    except OSError as error:
        raise ProcessError(f"cannot run {Path(argv[0]).name}: {error.strerror or error}") from error


def _failure_detail(result: subprocess.CompletedProcess, said: str = "") -> str:
    """The last thing the tool said, for a failure message."""
    lines = (said or result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else "no output"


# The normalizer counts its own failures and exits 0 anyway, so the lines it prints are the only report of
# them: `ERROR: <path>` names the file, and the summary counts them.
_NORMALIZER_COUNT = re.compile(r"(\d+)\s+errors?\b")


def _normalizer_failures(stdout: str, folder: Path) -> tuple[dict[Path, str], int, str]:
    """Each file the normalizer failed with the line it printed under it, the count it reported, and the
    last complaint — which is all that is left when the count and the names disagree."""
    text = stdout or ""
    lines = [line.rstrip() for line in text.splitlines()]
    failed: dict[Path, str] = {}
    complaint = "no output"
    for position, line in enumerate(lines):
        if not line.startswith("ERROR:"):
            continue
        detail = lines[position + 1].strip() if position + 1 < len(lines) else ""
        failed[(folder / Path(line[len("ERROR:"):].strip())).resolve()] = detail or "failed"
        complaint = f"{line.strip()} {detail}".strip()
    counted = _NORMALIZER_COUNT.findall(text)
    return failed, int(counted[-1]) if counted else 0, complaint


@dataclass
class Tools:
    """What the stage reaches outside itself with, so a test can hand it fakes."""

    runner: Runner = execute
    hearing: identify.Hearing | None = None
    matches: identify.Matches | None = None
    brainz: identify.Brainz | None = None
    discogs: identify.Discogs | None = None
    vocabulary: Sequence[str] = field(default_factory=list)
    mappings: Mapping[str, str] = field(default_factory=dict)

    @property
    def identifies(self) -> bool:
        return self.hearing is not None and self.matches is not None and self.brainz is not None

    @classmethod
    def live(cls, config: Config, *, vocabulary: Sequence[str] = (),
             mappings: Mapping[str, str] | None = None) -> Tools:
        hearing, matches, brainz, discogs = identify.live(config)
        return cls(hearing=hearing, matches=matches, brainz=brainz, discogs=discogs,
                   vocabulary=list(vocabulary), mappings=mappings or {})

    @classmethod
    def for_collection(cls, config: Config, genres: Sequence[str], *, warn=None) -> Tools:
        """Build the stage tools from the collection vocabulary and the taxonomy."""
        families, mappings = genre.taxonomy(config.taxonomy)
        if not families:
            message = (f"no genre taxonomy at {config.taxonomy or '(unset)'} — no genres will be assigned; "
                       "point [genres] taxonomy in config.toml at music-tagger's taxonomy.json")
            if warn is None:
                print(message, file=sys.stderr)
            else:
                warn(message)
        return cls.live(config, vocabulary=genre.vocabulary(genres, families), mappings=mappings)


@dataclass
class Summary:
    """What a pass came to, by track."""

    placed: list[int] = field(default_factory=list)
    normalized: list[int] = field(default_factory=list)
    tagged: list[int] = field(default_factory=list)
    ungenred: list[int] = field(default_factory=list)
    already: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)

    def report(self) -> str:
        parts = [f"{len(self.placed)} placed", f"{len(self.tagged)} tagged"]
        if self.ungenred:
            parts.append(f"{len(self.ungenred)} without a genre")
        if self.already:
            parts.append(f"{len(self.already)} the collection already had")
        if self.failed:
            parts.append(f"{len(self.failed)} failed")
        return " · ".join(parts)


def tags_for(found: identify.Identified, *, genre_name: str = "") -> tag.Tags:
    """The fields a tag carries, and only those: never BPM or key."""
    return tag.Tags(
        title=found.title, artist=found.artist, album=found.album,
        album_artist=found.album_artist, year=found.year, label=found.label,
        catalog_number=found.catalog_number, genre=genre_name,
        recording_id=found.recording_id, release_id=found.release_id,
        release_group_id=found.release_group_id,
    )


def identify_one(record: state.Record, tools: Tools, log) -> identify.Identified:
    """What the file is, or what its name says it is when nothing can be asked."""
    if not tools.identifies:
        return replace(identify.from_filename(record.request), asked=False)
    try:
        return identify.identify(Path(record.local_path), record.request,
                                 hearing=tools.hearing, matches=tools.matches, brainz=tools.brainz,
                                 discogs=tools.discogs, log=log)
    except Exception as error:          # a network or a service is not a reason to lose the track
        log(f"      could not identify it ({type(error).__name__}) — the name will have to do")
        # `asked=False`: nothing was consulted, so nothing was answered — which a caller that writes a genre
        # has to tell apart from a service that answered with nothing.
        return replace(identify.from_filename(record.request), asked=False)


def apply_genre(record: state.Record, found: identify.Identified, tools: Tools, log, *,
                existing: Sequence[str] = ()) -> genre.Choice:
    """Keep a canonical family, otherwise resolve service and file genres through the taxonomy."""
    offered = list(found.styles) + list(found.genres) + [name for name in existing if name]
    families = {fold(name): name for name in tools.mappings.values() if name in tools.vocabulary}
    kept = next((families[fold(name)] for name in existing if fold(name) in families), "")
    if not tools.vocabulary or not tools.mappings:
        choice = genre.Choice(considered=tuple(offered), asked=False)
    elif kept:
        choice = genre.Choice(genre=kept, source=kept, considered=tuple(offered))
    else:
        choice = genre.resolve(offered, vocabulary=tools.vocabulary, mappings=tools.mappings)

    record.genre = choice.genre
    if choice.genre:
        # 2026-10-15: the winner alone hid what else the services offered, and a rule that reads a track's
        # source genres off the run — the retag pass is the only place they are ever named — cannot match a
        # name that lost to a more specific one.
        log(f"      genre {choice.genre!r}, from {choice.source!r} (offered {offered})")
    elif offered:
        log(f"      nothing in the table for {offered} — the caller decides this one")
    else:
        # 2026-10-13: silence here read as a missing answer. The run's log is the only record of what a
        # track's source genres were — the written tag keeps the family and nothing else — so every track
        # needs a line, including the ones the services had nothing to say about.
        log("      no genre offered — MusicBrainz and Discogs had nothing for it")
    return choice


def convert(config: Config, source: Path, *, run: Runner, log) -> Path:
    """Convert one lossless source without exposing partial output or losing the download."""
    produced = source if source.suffix.lower() == ".aiff" else source.with_suffix(".aiff")
    in_place = produced == source
    if not in_place and produced.exists():
        raise ProcessError(f"conversion output already exists: {produced}")

    with tempfile.TemporaryDirectory(prefix="music-agent-convert-", dir=source.parent) as folder:
        temporary = Path(folder) / "converted.aiff"
        result = run(_ffmpeg_command(config.ffmpeg, source, temporary, video_codec="copy"))
        if result.returncode != 0:
            temporary.unlink(missing_ok=True)
            result = run(_ffmpeg_command(config.ffmpeg, source, temporary, video_codec="png"))
        if result.returncode != 0 and "Invalid UTF8" in (result.stderr or ""):
            temporary.unlink(missing_ok=True)
            result = run(_ffmpeg_command(
                config.ffmpeg, source, temporary, video_codec="png", preserve_metadata=False,
            ))
        if result.returncode != 0 or not temporary.is_file():
            raise ProcessError(f"conversion failed: {_failure_detail(result)}")
        try:
            if in_place:
                temporary.replace(produced)
            else:
                _promote_conversion(temporary, produced)
        except FileExistsError as error:
            raise ProcessError(f"conversion output already exists: {produced}") from error
        except OSError as error:
            raise ProcessError(f"cannot promote converted file: {error}") from error
        if not in_place:
            _remove_converted_source(source, produced)
    log(f"      converted to {produced.name}")
    return produced


def _remove_converted_source(source: Path, produced: Path) -> None:
    try:
        source.unlink()
    except OSError as error:
        try:
            produced.unlink(missing_ok=True)
        except OSError as cleanup_error:
            raise ProcessError(
                f"cannot remove converted source: {source}; cannot clean {produced}: {cleanup_error}"
            ) from error
        raise ProcessError(f"cannot remove converted source: {source}") from error


def _ffmpeg_command(
    ffmpeg: str,
    source: Path,
    output: Path,
    *,
    video_codec: str,
    preserve_metadata: bool = True,
) -> list[str]:
    command = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
        "-map", "0", "-c:a", "pcm_s16be", "-ar", "44100", "-c:v", video_codec,
    ]
    if preserve_metadata:
        command.extend(["-map_metadata", "0"])
    else:
        stem = source.stem
        artist, separator, title = stem.partition(" - ")
        if not separator:
            artist, title = "Unknown Artist", stem
        command.extend([
            "-map_metadata", "-1", "-metadata", f"artist={artist}", "-metadata", f"title={title}",
        ])
    command.extend(["-write_id3v2", "1", "-id3v2_version", "3", str(output)])
    return command


def _promote_conversion(temporary: Path, produced: Path) -> None:
    if os.name == "nt":
        os.rename(temporary, produced)
    else:
        # POSIX rename replaces an existing file; os.link refuses it atomically.
        os.link(temporary, produced)


def decodable(config: Config, source: Path, *, run: Runner) -> bool:
    """Whether ffprobe sees an audio stream."""
    return _audio_stream(config, source, run=run) is not None


def _audio_stream(config: Config, source: Path, *, run: Runner) -> dict | None:
    result = run([str(config.ffprobe), "-v", "error", "-select_streams", "a:0",
                  "-show_entries", "stream=codec_name,sample_rate", "-of", "json", str(source)])
    if result.returncode != 0:
        return None
    try:
        streams = json.loads(result.stdout or "{}").get("streams", [])
    except json.JSONDecodeError:
        return None
    return streams[0] if streams else None


def place(config: Config, record: state.Record, *, run: Runner, log) -> Path:
    """Get one file into the lane it belongs in, under the name the collection uses."""
    target, needs_conversion = _placement(config, record, run=run)
    return _place(record, target, needs_conversion, config, run=run, log=log)


def _placement(config: Config, record: state.Record, *, run: Runner) -> tuple[Path, bool]:
    source = Path(record.local_path)
    if not source.is_file():
        raise ProcessError(f"the staged file is gone: {source}")
    suffix = source.suffix.lower()
    lossless = suffix.lstrip(".") in LOSSLESS_EXTENSIONS
    folder = config.lossless if lossless else config.lossy
    named = filename_for(record, ".aiff" if lossless else suffix)
    own = folder / own_script_name(record, ".aiff" if lossless else suffix)
    if own.exists():
        raise NameTaken(own)
    # Two names in other scripts can share a Latin one: the second keeps its own script rather than being
    # taken for the first and deleted.
    target = own if (folder / named).exists() else folder / named
    stream = _audio_stream(config, source, run=run)
    if stream is None:
        raise Unreadable(f"the file is not audio ffmpeg can read: {source.name}")
    canonical_aiff = (suffix in {".aiff", ".aif"} and stream.get("codec_name") == "pcm_s16be"
                      and stream.get("sample_rate") == "44100")
    return target, lossless and not canonical_aiff


def _place(record: state.Record, target: Path, needs_conversion: bool,
           config: Config, *, run: Runner, log) -> Path:
    # An earlier download from the same batch may have filled this name since preflight.
    if target.exists():
        raise NameTaken(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    source = Path(record.local_path)
    if needs_conversion:
        source = convert(config, source, run=run, log=log)
        record.local_path = str(source)
        if target.exists():
            raise NameTaken(target)
    shutil.move(str(source), target)
    log(f"[{record.idx}] {record.label}: → {target}")
    return target


def normalizer_command(config: Config, folder: Path, report: Path) -> list[str]:
    """The normalizer under a Python that can import it, or under this executable when frozen.

    A frozen build is a windowed binary with no standard output at all, so it is told where to write the
    lines that say which files it failed. A real interpreter keeps writing them to its own stdout.
    """
    script = str(config.normalize_tool)
    interpreter = [sys.executable]
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        interpreter = [sys.executable, "--normalize", str(report)]
    return [
        *interpreter, script, str(folder),
        "--target-lufs", str(config.target_lufs),
        "--true-peak", str(config.true_peak_db),
        "--tolerance", str(config.tolerance_lu),
    ]


def normalize(config: Config, folder: Path, *, files: set[Path], run: Runner, log) -> dict[Path, str]:
    """Normalize `files`, all in `folder`, and say which of them the normalizer failed and why.

    The normalizer only takes a directory and re-measures every file there whose mtime moved — which every
    tag write does — so it is given a scratch directory in the lane holding copies of `files` alone, and each
    result replaces its original in one rename. A file it could not normalise is that record's failure and
    not the batch's — and it exits 0 either way, so only the tool's own lines say which files reached target.
    """
    with tempfile.TemporaryDirectory(prefix="music-agent-normalize-", dir=folder) as scratch:
        batch = Path(scratch) / "batch"
        report = Path(scratch) / "normalizer.txt"
        try:
            batch.mkdir()
            for path in files:
                shutil.copy2(path, batch / path.name)
        except OSError as error:
            raise ProcessError(f"cannot stage files for the normalizer in {folder}: {error}") from error
        result = run(normalizer_command(config, batch, report))
        said = report.read_text(encoding="utf-8", errors="replace") if report.is_file() else result.stdout
        if result.returncode != 0:
            raise ProcessError(f"normalizing {folder} failed: {_failure_detail(result, said)}")
        failed, reported, complaint = _normalizer_failures(said, batch)
        mine = {path: failed[(batch / path.name).resolve()] for path in files
                if (batch / path.name).resolve() in failed}
        if reported > len(mine):
            # It counted failures it never pinned on a file this pass placed, so no track here can claim a pass.
            raise ProcessError(f"normalizing {folder} failed {reported} file(s): {complaint}")
        try:
            for path in files - mine.keys():
                os.replace(batch / path.name, path)
        except OSError as error:
            raise ProcessError(f"cannot put normalized files back in {folder}: {error}") from error
        produced = _read_normalizer_state(batch / NORMALIZER_STATE) or {}
        _merge_normalizer_state(folder, {path.name: produced[path.name] for path in files - mine.keys()
                                         if path.name in produced}, log=log, fresh=True)
    log(f"      normalized {len(files)} file(s) in {folder}")
    return mine


@dataclass
class Retagged:
    """What a re-tag pass came to, by track."""

    retagged: list[int] = field(default_factory=list)   # a genre was resolved and written
    cleared: list[int] = field(default_factory=list)    # the old name came off and nothing replaced it
    unasked: list[int] = field(default_factory=list)    # nothing was consulted, so nothing was written
    failed: list[int] = field(default_factory=list)

    def report(self) -> str:
        parts = [f"{len(self.retagged)} re-tagged"]
        if self.cleared:
            parts.append(f"{len(self.cleared)} cleared")
        if self.unasked:
            parts.append(f"{len(self.unasked)} left alone, nothing asked")
        if self.failed:
            parts.append(f"{len(self.failed)} failed")
        return " · ".join(parts)


def retag(config: Config, job: state.Job, *, tools: Tools | None = None, log=print) -> Retagged:
    """Re-derive the genre on tracks already placed, and write it even though one is there.

    Processing preserves canonical families; retag deliberately resolves them again. When nothing
    resolves, the old name comes off. When the services or taxonomy cannot be consulted, nothing changes.
    """
    tools = tools or Tools()
    summary = Retagged()
    records = job.records()
    written: list[Path] = []
    for record in records:
        if record.status not in {state.NORMALIZED, state.TAGGED, state.IMPORTED}:
            continue
        path = Path(record.local_path)
        if not path.is_file():
            record.notes = f"the file is gone: {path}"
            summary.failed.append(record.idx)
            log(f"[{record.idx}] {record.label}: {record.notes}")
            job.write_records(records)
            continue

        found = identify_one(record, tools, log)
        # No ungenred event here: those names were counted when the run first genred these tracks, and
        # counting them again would inflate a genre proposal rather than inform one.
        choice = apply_genre(record, found, tools, log) if found.asked else None
        if choice is None or not choice.asked:
            # 2026-10-15: a service that could not be reached is not an answer, and the blank it leaves is not
            # the taxonomy's verdict. Two passes over the same 287 records disagreed on 23 of them, every one a
            # lookup that failed; the second pass took off names the first had read off the same services. So
            # nothing is written here, and the record keeps what its file says. A missing taxonomy is the same
            # blank one layer down: an empty vocabulary resolves every track to nothing, and writing that
            # would take the genre off the whole collection.
            record.genre = tag.read(path).genre
            record.notes = ("the services could not be asked — its genre stands" if choice is None
                            else "no genre taxonomy is set — its genre stands")
            summary.unasked.append(record.idx)
            log(f"[{record.idx}] {record.label}: {record.notes} ({(record.genre or 'no genre')!r})")
            job.write_records(records)
            continue
        try:
            tag.write(path, tags_for(found, genre_name=record.genre), replace_genre=True, log=log)
        except tag.TagError as error:
            record.notes = str(error)
            summary.failed.append(record.idx)
            job.append_event("retag_failed", idx=record.idx, error=str(error))
            log(f"[{record.idx}] {record.label}: {error}")
            job.write_records(records)
            continue

        written.append(path)
        record.genre = tag.read(path).genre    # the record follows the file, as it does in a run
        record.notes = ""
        (summary.retagged if record.genre else summary.cleared).append(record.idx)
        job.append_event("retagged", idx=record.idx, path=str(path), genre=record.genre)
        job.write_records(records)             # a crash costs the current track and nothing else
    remember_normalized(config, written, log=log)
    return summary


@dataclass
class Reconciled:
    """What a reconcile pass came to, by track."""

    reconciled: list[int] = field(default_factory=list)   # the record was set from its file
    already: list[int] = field(default_factory=list)      # already agreed with its file
    missing: list[int] = field(default_factory=list)      # downloaded, but no file of that name to find

    def report(self) -> str:
        parts = [f"{len(self.reconciled)} rebuilt from their files"]
        if self.already:
            parts.append(f"{len(self.already)} already agreed")
        if self.missing:
            parts.append(f"{len(self.missing)} downloaded but not found in a lane")
        return " · ".join(parts)


def _downloaded(job: state.Job) -> set[int]:
    """The indices this run fetched, read from its own events."""
    return {event["idx"] for event in job.events()
            if event.get("event") == "downloaded" and event.get("idx") is not None}


def reconcile(config: Config, job: state.Job, *, log=print) -> Reconciled:
    """Rebuild the records from the files this run downloaded.

    Only a record whose `downloaded` event is in the run's own events can have left a file in a lane, so
    matching by name across the whole library instead is what once pulled already-held tracks into a run's
    records. A record whose file is not on disk is reported, never guessed at.
    """
    summary = Reconciled()
    fetched = _downloaded(job)
    on_disk = Lanes.scan(config)

    records = job.records()
    doomed: list[int] = []
    for record in records:
        if record.idx not in fetched:
            continue
        path = on_disk.file_for(record)
        if path is None:
            summary.missing.append(record.idx)
            log(f"[{record.idx}] {record.label}: downloaded, but no file of that name in a lane")
            continue
        written = tag.read(path)
        if record.status == state.IMPORTED:
            # The file in the lane is not the whole truth about a track the import has finished — the
            # collection's row is. Rebuilt from the file alone, every imported track came back as merely
            # tagged, and the next import then had to find all of them again.
            status = state.IMPORTED
        else:
            status = state.TAGGED if written.title else state.NORMALIZED
        if record.local_path == str(path) and record.status == status and record.genre == written.genre:
            summary.already.append(record.idx)
            continue
        summary.reconciled.append(record.idx)
        log(f"[{record.idx}] {record.label}: {status} · {path.parent.name}/{path.name} · "
            f"{written.genre or '(no genre)'}")
        record.local_path = str(path)
        record.status = status
        record.genre = written.genre
        record.notes = ""
        if record.replaces and Path(record.replaces) == path:
            doomed.append(record.idx)

    if doomed:
        # Refused rather than written: the pair means the import would delete the file it just made a row
        # point at, and a live music file is not worth the risk of trusting the caller got this right.
        raise ProcessError(
            f"refusing to write: {len(doomed)} records would point their row at the file this run made, "
            f"which is the pair the import deletes afterwards: {doomed[:5]}")

    job.write_records(records)
    job.append_event("reconciled", records=summary.reconciled, missing=summary.missing)
    return summary


def run(config: Config, job: state.Job, *, tools: Tools | None = None, log=print,
        stop_event=None) -> Summary:
    """Everything staging holds: identified, genred, converted, placed, normalized, tagged."""
    tools = tools or Tools()
    records = job.records()
    summary = Summary()
    _resume_records(config, records)
    placed = [record for record in records if record.status in {state.CONVERTED, state.NORMALIZED}]

    def stopped() -> bool:
        return stop_event is not None and stop_event.is_set()

    ready = _check_downloads(config, job, records, summary, tools, stopped, log)
    identifying = [record for record in records if record.idx in ready] + placed
    found = _identify_tracks(identifying, tools, stopped, log)
    for record in records:
        if stopped():
            break
        if record.idx not in ready:
            continue
        target, needs_conversion = ready[record.idx]
        try:
            verify(record, found.get(record.idx))
            landed = _place(record, target, needs_conversion, config, run=tools.runner, log=log)
        except ProcessError as error:
            _placement_failed(job, records, record, error, summary, log)
        else:
            record.local_path = str(landed)
            record.status = state.CONVERTED
            placed.append(record)
            summary.placed.append(record.idx)
            job.write_records(records)

    _normalize_tracks(config, job, placed, summary, tools, stopped, log)
    job.write_records(records)
    _tag_tracks(job, placed, found, summary, tools, stopped, log)
    job.write_records(records)
    remember_normalized(config, [Path(record.local_path) for record in placed if record.status == state.TAGGED],
                        log=log)
    job.write_status(config)
    return summary


def _check_downloads(config, job, records, summary, tools, stopped, log) -> dict[int, tuple[Path, bool]]:
    ready = {}
    for record in records:
        if stopped():
            break
        if record.status != state.DOWNLOADED:
            continue
        try:
            ready[record.idx] = _placement(config, record, run=tools.runner)
        except ProcessError as error:
            _placement_failed(job, records, record, error, summary, log)
    return ready


def _placement_failed(job, records, record, error: ProcessError, summary, log) -> None:
    if isinstance(error, NameTaken):
        source = Path(record.local_path)
        same_path = source.resolve() == error.target.resolve()
        record.local_path = str(error.target)
        record.status = state.FOUND_IN_LIBRARY
        record.notes = str(error) if same_path else f"{error} — this copy was removed"
        job.write_records(records)
        if not same_path:
            source.unlink(missing_ok=True)
        summary.already.append(record.idx)
        job.append_event("already_held", idx=record.idx, held=str(error.target),
                         removed="" if same_path else str(source))
        log(f"[{record.idx}] {record.label}: {record.notes}")
        return
    removed = record.local_path if isinstance(error, Unreadable | WrongTrack) else ""
    if removed:
        record.local_path = ""
    record.status = state.RETRY_LATER
    record.notes = str(error)
    job.write_records(records)
    if removed:
        Path(removed).unlink(missing_ok=True)
    summary.failed.append(record.idx)
    details = {"removed": removed} if removed else {}
    job.append_event("placement_failed", idx=record.idx, error=str(error), **details)
    log(f"[{record.idx}] {record.label}: {error}")


def verify(record: state.Record, found: identify.Identified | tag.Tags | None) -> None:
    """Refuse a download that is audibly another track, before it is renamed after the request. A file a
    person accepted in review was heard as theirs to choose, so it is not second-guessed."""
    if record.decision == state.ACCEPTED or not isinstance(found, identify.Identified):
        return
    if found.source == "fingerprint" and artists_conflict(record.artist, found.artist):
        raise WrongTrack(f"the fingerprint says {found.artist} - {found.title}, not {record.label}")
    wanted = record.duration_s
    if found.seconds is not None and wanted is not None and abs(found.seconds - wanted) > MEASURED_WINDOW:
        raise WrongTrack(f"it runs {found.seconds - wanted:+d} s against the requested {wanted} s")


def _identify_tracks(records, tools, stopped, log) -> dict[int, identify.Identified | tag.Tags]:
    if not records or stopped():
        return {}

    def identified(record: state.Record) -> identify.Identified | tag.Tags:
        try:
            written = tag.read(Path(record.local_path))
        except (MutagenError, OSError):
            written = tag.Tags()
        if written.release_id:
            return written
        log(f"[{record.idx}] {record.label}: identifying")
        return identify_one(record, tools, log)

    # The socket timeout is process-global and must remain set until the last worker exits.
    with identify.bounded(), ThreadPoolExecutor(max_workers=min(IDENTIFIERS, len(records))) as pool:
        answers = pool.map(identified, records)
        return {record.idx: answer for record, answer in zip(records, answers)}


def _normalize_tracks(config, job, placed, summary, tools, stopped, log) -> None:
    normalizing = [record for record in placed if record.status == state.CONVERTED]
    for folder in sorted({Path(record.local_path).parent for record in normalizing}):
        if stopped():
            break
        in_lane = [record for record in normalizing if Path(record.local_path).parent == folder]
        try:
            files = {Path(record.local_path).resolve() for record in in_lane}
            failed = normalize(config, folder, files=files, run=tools.runner, log=log)
        except ProcessError as error:
            for record in in_lane:
                record.status = state.RETRY_LATER
                record.notes = str(error)
            job.append_event("normalize_failed", folder=str(folder), error=str(error))
            log(f"{folder}: {error}")
            summary.failed.extend(record.idx for record in in_lane)
            continue
        for record in in_lane:
            complaint = failed.get(Path(record.local_path).resolve())
            if complaint is not None:
                record.status = state.RETRY_LATER
                record.notes = f"the normalizer failed it: {complaint}"
                summary.failed.append(record.idx)
                job.append_event("normalize_failed", idx=record.idx, path=record.local_path,
                                 error=complaint)
                log(f"[{record.idx}] {record.label}: the normalizer failed it — {complaint}")
                continue
            record.status = state.NORMALIZED
            summary.normalized.append(record.idx)


def _tag_tracks(job, placed, found, summary, tools, stopped, log) -> None:
    for record in placed:
        if stopped():
            break
        if record.status != state.NORMALIZED:
            continue
        try:
            _tag_one(job, record, found[record.idx], tools, log)
        except tag.TagError as error:
            record.status = state.RETRY_LATER
            record.notes = str(error)
            summary.failed.append(record.idx)
            job.append_event("tagging_failed", idx=record.idx, error=str(error))
            log(f"[{record.idx}] {record.label}: {error}")
            continue
        record.status = state.TAGGED
        summary.tagged.append(record.idx)
        if not record.genre:
            summary.ungenred.append(record.idx)


def _tag_one(job: state.Job, record: state.Record, found: identify.Identified | tag.Tags,
             tools: Tools, log) -> None:
    path = Path(record.local_path)
    if isinstance(found, tag.Tags):
        tag.write(path, found, log=log)
        record.genre = tag.read(path).genre
        return
    existing = tag.read(path).genre
    if not found.asked:
        tag.write(path, tags_for(found), log=log)
        record.genre = existing
        return
    choice = apply_genre(record, found, tools, log, existing=(record.genre, existing))
    if not choice.found and choice.considered:
        job.append_event(state.UNGENERED_EVENT, idx=record.idx, names=list(choice.considered))
    tag.write(path, tags_for(found, genre_name=choice.genre), replace_genre=choice.asked, log=log)
    if not choice.asked:
        record.genre = existing


# The normalizer's own cache, one per directory it is run over. Its fingerprint is mtime, size and the three
# settings under these names; a key that differs from `loudness_normalizer.needs_processing` re-measures.
NORMALIZER_STATE = ".normalized_state.json"


def remember_normalized(config: Config, paths: Sequence[Path], *, log) -> None:
    """Refresh each file's fingerprint in its lane's normalizer state after the pass's last write to it.

    `normalize` carries over what the normalizer recorded, an off-target note included, but the tags
    written afterwards move every mtime; without this a manual run over a lane re-measures every file.
    """
    settings = {"target_lufs": config.target_lufs, "true_peak": config.true_peak_db,
                "tolerance": config.tolerance_lu}
    for lane in (config.lossless.resolve(), config.lossy.resolve()):
        in_lane = [path.resolve() for path in paths if path.resolve().is_relative_to(lane)]
        if not in_lane:
            continue
        try:
            stats = {path.relative_to(lane).as_posix(): path.stat() for path in in_lane}
        except OSError as error:
            log(f"cannot update the normalizer state in {lane}: {error}")
            continue
        _merge_normalizer_state(lane, {key: {"mtime": stat.st_mtime_ns, "size": stat.st_size, **settings}
                                       for key, stat in stats.items()}, log=log)


def _read_normalizer_state(path: Path) -> dict | None:
    """The state the normalizer keeps, empty when there is none, None when it cannot be read as one."""
    if not path.is_file():
        return {}
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return recorded if isinstance(recorded, dict) else None


def _merge_normalizer_state(folder: Path, entries: Mapping[str, Mapping], *, log, fresh: bool = False) -> None:
    """Update `entries` in `folder`'s normalizer state; `fresh` replaces each entry whole, which drops a note
    an earlier file of that name left, and otherwise every field not in `entries` is kept."""
    if not entries:
        return
    state_path = folder / NORMALIZER_STATE
    recorded = _read_normalizer_state(state_path)
    if recorded is None:
        # Writing only this pass's files would evict every other track; the normalizer's own run rebuilds it.
        log(f"the normalizer state in {folder} cannot be read; left for the normalizer to rebuild")
        return
    for key, entry in entries.items():
        recorded[key] = dict(entry) if fresh else {**recorded.get(key, {}), **entry}
    partial = state_path.with_suffix(".tmp")
    try:
        partial.write_text(json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        partial.replace(state_path)
    except OSError as error:
        log(f"cannot update the normalizer state in {folder}: {error}")


def _resume_records(config: Config, records: list[state.Record]) -> None:
    lanes = (config.lossless.resolve(), config.lossy.resolve())
    staging = config.staging.resolve()
    for record in records:
        if record.status != state.RETRY_LATER or not record.local_path:
            continue
        path = Path(record.local_path).resolve()
        if not path.is_file():
            continue
        if any(path.is_relative_to(lane) for lane in lanes):
            record.status = state.CONVERTED
        elif path.is_relative_to(staging):
            record.status = state.DOWNLOADED

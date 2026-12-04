"""The processing stage: the two lanes, house naming, and persistence around tool failures.

The injected runner stands in for external tools. Real FFmpeg fixtures cover media conversion and metadata.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from audio_files import aiff, mp4

from music_agent import config as config_module
from music_agent import identify, lanes, process, state, tag
from music_agent.parsing import fold


def media_binaries() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and ffprobe are required for media conversion fixtures")
    return ffmpeg, ffprobe


def lossless_with_artwork(path: Path, ffmpeg: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.25",
            "-f", "lavfi", "-i", "color=c=red:s=16x16:d=0.25",
            "-map", "0:a:0", "-map", "1:v:0",
            "-c:a", "flac", "-sample_fmt", "s32", "-c:v", "png",
            "-disposition:v:0", "attached_pic",
            "-metadata", "title=Embedded Title",
            "-metadata", "artist=Embedded Artist",
            "-metadata", "album=Embedded Album",
            str(path),
        ],
        capture_output=True,
        check=True,
    )
    return path


def probe_media(path: Path, ffprobe: str) -> dict:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True,
        check=True,
        text=True,
    )
    return json.loads(result.stdout)


def make_config(tmp_path: Path) -> config_module.Config:
    path = tmp_path / "config.toml"
    path.write_text(
        f"""[paths]
staging = "{tmp_path}/staging"
lossless = "{tmp_path}/Loseless Tracks"
lossy = "{tmp_path}/Losy Tracks"
state = "state"

[loudness]
target_lufs = -14.0
true_peak_db = -1.0
tolerance_lu = 0.5

[tools]
ffmpeg = "ffmpeg"
ffprobe = "ffprobe"
normalize = "{tmp_path}/fake-normalize.py"
""",
        encoding="utf-8",
    )
    (tmp_path / "staging").mkdir()
    return config_module.load(path)


class FakeRunner:
    """Supplies tool outcomes without making command-line details part of the contract."""

    def __init__(self, *, fails_conversion: bool = False, fails_normalize: bool = False,
                 unreadable: bool = False, normalizer_errors: int = 0,
                 normalizer_failed: tuple[str, ...] = (), rewrites: bool = False, note: str = "") -> None:
        self.commands: list[list[str]] = []
        self.fails_conversion = fails_conversion
        self.fails_normalize = fails_normalize
        self.unreadable = unreadable
        self.normalizer_errors = normalizer_errors
        self.normalizer_failed = normalizer_failed
        self.rewrites = rewrites
        self.note = note
        self.normalized_names: list[list[str]] = []
        self.conversion_count = 0

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.commands.append(argv)
        if Path(argv[0]).stem == "ffprobe":
            if self.unreadable:
                return subprocess.CompletedProcess(argv, 1, "", "Invalid data found")
            streams = {"streams": [{"codec_name": "pcm_s16be", "sample_rate": "44100"}]}
            return subprocess.CompletedProcess(argv, 0, json.dumps(streams), "")
        if any("fake-normalize" in part for part in argv):
            folder = Path(argv[2])
            tracks = sorted(path for path in folder.rglob("*") if path.is_file())
            self.normalized_names.append([path.name for path in tracks])
            if self.fails_normalize:
                return subprocess.CompletedProcess(argv, 1, "", "ffmpeg not found")
            if self.rewrites:
                for track in tracks:
                    track.write_bytes(track.read_bytes() + b"normalized")
            if self.note:
                recorded = {track.name: {"mtime": track.stat().st_mtime_ns, "size": track.stat().st_size,
                                         "note": self.note} for track in tracks}
                (folder / process.NORMALIZER_STATE).write_text(json.dumps(recorded), encoding="utf-8")
            errors = max(self.normalizer_errors, len(self.normalizer_failed))
            said = f"Finished. 1 normalized, 0 already at target (skipped), 1 left untouched (see warnings), " \
                   f"{errors} error(s)."
            named = self.normalizer_failed or (("Blurred.aiff",) if self.normalizer_errors else ())
            for name in named:
                said = f"\nERROR: {name}\nEncoding failed:\nffmpeg exited 1\n{said}"
            return subprocess.CompletedProcess(argv, 0, said, "")
        if Path(argv[0]).stem == "ffmpeg":
            self.conversion_count += 1
            if self.fails_conversion:
                return subprocess.CompletedProcess(argv, 1, "", "ffmpeg: no such codec")
            aiff(Path(argv[-1]))
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected command: {argv}")

    def normalizations(self) -> list[list[str]]:
        return [argv for argv in self.commands if any("fake-normalize" in part for part in argv)]


def job_with(config: config_module.Config, records: list[state.Record]) -> state.Job:
    job = state.create(config, "test")
    job.write_records(records)
    return job


def staged(tmp_path: Path, name: str, content: bytes = b"audio") -> str:
    path = tmp_path / "staging" / name
    path.write_bytes(content)
    return str(path)


# ── the name the collection uses ─────────────────────────────────────────────


def test_the_name_follows_the_house_convention():
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred")
    assert lanes.filename_for(record, ".aiff") == "Kiasmos - Blurred.aiff"


def test_the_mix_goes_in_parentheses():
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", mix="Extended Mix")
    assert lanes.filename_for(record, ".flac") == "Kiasmos - Blurred (Extended Mix).flac"


def test_a_whitelabel_is_named_by_its_title_alone():
    record = state.Record(idx=1, artist="", title="Untitled Dubplate")
    assert lanes.filename_for(record, ".wav") == "Untitled Dubplate.wav"


def test_characters_a_filesystem_will_not_take_are_replaced():
    """Replaced rather than dropped, so two differently punctuated titles cannot collapse onto one name."""
    record = state.Record(idx=1, artist="AC/DC", title="Who Made Who: Live")
    assert lanes.filename_for(record, ".aiff") == "AC-DC - Who Made Who- Live.aiff"


def test_a_name_with_nothing_in_it_still_has_one():
    assert lanes.filename_for(state.Record(idx=1, artist="", title="   "), ".aiff") == "untitled.aiff"


def test_a_name_in_another_script_is_named_in_latin_letters():
    record = state.Record(idx=1, artist="Ros Serey Sothea", title="រំពឹង! រំពឹង!")
    named = lanes.filename_for(record, ".mp3")
    assert named.isascii() and named.startswith("Ros Serey Sothea - ") and "!" in named


def test_a_file_placed_under_its_own_script_is_still_found(tmp_path):
    record = state.Record(idx=1, artist="Шортпарис", title="Страшно")
    placed = tmp_path / "Шортпарис - Страшно.aiff"
    assert lanes.Lanes({placed.stem: placed}).file_for(record) == placed


def test_a_file_under_its_own_script_wins_over_another_track_with_the_same_latin_name(tmp_path):
    record = state.Record(idx=1, artist="Шортпарис", title="Страшно")
    own = tmp_path / "Шортпарис - Страшно.aiff"
    other = tmp_path / "Shortparis - Strashno.aiff"
    assert lanes.Lanes({other.stem: other, own.stem: own}).file_for(record) == own


# ── the lanes ────────────────────────────────────────────────────────────────


def test_a_lossy_file_goes_to_the_lossy_lane_untouched(tmp_path):
    _, ffprobe = media_binaries()
    config = make_config(tmp_path)
    source = mp4(tmp_path / "staging" / "08 - Blurred.m4a")
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(source), status=state.DOWNLOADED, format="m4a")
    job = job_with(config, [record])
    runner = FakeRunner()

    process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert runner.conversion_count == 0, "lossy is never converted"
    landed = config.lossy / "Kiasmos - Blurred.m4a"
    assert landed.is_file()
    audio = next(
        stream for stream in probe_media(landed, ffprobe)["streams"]
        if stream["codec_type"] == "audio"
    )
    assert audio["codec_name"] == "aac"
    assert not (config.lossless / "Kiasmos - Blurred.aiff").exists()


def test_a_lossless_file_is_converted_into_the_lossless_lane(tmp_path):
    config = make_config(tmp_path)
    runner = FakeRunner()
    source = staged(tmp_path, "08-ufo95-solution_(original_mix).flac")
    record = state.Record(idx=1, artist="UFO95", title="Solution", mix="Original Mix",
                          local_path=source, status=state.DOWNLOADED, format="flac")
    job = job_with(config, [record])

    process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    landed = config.lossless / "UFO95 - Solution (Original Mix).aiff"
    assert landed.is_file()
    assert not Path(source).exists(), "the source is removed after successful conversion"
    assert job.records()[0].local_path == str(landed), "the record follows the file"
    assert runner.conversion_count == 1


def test_a_track_whose_latin_name_another_track_holds_keeps_its_own_script(tmp_path):
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True)
    other = config.lossless / "Shortparis - Strashno.aiff"
    other.write_bytes(b"a different track")
    source = staged(tmp_path, "strashno.flac")
    record = state.Record(idx=1, artist="Шортпарис", title="Страшно", local_path=source,
                          status=state.DOWNLOADED, format="flac")
    job = job_with(config, [record])

    summary = process.run(config, job, tools=process.Tools(runner=FakeRunner()), log=lambda *_: None)

    assert summary.already == []
    assert other.read_bytes() == b"a different track"
    assert (config.lossless / "Шортпарис - Страшно.aiff").is_file(), "the second track is kept, not deleted"


def test_a_file_already_in_aiff_is_not_converted_again(tmp_path):
    config = make_config(tmp_path)
    runner = FakeRunner()
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])

    process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert runner.conversion_count == 0
    assert (config.lossless / "Kiasmos - Blurred.aiff").is_file()


def test_a_file_named_aif_is_placed_as_aiff(tmp_path):
    """One extension for one format, because pyrekordbox cannot add a `.aif` suffix."""
    config = make_config(tmp_path)
    runner = FakeRunner()
    record = state.Record(idx=1, artist="Maryam Saleh", title="El Fetra",
                          local_path=str(aiff(tmp_path / "staging" / "Maryam Saleh - El Fetra.aif")),
                          status=state.DOWNLOADED, format="aif")
    job = job_with(config, [record])

    process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert runner.conversion_count == 0
    assert (config.lossless / "Maryam Saleh - El Fetra.aiff").is_file()
    assert not (config.lossless / "Maryam Saleh - El Fetra.aif").exists()
    assert job.records()[0].local_path == str(config.lossless / "Maryam Saleh - El Fetra.aiff")


def test_lossless_conversion_preserves_audio_properties_tags_and_artwork(tmp_path, monkeypatch):
    ffmpeg, ffprobe = media_binaries()
    config = replace(make_config(tmp_path), ffmpeg=ffmpeg, ffprobe=ffprobe)
    source = lossless_with_artwork(tmp_path / "staging" / "input.flac", ffmpeg)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(source),
                          status=state.DOWNLOADED, format="flac")
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    landed = process.place(config, record, run=process.execute, log=lambda *_: None)

    assert landed == config.lossless / "Kiasmos - Blurred.aiff"
    assert not source.exists()
    media = probe_media(landed, ffprobe)
    audio = next(stream for stream in media["streams"] if stream["codec_type"] == "audio")
    assert audio["codec_name"] == "pcm_s16be"
    assert audio["sample_rate"] == "44100"
    assert audio.get("bits_per_sample") in (16, "16") or \
        audio.get("bits_per_raw_sample") in (16, "16")
    tags = {name.casefold(): value for name, value in media["format"].get("tags", {}).items()}
    assert tags["title"] == "Embedded Title"
    assert tags["artist"] == "Embedded Artist"
    assert tags["album"] == "Embedded Album"
    assert any(stream.get("disposition", {}).get("attached_pic") == 1 for stream in media["streams"])
    subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(landed), "-vn", "-f", "null", "-"],
        capture_output=True,
        check=True,
    )


@pytest.mark.parametrize(("codec", "rate"), [("pcm_s24be", 44100), ("pcm_s16be", 96000)])
def test_noncanonical_aiff_is_converted(tmp_path, codec, rate):
    ffmpeg, ffprobe = media_binaries()
    config = replace(make_config(tmp_path), ffmpeg=ffmpeg, ffprobe=ffprobe)
    source = config.staging / "Blurred.aiff"
    source.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.1",
                    "-c:a", codec, "-ar", str(rate), str(source)], check=True)
    record = state.Record(1, "Kiasmos", "Blurred", local_path=str(source))

    landed = process.place(config, record, run=process.execute, log=lambda *_: None)

    audio = probe_media(landed, ffprobe)["streams"][0]
    assert (audio["codec_name"], audio["sample_rate"]) == ("pcm_s16be", "44100")
    assert not source.exists()


def test_conversion_refuses_to_replace_an_existing_aiff(tmp_path):
    ffmpeg, ffprobe = media_binaries()
    config = replace(make_config(tmp_path), ffmpeg=ffmpeg, ffprobe=ffprobe)
    source = lossless_with_artwork(tmp_path / "staging" / "input.flac", ffmpeg)
    original = source.read_bytes()
    unrelated = source.with_suffix(".aiff")
    unrelated.write_bytes(b"unrelated audio")

    with pytest.raises(process.ProcessError):
        process.convert(config, source, run=process.execute, log=lambda *_: None)

    assert source.read_bytes() == original
    assert unrelated.read_bytes() == b"unrelated audio"


def test_real_ffmpeg_failure_keeps_the_source_and_no_partial_output(tmp_path):
    ffmpeg, ffprobe = media_binaries()
    config = replace(make_config(tmp_path), ffmpeg=ffmpeg, ffprobe=ffprobe)
    source = tmp_path / "staging" / "broken.flac"
    source.write_bytes(b"not an audio stream")
    original = source.read_bytes()

    with pytest.raises(process.ProcessError, match="conversion failed"):
        process.convert(config, source, run=process.execute, log=lambda *_: None)

    assert source.read_bytes() == original
    assert not source.with_suffix(".aiff").exists()


@pytest.mark.parametrize("same_path", [False, True])
def test_a_name_the_lane_already_holds_is_not_overwritten(tmp_path, monkeypatch, same_path):
    """The dedupe should have caught it, and `held` will not skip a track whose length was never resolved, so
    a duplicate can arrive. The file already there is never overwritten, and the download is not left sitting
    in staging either: nothing keeps a second copy of anything."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True)
    existing = config.lossless / "Kiasmos - Blurred.aiff"
    existing.write_bytes(b"the one already there")
    source = existing if same_path else Path(staged(tmp_path, "Kiasmos - Blurred.aiff"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(source),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    monkeypatch.setattr(process, "identify_one", lambda *_: pytest.fail("a duplicate must not be identified"))

    summary = process.run(config, job, tools=process.Tools(runner=FakeRunner()), log=lambda *_: None)

    assert summary.already == [1]
    assert summary.failed == []
    assert existing.read_bytes() == b"the one already there", "nothing was overwritten"
    assert source.exists() == same_path, "only a distinct download may be deleted"
    assert job.records()[0].status == state.FOUND_IN_LIBRARY
    assert job.records()[0].local_path == str(existing), "delivery verifies the held file by its path"
    assert "already there" in job.records()[0].notes


def test_a_staged_file_that_is_gone_is_reported(tmp_path):
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(tmp_path / "staging" / "vanished.flac"),
                          status=state.DOWNLOADED, format="flac")
    job = job_with(config, [record])

    summary = process.run(config, job, tools=process.Tools(runner=FakeRunner()), log=lambda *_: None)

    assert summary.failed == [1]
    assert "is gone" in job.records()[0].notes


def test_a_failed_conversion_keeps_source_untouched(tmp_path):
    config = make_config(tmp_path)
    runner = FakeRunner(fails_conversion=True)
    source = Path(staged(tmp_path, "Kiasmos - Blurred.flac"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(source),
                          status=state.DOWNLOADED, format="flac")
    job = job_with(config, [record])
    source_bytes = source.read_bytes()

    summary = process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert summary.failed == [1]
    assert source.is_file(), "the download must survive a failed conversion"
    assert source.read_bytes() == source_bytes
    assert "conversion failed" in job.records()[0].notes
    assert not source.with_suffix(".aiff").exists()


def test_a_source_removal_failure_cleans_the_promoted_output(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    runner = FakeRunner()
    source = Path(staged(tmp_path, "Kiasmos - Blurred.flac"))
    original = source.read_bytes()
    unlink = Path.unlink

    def fail_source_removal(path: Path, *, missing_ok: bool = False) -> None:
        if path == source:
            raise PermissionError("source is locked")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_source_removal)

    with pytest.raises(process.ProcessError, match="cannot remove converted source"):
        process.convert(config, source, run=runner, log=lambda *_: None)

    assert source.read_bytes() == original
    assert not source.with_suffix(".aiff").exists()


def test_a_corrupt_download_is_removed_and_the_record_released(tmp_path, monkeypatch):
    """A peer can deliver bytes that are not audio of the advertised size. The converter would reject it, but
    a failed conversion keeps its download — so the file stayed in staging with a path on the record and no
    stage that would ever look at it again."""
    config = make_config(tmp_path)
    source = Path(staged(tmp_path, "Kiasmos - Blurred.flac"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(source),
                          status=state.DOWNLOADED, format="flac")
    job = job_with(config, [record])
    monkeypatch.setattr(process, "identify_one", lambda *_: pytest.fail("unreadable audio must not be identified"))
    append_event = state.Job.append_event

    def saved_before_event(self, event, **fields):
        if event == "placement_failed":
            saved = self.records()[0]
            assert saved.local_path == "" and saved.status == state.RETRY_LATER
        append_event(self, event, **fields)

    monkeypatch.setattr(state.Job, "append_event", saved_before_event)

    summary = process.run(config, job, tools=process.Tools(
        runner=FakeRunner(unreadable=True)), log=lambda *_: None)

    assert summary.failed == [1]
    assert not source.exists(), "a file nothing can decode is not kept"
    assert job.records()[0].local_path == ""
    assert job.records()[0].status == state.RETRY_LATER
    assert "ffmpeg can read" in job.records()[0].notes


def test_only_downloaded_records_are_processed(tmp_path):
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=staged(tmp_path, "x.flac"), status=state.PENDING)
    job = job_with(config, [record])

    summary = process.run(config, job, tools=process.Tools(runner=FakeRunner()), log=lambda *_: None)

    assert summary.placed == []
    assert job.records()[0].status == state.PENDING


# ── loudness ─────────────────────────────────────────────────────────────────


def test_the_normalizer_is_given_the_settings(tmp_path):
    config = make_config(tmp_path)
    runner = FakeRunner()
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])

    process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    (argv,) = runner.normalizations()
    assert argv[3:] == ["--target-lufs", "-14.0", "--true-peak", "-1.0", "--tolerance", "0.5"]
    assert job.records()[0].status == state.TAGGED


def test_a_pass_normalizes_only_its_own_files(tmp_path):
    """The normalizer re-measures every file in the directory it is given whose mtime moved, so handing it
    the lane re-encodes a whole library a pass never touched."""
    config = make_config(tmp_path)
    config.lossless.mkdir()
    library = aiff(config.lossless / "Nujabes - Aruarian Dance.aiff")
    before = (library.read_bytes(), library.stat().st_mtime_ns)
    runner = FakeRunner(rewrites=True)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])

    summary = process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert runner.normalized_names == [["Kiasmos - Blurred.aiff"]]
    assert (library.read_bytes(), library.stat().st_mtime_ns) == before
    assert b"normalized" in (config.lossless / "Kiasmos - Blurred.aiff").read_bytes(), "the result replaced it"
    assert sorted(path.name for path in config.lossless.iterdir()) == [
        ".normalized_state.json", "Kiasmos - Blurred.aiff", "Nujabes - Aruarian Dance.aiff"], \
        "no scratch directory is left behind"
    assert summary.normalized == [1]


def test_a_manual_normalizer_run_over_the_lane_skips_what_a_pass_delivered(tmp_path):
    """A pass normalizes copies and then tags the originals; the normalizer's own run over the lane must
    still see those files as done, or it re-measures the whole library."""
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    process.run(config, job, tools=process.Tools(runner=FakeRunner(note="skipped: true peak")),
                log=lambda *_: None)
    assert job.records()[0].status == state.TAGGED

    real = replace(config, normalize_tool=config_module.DEFAULTS.normalize_tool)
    manual = subprocess.run(process.normalizer_command(real, config.lossless, tmp_path / "report.txt"),
                            capture_output=True, text=True, check=True)

    assert "Library already normalized." in manual.stdout
    lane_state = json.loads((config.lossless / process.NORMALIZER_STATE).read_text(encoding="utf-8"))
    assert lane_state["Kiasmos - Blurred.aiff"]["note"] == "skipped: true peak", "the normalizer's verdict is kept"


def test_a_lane_state_that_cannot_be_read_is_left_for_the_normalizer(tmp_path):
    config = make_config(tmp_path)
    config.lossless.mkdir()
    lane_state = config.lossless / process.NORMALIZER_STATE
    lane_state.write_text("{not json", encoding="utf-8")
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])

    process.run(config, job, tools=process.Tools(runner=FakeRunner(note="skipped: true peak")),
                log=lambda *_: None)

    assert job.records()[0].status == state.TAGGED
    assert lane_state.read_text(encoding="utf-8") == "{not json"


def test_the_normalizer_runs_once_for_everything_in_a_lane(tmp_path):
    config = make_config(tmp_path)
    runner = FakeRunner()
    records = [
        state.Record(idx=1, artist="Kiasmos", title="Blurred",
                     local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")), status=state.DOWNLOADED,
                     format="aiff"),
        state.Record(idx=2, artist="UFO95", title="Solution",
                     local_path=str(aiff(tmp_path / "staging" / "UFO95 - Solution.aiff")), status=state.DOWNLOADED,
                     format="aiff"),
        state.Record(idx=3, artist="Villalobos", title="Fizheuer",
                     local_path=str(mp4(tmp_path / "staging" / "Villalobos - Fizheuer.m4a")), status=state.DOWNLOADED,
                     format="m4a"),
    ]
    job = job_with(config, records)

    summary = process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert len(runner.normalizations()) == 2, "one per lane that received something"
    assert summary.normalized == [1, 2, 3]
    assert [record.status for record in job.records()] == [state.TAGGED] * 3
    assert not job.finished(), "the run is finished by the import, not here"



def test_a_normalize_failure_leaves_those_records_to_retry(tmp_path):
    config = make_config(tmp_path)
    runner = FakeRunner(fails_normalize=True)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])

    summary = process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert summary.failed == [1]
    assert job.records()[0].status == state.RETRY_LATER
    assert not job.finished()
    assert (config.lossless / "Kiasmos - Blurred.aiff").is_file(), "it is placed either way"


def test_a_normalizer_that_counts_an_error_is_not_taken_as_success(tmp_path):
    """The script counts its own failures and returns 0 regardless, so an unencodable file would otherwise
    ship at its downloaded loudness with the record marked NORMALIZED."""
    config = make_config(tmp_path)
    runner = FakeRunner(normalizer_errors=1)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])

    summary = process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert summary.normalized == []
    assert summary.failed == [1]
    assert job.records()[0].status == state.RETRY_LATER
    assert "1 file(s)" in job.records()[0].notes, job.records()[0].notes


def test_a_normalizer_failure_is_pinned_on_the_file_it_names(tmp_path):
    """One unencodable file must not strand the track beside it. The tool counts its own failures and exits
    0, so its ERROR line is what decides which record stays open and which is at target."""
    config = make_config(tmp_path)
    runner = FakeRunner(normalizer_failed=("Kiasmos - Blurred.aiff",))
    records = [
        state.Record(idx=1, artist="Kiasmos", title="Blurred",
                     local_path=str(aiff(tmp_path / "staging" / "Kiasmos - Blurred.aiff")),
                     status=state.DOWNLOADED, format="aiff"),
        state.Record(idx=2, artist="UFO95", title="Solution",
                     local_path=str(aiff(tmp_path / "staging" / "UFO95 - Solution.aiff")),
                     status=state.DOWNLOADED, format="aiff"),
    ]
    job = job_with(config, records)

    summary = process.run(config, job, tools=process.Tools(runner=runner), log=lambda *_: None)

    assert summary.failed == [1]
    assert summary.normalized == [2], "the same lane, a different file"
    assert job.records()[0].status == state.RETRY_LATER
    assert job.records()[1].status == state.TAGGED
    assert "Encoding failed" in job.records()[0].notes, job.records()[0].notes
    assert (config.lossless / "Kiasmos - Blurred.aiff").is_file(), "it is placed either way"


# ── identifying, genring and tagging ─────────────────────────────────────────


def identification(artist: str = "Kiasmos", title: str = "Blurred", *, styles: tuple[str, ...] = (),
                   genres: tuple[str, ...] = (), seconds: int = 449, broken: bool = False):
    """Seams that answer at once, so the stage runs without any service being reachable."""

    class Hearing:
        def listen(self, path):
            if broken:
                raise identify.IdentifyError("fpcalc is not installed")
            return "FINGERPRINT", seconds

    class Matches:
        def match(self, fingerprint, seconds_):
            return [identify.Match(score=0.98, recordings=(identify.Candidate(
                id="rec-1", title=title, artists=(artist,), duration=float(seconds),
                album="Blurred", album_artists=(artist,)),))]

    class Brainz:
        """Shaped like the live one, which is the point: the release and the genres are only asked about
        when the recording names them, so a thinner fake would make the stage look like it skips them."""

        def recording(self, recording_id):
            return identify.Candidate(id=recording_id, title=title, artists=(artist,),
                                      releases=(identify.Release(id="rel-1",
                                                                 release_group_id="rg-1"),))

        def search(self, request):
            if broken:
                raise RuntimeError("musicbrainz is unreachable from here")
            return []

        def release(self, release_id):
            return identify.Release(id="rel-1", title="Blurred", date="2017-01-02",
                                    label="Erased Tapes", catalog_number="ERATP001",
                                    release_group_id="rg-1")

        def genres(self, release_group_id):
            return genres

    class Discogs:
        def styles(self, artist_, title_):
            return styles

    return Hearing(), Matches(), Brainz(), Discogs()


def with_identification(runner, *, styles: tuple[str, ...] = (), genres: tuple[str, ...] = (),
                        vocabulary: list[str] | None = None, mappings=None, broken: bool = False):
    hearing, matches, brainz, discogs = identification(styles=styles, genres=genres, broken=broken)
    return process.Tools(runner=runner, hearing=hearing, matches=matches, brainz=brainz,
                         discogs=discogs, vocabulary=vocabulary or ["Techno", "Jazz"],
                         mappings=mappings or {})


def test_a_track_is_identified_genred_and_tagged_on_its_way_through(tmp_path):
    """The whole stage, with the services faked and everything else real — including the file."""
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    tools = with_identification(FakeRunner(), styles=("Minimal Techno",),
                                mappings={fold("minimal techno"): "Techno"})

    summary = process.run(config, job, tools=tools, log=lambda *_: None)

    landed = config.lossless / "Kiasmos - Blurred.aiff"
    assert summary.tagged == [1], summary.report()
    assert job.records()[0].status == state.TAGGED
    assert job.records()[0].genre == "Techno"

    written = tag.read(landed)
    assert (written.title, written.artist) == ("Blurred", "Kiasmos")
    assert written.album == "Blurred"
    assert written.genre == "Techno"
    assert (written.label, written.catalog_number, written.year) == ("Erased Tapes", "ERATP001", "2017")
    assert written.release_id == "rel-1"


def test_a_download_the_fingerprint_credits_to_another_artist_is_never_delivered(tmp_path):
    """Asked for Apollo - Jamais, the peer sent Guts - Don't sleep ( Jamais À L'Heure ) 1995: the pass renamed
    it after the request and delivered it. The fingerprint knew."""
    config = make_config(tmp_path)
    source = aiff(tmp_path / "staging" / "05 Don't Sleep (Jamais À L'Heure) 1995.aiff")
    record = state.Record(idx=68, artist="Apollo", title="Jamais", duration_s=194, local_path=str(source),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    hearing, matches, brainz, discogs = identification(
        artist="Guts", title="Don't sleep ( Jamais À L'Heure ) 1995", seconds=191)
    tools = process.Tools(runner=FakeRunner(), hearing=hearing, matches=matches, brainz=brainz,
                          discogs=discogs, vocabulary=["Hip Hop"], mappings={})

    summary = process.run(config, job, tools=tools, log=lambda *_: None)

    saved = job.records()[0]
    assert summary.failed == [68] and summary.placed == []
    assert saved.status == state.RETRY_LATER and saved.local_path == ""
    assert "Guts" in saved.notes
    assert not (config.lossless / "Apollo - Jamais.aiff").exists()
    assert not source.exists(), "the wrong file is not kept in staging"


def test_a_download_far_from_the_requested_length_is_never_delivered(tmp_path):
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", duration_s=449,
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    hearing, matches, brainz, discogs = identification(seconds=449 + 30)
    tools = process.Tools(runner=FakeRunner(), hearing=hearing, matches=matches, brainz=brainz,
                          discogs=discogs, vocabulary=["Techno"], mappings={})

    summary = process.run(config, job, tools=tools, log=lambda *_: None)

    assert summary.failed == [1]
    assert job.records()[0].status == state.RETRY_LATER
    assert not (config.lossless / "Kiasmos - Blurred.aiff").exists()


def test_a_genre_nothing_maps_is_left_for_the_skill_and_said_so(tmp_path):
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    tools = with_identification(FakeRunner(), styles=("Krautrock",), genres=("Field Recording",))

    summary = process.run(config, job, tools=tools, log=lambda *_: None)

    assert summary.ungenred == [1]
    assert job.records()[0].status == state.TAGGED, "tagged, just without a genre"
    assert job.records()[0].genre == ""
    assert tag.read(config.lossless / "Kiasmos - Blurred.aiff").genre == ""


@pytest.mark.parametrize("audio_file", [aiff, mp4])
@pytest.mark.parametrize("checkpoint", [state.DOWNLOADED, state.NORMALIZED, state.RETRY_LATER])
@pytest.mark.parametrize(("incoming", "styles", "inherited", "expected"), [
    ("Electronic;Rock", ("Minimal Techno",), "", "Techno"),
    ("Dub Techno", (), "", "Techno"),
    ("World", ("Minimal Techno",), "", "World"),
    ("Folk & Roots", ("Minimal Techno",), "", "Folk & Roots"),
    ("Unmapped", (), "", ""),
    ("Electronic", ("Minimal Techno",), "World", "World"),
])
def test_processing_writes_canonical_genres_before_export(
    tmp_path, audio_file, checkpoint, incoming, styles, inherited, expected,
):
    config = make_config(tmp_path)
    folder = config.staging if checkpoint == state.DOWNLOADED else config.lossless
    folder.mkdir(parents=True, exist_ok=True)
    suffix = ".aiff" if audio_file is aiff else ".m4a"
    path = audio_file(folder / f"Kiasmos - Blurred{suffix}")
    tag.write(path, tag.Tags(genre=incoming))
    record = state.Record(1, "Kiasmos", "Blurred", status=checkpoint,
                          local_path=str(path), format=suffix[1:], genre=inherited)
    job = job_with(config, [record])
    tools = with_identification(
        FakeRunner(), styles=styles, vocabulary=["Techno", "World", "Folk & Roots"],
        mappings={"minimal techno": "Techno", "dub techno": "Techno",
                  "world": "World", "folk": "Folk & Roots"},
    )

    summary = process.run(config, job, tools=tools, log=lambda *_: None)

    saved = job.records()[0]
    assert saved.status == state.TAGGED
    assert saved.genre == tag.read(Path(saved.local_path)).genre == expected
    assert summary.ungenred == ([] if expected else [1])


def test_a_track_the_services_know_nothing_about_says_so(tmp_path):
    """2026-10-13: with nothing offered the stage logged no genre line at all, so a reader of the run could
    not tell "no genre" from "no answer". The log is the only record of a track's source genres — the written
    tag keeps the family and nothing else — and a rule that reads sources off the run needs every track's own
    line, including this one."""
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    tools = with_identification(FakeRunner())
    said: list[str] = []

    summary = process.run(config, job, tools=tools, log=said.append)

    assert summary.ungenred == [1], summary.report()
    assert any("no genre offered" in line for line in said), said


def test_a_genre_the_table_knows_is_taken_from_the_services(tmp_path):
    """MusicBrainz's genres are the weak second opinion behind Discogs styles."""
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    tools = with_identification(FakeRunner(), genres=("jazz",), mappings={fold("jazz"): "Jazz"})

    process.run(config, job, tools=tools, log=lambda *_: None)

    assert job.records()[0].genre == "Jazz"


def test_a_genre_the_table_takes_says_what_else_was_offered(tmp_path):
    """2026-10-15: the line named only the name that won, so a source genre the table has no line for — the
    one a rule reading sources off the run is looking for — vanished whenever a mappable name came with it.
    The run's log is the only record of a track's source genres, so it names all of them."""
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    tools = with_identification(FakeRunner(), styles=("Deep Techno",), genres=("techno",),
                                mappings={fold("techno"): "Techno"})
    said: list[str] = []

    process.run(config, job, tools=tools, log=said.append)

    assert job.records()[0].genre == "Techno"
    assert any("Deep Techno" in line and "Techno" in line for line in said), said


def test_a_service_that_fails_leaves_the_name_doing_the_work(tmp_path):
    """The last resort, reached because a service was unreachable rather than because it was asked and
    had nothing."""
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    tag.write(Path(record.local_path), tag.Tags(genre="Unmapped"))
    tools = with_identification(FakeRunner(), broken=True)

    summary = process.run(config, job, tools=tools, log=lambda *_: None)

    assert summary.failed == []
    assert job.records()[0].status == state.TAGGED
    written = tag.read(config.lossless / "Kiasmos - Blurred.aiff")
    assert (written.title, written.artist) == ("Blurred", "Kiasmos"), "the request's own name"
    assert written.album == "", "and nothing invented beyond it"
    assert written.genre == job.records()[0].genre == "Unmapped"


# ── re-tagging what a changed table left behind ──────────────────────────────


# ── rebuilding a record from its file ────────────────────────────


def test_reconcile_reads_a_record_back_off_the_file_this_run_downloaded(tmp_path):
    """A status is memory and the file is the truth. The trap it must not fall into is the one that
    matched by name across the whole library — a track already held is not this run's."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    placed = aiff(config.lossless / "Kiasmos - Blurred.aiff")
    tag.write(placed, tag.Tags(title="Blurred", artist="Kiasmos", genre="Techno"))
    his_own = config.lossy / "Somebody - Elsewhere.mp3"
    his_own.parent.mkdir(parents=True, exist_ok=True)
    his_own.write_bytes(b"audio")
    fetched = state.Record(idx=1, artist="Kiasmos", title="Blurred", status=state.PENDING)
    never = state.Record(idx=2, artist="Somebody", title="Elsewhere", status=state.PENDING)
    job = job_with(config, [fetched, never])
    job.append_event("downloaded", idx=1, path=str(config.staging / "Kiasmos - Blurred.flac"))

    summary = process.reconcile(config, job, log=lambda *_: None)

    assert summary.reconciled == [1]
    assert job.records()[0].status == state.TAGGED
    assert job.records()[0].local_path == str(placed)
    assert job.records()[0].genre == "Techno"
    assert job.records()[1].status == state.PENDING, "a track the run never fetched is left alone"
    assert job.records()[1].local_path == "", "and not adopted by name"


def test_reconcile_leaves_an_imported_track_imported(tmp_path):
    """The file in the lane is not the whole truth about a track the import has finished: the collection's row
    is. Rebuilt from the file alone, 49 imported tracks came back as merely tagged."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    placed = aiff(config.lossless / "Kiasmos - Blurred.aiff")
    tag.write(placed, tag.Tags(title="Blurred", artist="Kiasmos", genre="Techno"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", status=state.IMPORTED,
                          local_path=str(placed), genre="Techno")
    job = job_with(config, [record])
    job.append_event("downloaded", idx=1, path=str(config.staging / "Kiasmos - Blurred.flac"))

    summary = process.reconcile(config, job)

    assert summary.already == [1], "nothing was rebuilt, so nothing was written"
    assert summary.reconciled == []
    assert job.records()[0].status == state.IMPORTED


def test_reconcile_still_repoints_an_imported_record_whose_path_was_lost(tmp_path):
    """The other half: the status is kept, the path is repaired."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    placed = aiff(config.lossless / "Kiasmos - Blurred.aiff")
    tag.write(placed, tag.Tags(title="Blurred", artist="Kiasmos"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", status=state.IMPORTED,
                          local_path=str(config.staging / "stale.flac"))
    job = job_with(config, [record])
    job.append_event("downloaded", idx=1, path=str(config.staging / "Kiasmos - Blurred.flac"))

    summary = process.reconcile(config, job)

    assert summary.reconciled == [1]
    after = job.records()[0]
    assert after.local_path == str(placed), "the record follows the file"
    assert after.status == state.IMPORTED, "and the collection's row is still what it points at"


def test_reconcile_names_what_it_cannot_find_rather_than_guessing(tmp_path):
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", status=state.RETRY_LATER)
    job = job_with(config, [record])
    job.append_event("downloaded", idx=1, path=str(config.staging / "Kiasmos - Blurred.flac"))

    summary = process.reconcile(config, job, log=lambda *_: None)

    assert summary.missing == [1]
    assert summary.reconciled == []
    assert job.records()[0].status == state.RETRY_LATER, "nothing is written about a file that is not there"


def test_a_re_tag_replaces_the_genre_the_file_already_carries(tmp_path):
    """The table moved under a tagged file, and a deliberate pass is what reaches the file."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    path = aiff(config.lossless / "Kiasmos - Blurred.aiff")
    tag.write(path, tag.Tags(title="Blurred", artist="Kiasmos", genre="Pop"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(path),
                          status=state.TAGGED)
    job = job_with(config, [record])
    hearing, matches, brainz, discogs = identification(genres=("jazz",))
    tools = process.Tools(hearing=hearing, matches=matches, brainz=brainz, discogs=discogs,
                          vocabulary=["Jazz & Soul"], mappings={"jazz": "Jazz & Soul"})

    summary = process.retag(config, job, tools=tools, log=lambda *_: None)

    assert tag.read(path).genre == "Jazz & Soul", "written over the name the old table left"
    assert job.records()[0].genre == "Jazz & Soul", "the record follows the file, as it does in a run"
    assert summary.retagged == [1]


def test_a_re_tag_that_resolves_to_nothing_takes_the_old_name_off(tmp_path):
    """The import reads the file, so a name the collection has not got has to come off."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    path = aiff(config.lossless / "Ivete Sangalo - Raiz.aiff")
    tag.write(path, tag.Tags(title="Raiz", artist="Ivete Sangalo", genre="Baiuca;Galicia;Music"))
    record = state.Record(idx=1, artist="Ivete Sangalo", title="Raiz", local_path=str(path),
                          status=state.TAGGED)
    job = job_with(config, [record])
    hearing, matches, brainz, discogs = identification(styles=("krautrock",))
    tools = process.Tools(hearing=hearing, matches=matches, brainz=brainz, discogs=discogs,
                          vocabulary=["Jazz & Soul"], mappings={"jazz": "Jazz & Soul"})

    summary = process.retag(config, job, tools=tools, log=lambda *_: None)

    assert tag.read(path).genre == ""
    assert summary.cleared == [1]
    assert summary.retagged == []


def test_a_re_tag_that_could_not_ask_leaves_the_name_alone(tmp_path):
    """2026-10-15: a service that could not be reached is not an answer. The blank it leaves is not the
    table's verdict, and the next pass — which asks again — puts the name back, so two passes over one run
    disagreed on 23 of 287 records and every one of them was a lookup that failed."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    path = aiff(config.lossless / "Kiasmos - Blurred.aiff")
    tag.write(path, tag.Tags(title="Blurred", artist="Kiasmos", genre="Techno"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(path),
                          status=state.TAGGED)
    job = job_with(config, [record])
    hearing, matches, brainz, discogs = identification(broken=True)
    tools = process.Tools(hearing=hearing, matches=matches, brainz=brainz, discogs=discogs,
                          vocabulary=["Techno"], mappings={"techno": "Techno"})
    said: list[str] = []

    summary = process.retag(config, job, tools=tools, log=said.append)

    assert tag.read(path).genre == "Techno", "the name it carries stays"
    assert summary.unasked == [1]
    assert summary.cleared == [] and summary.retagged == [], "neither an answer nor a clearing"
    assert any("could not be asked" in line for line in said), said


def test_a_re_tag_with_no_taxonomy_leaves_the_genre_on_the_file(tmp_path):
    """The collection can have genres even when no taxonomy was loaded."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    path = aiff(config.lossless / "Kiasmos - Blurred.aiff")
    tag.write(path, tag.Tags(title="Blurred", artist="Kiasmos", genre="Techno"))
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(path),
                          status=state.TAGGED, genre="Techno")
    job = job_with(config, [record])
    hearing, matches, brainz, discogs = identification(genres=("techno",))
    tools = process.Tools(hearing=hearing, matches=matches, brainz=brainz, discogs=discogs,
                          vocabulary=["Techno"])
    said: list[str] = []

    summary = process.retag(config, job, tools=tools, log=said.append)

    assert tag.read(path).genre == "Techno", "nothing was consulted, so nothing is the verdict"
    assert job.records()[0].genre == "Techno"
    assert summary.unasked == [1]
    assert summary.cleared == [] and summary.retagged == []
    assert any("taxonomy" in line for line in said), said


def test_a_name_that_fitted_nothing_is_recorded_so_it_can_be_counted(tmp_path):
    """Five tracks carrying a name that fits nothing is what turns it into a proposal."""
    config = make_config(tmp_path)
    record = state.Record(idx=1, artist="Kiasmos", title="Blurred",
                          local_path=str(aiff(tmp_path / "staging" / "Blurred.aiff")),
                          status=state.DOWNLOADED, format="aiff")
    job = job_with(config, [record])
    tools = with_identification(FakeRunner(), styles=("Krautrock", "Kosmische"))

    process.run(config, job, tools=tools, log=lambda *_: None)

    recorded = [entry for entry in job.events() if entry["event"] == state.UNGENERED_EVENT]
    assert len(recorded) == 1
    assert recorded[0]["names"] == ["Krautrock", "Kosmische"]


# ── the canonical tools ──────────────────────────────────────────────────────


def test_a_binary_that_is_not_installed_is_a_process_error():
    """ffprobe is the first thing the stage runs, and subprocess raises FileNotFoundError for it."""
    with pytest.raises(process.ProcessError, match="cannot run ffprobe-not-installed"):
        process.execute(["ffprobe-not-installed", "-version"])


def test_the_normalizer_runs_under_a_python_interpreter(monkeypatch, tmp_path):
    config = replace(config_module.DEFAULTS, normalize_tool=tmp_path / "normalize.py")
    monkeypatch.setattr(process.sys, "executable", "/usr/bin/interpreter")

    command = process.normalizer_command(config, tmp_path, tmp_path / "report.txt")

    assert command[:2] == ["/usr/bin/interpreter", str(tmp_path / "normalize.py")]


@pytest.mark.parametrize("marker", ["frozen", "__compiled__"])
def test_a_frozen_executable_runs_the_normalizer_in_its_own_process(monkeypatch, tmp_path, marker):
    """A standalone build ships no interpreter, so the executable has to expose the normalizer itself,
    and it is told where to write the report a windowed binary cannot print."""
    config = replace(config_module.DEFAULTS, normalize_tool=tmp_path / "normalize.py")
    monkeypatch.setattr(process.sys, "executable", r"C:\app\music-agent.exe")
    if marker == "frozen":
        monkeypatch.setattr(process.sys, marker, True, raising=False)
    else:
        monkeypatch.setattr(process, marker, object(), raising=False)

    command = process.normalizer_command(config, tmp_path, tmp_path / "report.txt")

    assert command[:4] == [r"C:\app\music-agent.exe", "--normalize", str(tmp_path / "report.txt"),
                           str(tmp_path / "normalize.py")]


@pytest.mark.parametrize('checkpoint', [state.CONVERTED, state.NORMALIZED, state.RETRY_LATER])
def test_resume_processes_saved_audio_checkpoint_without_replacing_file(tmp_path, checkpoint):
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True)
    audio = aiff(config.lossless / 'Kiasmos - Blurred.aiff')
    record = state.Record(1, 'Kiasmos', 'Blurred', status=checkpoint,
                          local_path=str(audio), format='aiff', genre='Techno')
    job = job_with(config, [record])
    runner = FakeRunner()
    tools = with_identification(runner, styles=('Minimal Techno',))

    process.run(config, job.execution(), tools=tools, log=lambda message: None)

    saved = job.records()[0]
    assert saved.status == state.TAGGED
    assert saved.local_path == str(audio)
    assert tag.read(audio).title == 'Blurred'
    assert runner.conversion_count == 0
    assert bool(runner.normalizations()) == (checkpoint != state.NORMALIZED)


@pytest.mark.parametrize("checkpoint", [state.DOWNLOADED, state.CONVERTED, state.NORMALIZED])
def test_identified_files_reuse_their_tags(tmp_path, monkeypatch, checkpoint):
    config = make_config(tmp_path)
    folder = config.staging if checkpoint == state.DOWNLOADED else config.lossless
    folder.mkdir(exist_ok=True)
    audio = aiff(folder / "Kiasmos - Blurred.aiff")
    stored = tag.Tags(title="From MusicBrainz", artist="Artist", genre="Techno", release_id="rel-1")
    tag.write(audio, stored)
    job = job_with(config, [state.Record(1, "Kiasmos", "Blurred", status=checkpoint, local_path=str(audio))])
    monkeypatch.setattr(process, "identify_one", lambda *_: pytest.fail("the release ID is cached"))

    summary = process.run(config, job, tools=with_identification(FakeRunner()), log=lambda *_: None)

    assert summary.tagged == [1]
    record = job.records()[0]
    assert tag.read(Path(record.local_path)) == stored
    assert record.genre == "Techno"


def test_a_genre_the_taxonomy_could_not_rule_on_stays_on_the_file(tmp_path):
    """An empty taxonomy is not a verdict: the file keeps the genre it arrived with."""
    config = make_config(tmp_path)
    config.lossless.mkdir(parents=True, exist_ok=True)
    audio = aiff(config.lossless / "Kiasmos - Blurred.aiff")
    tag.write(audio, tag.Tags(title="Blurred", artist="Kiasmos", genre="Techno"))
    job = job_with(config, [state.Record(idx=1, artist="Kiasmos", title="Blurred",
                                         status=state.NORMALIZED, local_path=str(audio),
                                         format="aiff", genre="Techno")])
    hearing, matches, brainz, discogs = identification(genres=("techno",))
    tools = process.Tools(runner=FakeRunner(), hearing=hearing, matches=matches,
                          brainz=brainz, discogs=discogs, vocabulary=["Techno"])

    summary = process.run(config, job, tools=tools, log=lambda *_: None)

    assert summary.tagged == [1]
    assert tag.read(audio).genre == "Techno", "the incoming genre is what the file still says"


def test_a_stop_request_ends_the_stage_between_tracks(tmp_path):
    """Closing the window must not wait for hours of tagging: the loop yields, the records stay resumable."""
    config = make_config(tmp_path)
    audio = tmp_path / "staging" / "Kiasmos - Blurred.flac"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"audio")
    job = job_with(config, [state.Record(idx=1, artist="Kiasmos", title="Blurred",
                                        status=state.DOWNLOADED, local_path=str(audio))])
    stop = threading.Event()
    stop.set()

    summary = process.run(config, job, tools=with_identification(FakeRunner()), log=lambda *_: None,
                          stop_event=stop)

    assert summary.placed == [] and summary.tagged == []
    assert job.records()[0].status == state.DOWNLOADED, "nothing was touched, so the pass resumes"

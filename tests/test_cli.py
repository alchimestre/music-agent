"""The CLI contract: what `status` prints, which is what the caller reads."""

from __future__ import annotations

import json
from argparse import ArgumentTypeError, Namespace
from io import StringIO
from pathlib import Path

import pytest

from audio_files import aiff

from music_agent import acquire
from music_agent import cli as cli_module
from music_agent import config as config_module
from music_agent import deezer, exporting, lanes, library, playlists, spotify, state, sweep, youtube
from music_agent import passes as pipeline_passes
from music_agent.cli import main
from fake_server import Direct
from music_agent.rules import Candidate

FAKE = str(Path(__file__).parent / "fake_server.py")

SETTLED = state.Record(idx=1, artist="Kiasmos", title="Blurred", duration_s=449,
                       candidates=[Candidate(user="vinyl_only", path=r"M\Kiasmos - Blurred.flac",
                                             duration=448)])
WAITING = state.Record(idx=2, artist="Ntogn", title="Mines", duration_s=528,
                       candidates=[Candidate(user="mole", path=r"M\Ntogn - .aiff",
                                             duration=528)])
EMPTY = state.Record(idx=3, artist="Sven Wunder", title="Lotus", duration_s=260,
                     candidates=[Candidate(user="crateguy", path=r"M\Sven Wunder - Lotus.aiff",
                                           duration=290)])


def make_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text('[paths]\nstate = "state"\n'
                    'lossless = "lossless"\nlossy = "lossy"\n', encoding="utf-8")
    return path


def seed(config_path: Path, records: list[state.Record]) -> state.Job:
    job = state.create(config_module.load(config_path), "run")
    job.write_records(records)
    return job


def test_status_before_any_run_says_so(tmp_path, capsys):
    assert main(["--config", str(make_config(tmp_path)), "status"]) == 0
    assert "no runs yet" in capsys.readouterr().out


def test_tidy_ends_with_whether_a_person_has_anything_to_do(tmp_path, capsys, monkeypatch):
    """Four checks, each owned by a verb of its own and each easy to forget. The exit status is what a
    wrapper branches on, so a clean pass has to be 0 and a finding has to be 1 and name the verb that
    clears it."""
    import pyrekordbox

    from music_agent import backfill, duplicates

    class Rows:
        merges: list = []
        files: list = []

        def report(self) -> str:
            return "0 duplicate groups"

    class Gaps:
        candidates: list = []

        def report(self) -> str:
            return "0 to add"

    class Database:
        def close(self) -> None:
            pass

    monkeypatch.setattr(pyrekordbox, "Rekordbox6Database", Database)
    monkeypatch.setattr(duplicates, "copies", lambda db: [])
    monkeypatch.setattr(duplicates, "plan", lambda *args, **kwargs: Rows())
    monkeypatch.setattr(backfill, "plan", lambda *args, **kwargs: Gaps())
    monkeypatch.setattr(library, "unpointed", lambda config, **kwargs: library.Unpointed())
    config_path = make_config(tmp_path)
    seed(config_path, [])

    assert main(["--config", str(config_path), "tidy"]) == 0
    assert "nothing to do" in capsys.readouterr().out

    monkeypatch.setattr(library, "unpointed",
                        lambda config, **kwargs: library.Unpointed(staged=[tmp_path / "x.flac"]))

    assert main(["--config", str(config_path), "tidy"]) == 1
    out = capsys.readouterr().out
    assert "staging" in out
    assert "music-agent sweep --apply" in out


def test_a_finished_run_is_still_the_one_a_command_works_on(tmp_path, capsys):
    """The import finishes a run and nothing else, so what it leaves open has to stay reachable without
    naming the run. On 2026-10-12 `music-agent review` said there was nothing to review while a queue of
    26 tracks sat in the only run there was."""
    config_path = make_config(tmp_path)
    job = seed(config_path, [SETTLED, WAITING])
    job.finish()

    assert main(["--config", str(config_path), "status"]) == 0
    out = capsys.readouterr().out
    assert "finished: yes" in out
    assert "1 in review" in out

    assert main(["--config", str(config_path), "review"]) == 0
    assert "Ntogn - Mines" in capsys.readouterr().out, "the queue is still there to work"


def test_a_run_still_in_flight_wins_over_a_newer_finished_one(tmp_path, capsys):
    """Resume means the run in flight, not the newest run there is."""
    config_path = make_config(tmp_path)
    in_flight = seed(config_path, [SETTLED, WAITING])
    finished = state.create(config_module.load(config_path), "later")
    finished.write_records([SETTLED, WAITING])
    finished.finish()

    assert main(["--config", str(config_path), "review", "--skip", "2"]) == 0

    assert in_flight.records()[1].decision == state.SKIPPED
    assert finished.records()[1].decision == state.UNDECIDED


def test_status_reports_the_counts(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, WAITING, EMPTY])
    assert main(["--config", str(config_path), "status"]) == 0

    out = capsys.readouterr().out
    assert "3 tracks" in out
    assert "1 in review" in out
    assert "1 settled" in out
    assert "1 without an offer" in out


def test_the_queue_lists_what_needs_a_decision(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, WAITING, EMPTY])
    main(["--config", str(config_path), "status", "--queue"])

    out = capsys.readouterr().out
    assert "Ntogn - Mines" in out
    assert "the filename names no track" in out
    assert "Kiasmos" not in out                     # settled, so not the human's problem
    assert "1. aiff" in out, "a candidate line starts with the number review --accept takes"
    assert "Ntogn - .aiff" in out, "and names the file that number would fetch"
    assert "every one was ruled out" in out


def test_the_counts_say_why_nothing_was_usable(tmp_path, capsys):
    """A quiet network written down as a fact about the tracks was the whole problem."""
    config_path = make_config(tmp_path)
    job = seed(config_path, [SETTLED, WAITING, EMPTY])
    job.write_records([SETTLED, WAITING, EMPTY])

    assert main(["--config", str(config_path), "status"]) == 0

    out = capsys.readouterr().out
    assert "1 without an offer" in out
    assert "of those: 0 not searched" in out
    assert "0 the network offered nothing" in out
    assert "1 every offer ruled out" in out


def test_a_track_no_pass_reached_is_not_called_unusable(tmp_path, capsys):
    """A search that answered with nothing and one that never happened are not the same fact, and the
    log is where the difference is kept."""
    config_path = make_config(tmp_path)
    job = seed(config_path, [state.Record(idx=1, artist="Sven Wunder", title="Lotus")])
    job.append_event("created", idx=1)

    main(["--config", str(config_path), "status", "--queue"])

    out = capsys.readouterr().out
    assert "1 not searched" in out

    job.append_event("searched", idx=1, added=0, offered=0)
    main(["--config", str(config_path), "status", "--queue"])
    out = capsys.readouterr().out
    assert "1 the network offered nothing" in out
    assert "not searched" in out and "0 not searched" in out


def test_the_queue_says_so_when_it_is_empty(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED])
    main(["--config", str(config_path), "status", "--queue"])

    out = capsys.readouterr().out
    assert "the queue is empty" in out
    assert "another search" not in out


def test_the_config_may_be_given_before_or_after_the_command(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED])

    assert main(["--config", str(config_path), "status"]) == 0
    assert "1 track ·" in capsys.readouterr().out
    assert main(["status", "--config", str(config_path)]) == 0
    assert "1 track ·" in capsys.readouterr().out


def test_an_unknown_run_is_an_error(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED])
    assert main(["--config", str(config_path), "status", "--job", "nope"]) == 1
    assert "no run called" in capsys.readouterr().err


def test_a_named_run_can_be_selected(tmp_path, capsys):
    config_path = make_config(tmp_path)
    job = seed(config_path, [SETTLED])
    assert main(["--config", str(config_path), "status", "--job", job.id]) == 0
    assert job.id in capsys.readouterr().out


def test_a_name_that_fitted_nothing_is_counted(tmp_path, capsys):
    """No longer a proposal to accept: the vocabulary lives in music-tagger's taxonomy, so the report says
    what was seen and where the line would go — and asks nothing."""
    config_path = make_config(tmp_path)
    config = config_module.load(config_path)
    job = state.create(config, "run")
    job.write_records([state.Record(idx=1, artist="Kiasmos", title="Blurred",
                                    status=state.TAGGED, genre="")])
    for index in range(5):
        job.append_event(state.UNGENERED_EVENT, idx=index, names=["Goa Trance"])

    assert main(["--config", str(config_path), "status", "--queue"]) == 0

    out = capsys.readouterr().out
    assert "without a genre" in out
    assert "Goa Trance" in out and "5" in out
    assert "taxonomy" in out, "where the line would go, since that is not this repo's file"


def test_a_name_seen_on_a_few_tracks_is_reported_too(tmp_path, capsys):
    """The counting has no threshold any more: a name seen twice is as worth knowing about as one seen
    five times, and neither is a question for a person."""
    config_path = make_config(tmp_path)
    config = config_module.load(config_path)
    job = state.create(config, "run")
    job.write_records([state.Record(idx=1, artist="Kiasmos", title="Blurred",
                                    status=state.TAGGED, genre="")])
    for index in range(2):
        job.append_event(state.UNGENERED_EVENT, idx=index, names=["Goa Trance"])

    main(["--config", str(config_path), "status", "--queue"])

    assert "Goa Trance" in capsys.readouterr().out


def test_a_track_left_without_a_genre_is_reported_once_the_run_has_finished(tmp_path, capsys):
    """The report cannot look only for the status a track holds half-way through: a run ends at
    `imported`, and a real one reported five ungenred tracks while the queue said nothing."""
    config_path = make_config(tmp_path)
    config = config_module.load(config_path)
    job = state.create(config, "run")
    job.write_records([state.Record(idx=1, artist="Phara", title="Six Is A Charm", status=state.IMPORTED,
                                    local_path="/tmp/Six Is A Charm.aiff"),
                       state.Record(idx=2, artist="Kiasmos", title="Blurred", status=state.IMPORTED,
                                    genre="Techno", local_path="/tmp/Blurred.aiff")])

    main(["--config", str(config_path), "status", "--queue"])

    out = capsys.readouterr().out
    assert "1 without a genre" in out
    assert "Six Is A Charm" in out
    assert "Blurred" not in out


def test_the_genre_report_does_not_open_the_collection(tmp_path, capsys, monkeypatch):
    """The vocabulary moved to music-tagger, so nothing here reads the collection for a genre: the report is
    the tracks that got none, and the names seen on them."""
    def explode(config):
        raise AssertionError("status opened the collection for a genre")

    monkeypatch.setattr(library, "open", explode)
    config_path = make_config(tmp_path)
    job = state.create(config_module.load(config_path), "run")
    job.write_records([state.Record(idx=1, artist="Kiasmos", title="Blurred",
                                    status=state.TAGGED, genre="")])

    main(["--config", str(config_path), "status", "--queue"])

    assert "without a genre" in capsys.readouterr().out


def test_the_collection_is_not_opened_when_no_track_needs_a_genre(tmp_path, monkeypatch):
    """Status is a display command; the database is asked only when there is a judgement to make."""
    config_path = make_config(tmp_path)
    config = config_module.load(config_path)
    job = state.create(config, "run")
    job.write_records([state.Record(idx=1, artist="Kiasmos", title="Blurred",
                                    status=state.TAGGED, genre="Techno")])

    def never(config):
        raise AssertionError("the collection was read for nothing")

    monkeypatch.setattr(library, "open", never)
    assert main(["--config", str(config_path), "status", "--queue"]) == 0


def test_the_taxonomy_line_says_which_kind_of_absent(tmp_path, capsys, monkeypatch):
    """Two different problems, and the line is what tells them apart: nothing configured at all, and a path
    configured with no file behind it. An unconfigured one used to print `.`, which is what `Path("")`
    renders as and reads as a directory that was looked in and found empty."""
    monkeypatch.setattr(library, "genres", lambda config: [])
    for name in ("ACOUSTID_API_KEY", "MUSICBRAINZ_CONTACT", "DISCOGS_TOKEN"):
        monkeypatch.setenv(name, "test")

    plain = tmp_path / "plain.toml"
    plain.write_text('[paths]\nstate = "state"\n', encoding="utf-8")
    pipeline_passes.tools(config_module.load(plain))
    assert "no genre taxonomy at (unset)" in capsys.readouterr().err

    missing = tmp_path / "nowhere.json"
    configured = tmp_path / "configured.toml"
    configured.write_text(f'[paths]\nstate = "state"\n\n[genres]\ntaxonomy = "{missing}"\n', encoding="utf-8")
    pipeline_passes.tools(config_module.load(configured))
    assert f"no genre taxonomy at {missing}" in capsys.readouterr().err


# ── the review command ───────────────────────────────────────────


def test_review_skips_a_track_by_hand(tmp_path, capsys):
    """The queue is durable state and the flags are one client of it: nothing blocks on a keystroke."""
    config_path = make_config(tmp_path)
    job = seed(config_path, [SETTLED, WAITING])

    assert main(["--config", str(config_path), "review", "--skip", "2"]) == 0

    assert "skipped" in capsys.readouterr().out
    assert job.records()[1].decision == state.SKIPPED
    assert job.events()[-1]["event"] == "skipped"


def test_review_calls_a_track_not_found(tmp_path, capsys):
    config_path = make_config(tmp_path)
    job = seed(config_path, [SETTLED, WAITING])

    assert main(["--config", str(config_path), "review", "--not-found", "2"]) == 0

    record = job.records()[1]
    assert record.decision == state.DECLINED
    assert record.status == state.PENDING


def test_a_track_settled_by_hand_leaves_the_queue(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, WAITING])
    main(["--config", str(config_path), "review", "--skip", "2"])
    capsys.readouterr()

    assert main(["--config", str(config_path), "status", "--queue"]) == 0

    out = capsys.readouterr().out
    assert "the queue is empty" in out
    assert "1 settled by hand" in out
    assert "skipped" in out


def test_review_takes_one_decision_at_a_time(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, WAITING])

    assert main(["--config", str(config_path), "review", "--skip", "2", "--not-found", "2"]) == 1
    assert "one decision at a time" in capsys.readouterr().err


def test_review_of_a_track_that_is_not_in_the_run_is_an_error(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, WAITING])

    assert main(["--config", str(config_path), "review", "--skip", "99"]) == 1
    assert "not in this run" in capsys.readouterr().err


def test_review_with_no_terminal_prints_the_queue(tmp_path, capsys):
    """The queue is printed rather than drawn: the track, why it is there, and what a number takes."""
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, WAITING])

    assert main(["--config", str(config_path), "review"]) == 0

    out = capsys.readouterr().out
    assert "Ntogn - Mines" in out
    assert "the filename names no track" in out
    assert "Ntogn - .aiff" in out
    assert "settle one by hand" in out


def test_accepting_without_a_candidate_to_take_is_refused(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, EMPTY])              # EMPTY's only offer is rejected

    assert main(["--config", str(config_path), "review", "--accept", "3"]) == 1
    assert "no candidate on offer" in capsys.readouterr().err


def test_a_candidate_number_outside_the_offers_is_refused(tmp_path, capsys):
    config_path = make_config(tmp_path)
    seed(config_path, [SETTLED, WAITING])

    assert main(["--config", str(config_path), "review", "--accept", "2", "--candidate", "3"]) == 1
    assert "so 3 is not one of them" in capsys.readouterr().err


# ── what nothing points at (the map's leftovers) ─────────────────────────────


def make_paths_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text('[paths]\nstate = "state"\nstaging = "staging"\n'
                    'lossless = "lossless"\nlossy = "lossy"\n'
                    f'peers = "{tmp_path / "peers.json"}"\n', encoding="utf-8")
    return path


def test_the_files_report_names_what_nothing_points_at(tmp_path, capsys, monkeypatch):
    """A refused placement leaves its file in staging, a re-download can leave a second copy in a lane, and
    a row can outlive its file. All three are reported and none is repaired unasked."""
    config_path = make_paths_config(tmp_path)
    job = seed(config_path, [SETTLED])
    job.write_records([state.Record(idx=1, artist="Kiasmos", title="Blurred",
                                    status=state.DOWNLOADED,
                                    local_path=str(tmp_path / "staging" / "Kiasmos - Blurred.flac"))])

    (tmp_path / "staging").mkdir()
    (tmp_path / "staging" / "Kiasmos - Blurred.flac").write_bytes(b"the track's own file")
    (tmp_path / "staging" / "01 - Left Behind.aiff.part").write_bytes(b"a cancelled transfer's leftovers")
    (tmp_path / "lossless").mkdir()
    (tmp_path / "lossless" / "Nobody - Nothing.aiff").write_bytes(b"a copy no row points at")
    gone = lanes.Held(artist="Gone", title="Missing",
                      seconds=200, path=str(tmp_path / "lossless" / "Gone - Missing.aiff"))
    monkeypatch.setattr(library, "read_database", lambda: ([gone], []))

    assert main(["--config", str(config_path), "status", "--files"]) == 0

    out = capsys.readouterr().out
    assert "01 - Left Behind.aiff.part" in out
    assert "in staging that this run does not point at" in out
    assert "Nobody - Nothing.aiff" in out
    assert "no row and no record points at" in out
    assert "Gone - Missing.aiff" in out, "a row whose file has gone is the other half of the same report"
    assert "Kiasmos - Blurred.flac" not in out, "the run's own staged file is not a leftover"


def test_the_files_report_says_so_when_there_is_nothing_to_report(tmp_path, capsys, monkeypatch):
    config_path = make_paths_config(tmp_path)
    seed(config_path, [SETTLED])
    monkeypatch.setattr(library, "read_database", lambda: ([], []))

    assert main(["--config", str(config_path), "status", "--files"]) == 0
    assert "nothing left behind" in capsys.readouterr().out


def test_reconcile_from_the_command_line_rebuilds_a_record(tmp_path, capsys):
    """The one stage `main` reaches whose summary is not a `process.Summary`: it has no failure list, and a
    shared report tail that assumes one breaks exactly here."""
    config_path = make_paths_config(tmp_path)
    job = seed(config_path, [SETTLED])
    lane = tmp_path / "lossless"
    lane.mkdir(parents=True, exist_ok=True)
    placed = aiff(lane / "Kiasmos - Blurred.aiff")
    records = job.records()
    records[0].status = state.DOWNLOADED
    records[0].local_path = str(tmp_path / "staging" / "whatever.flac")
    job.write_records(records)
    job.append_event("downloaded", idx=1, path=records[0].local_path, peer="vinyl_only")

    assert main(["--config", str(config_path), "reconcile"]) == 0

    out = capsys.readouterr().out
    assert "rebuilt from their files" in out
    record = job.records()[0]
    assert record.local_path == str(placed), "the record follows the file"
    assert record.status == state.NORMALIZED


def test_accepting_carries_the_record_on_to_process(tmp_path, capsys, monkeypatch):
    """The one review decision that needs the network, driven through the stand-in child the way
    `test_acquire` drives the pass."""
    config_path = make_paths_config(tmp_path)
    job = seed(config_path, [WAITING])
    landed = tmp_path / "staging" / "Ntogn - .aiff"
    landed.parent.mkdir()
    landed.write_bytes(b"the file, there when we look")

    monkeypatch.setattr(cli_module.slsk, "Daemon",
                        lambda config: Direct(results=[],
                                              download=f"downloading:transferring:90000:{landed}"))

    assert main(["--config", str(config_path), "review", "--accept", "2"]) == 0

    out = capsys.readouterr().out
    record = job.records()[0]
    assert record.decision == state.ACCEPTED
    assert record.status == state.DOWNLOADED
    assert record.local_path == str(landed)
    assert "accepted" in out
    assert "music-agent process" in out, "the next command is the useful thing to say"


def test_run_does_every_stage_in_order_and_asks_nothing(tmp_path, capsys, monkeypatch):
    """2026-10-14: one command from a tracklist to both collections.

    The stages are pinned to the run by id rather than by "the newest", which is what the stages themselves
    have to fall back on — the wrong run is how a batch of decisions once landed on an older one.
    """
    config_path = make_paths_config(tmp_path)
    tracklist = tmp_path / "list.txt"
    tracklist.write_text("Kiasmos - Blurred\nNtogn - Ame No Hi\n", encoding="utf-8")

    happened: list[str] = []
    seen: list[str] = []
    # Two passes that bring a file in and then one that does not: the loop ends on the first pass that finds
    # nothing, which is the network's answer rather than a count of two. `retry` is set after the first pass.
    rations = [acquire.Summary(downloaded=[1]), acquire.Summary(downloaded=[2]), acquire.Summary()]

    def pass_off(config, job, *, retry, attempt=1):
        happened.append(f"acquire:{int(retry)}")
        seen.append(job.id)
        return rations[min(len(happened) - 1, len(rations) - 1)]

    def stage(name):
        def run(config, args):
            happened.append(name)
            seen.append(args.job)
            return 0
        return run

    monkeypatch.setattr(pipeline_passes, "one_pass", pass_off)
    monkeypatch.setattr(cli_module, "_process", stage("process"))
    monkeypatch.setattr(cli_module, "_import", stage("import"))
    # The closing line names what is installed here, and the tool is not on every machine's PATH.
    monkeypatch.setattr(exporting.REGISTRY["rekordbox"], "available", lambda config: True)
    monkeypatch.setattr(exporting.REGISTRY["traktor"], "available", lambda config: True)
    # Lists, not tuples: the run passes on a slice of what `find` returned, and it must not care.
    monkeypatch.setattr(cli_module.sweep, "find", lambda config, **kwargs: sweep.Leftovers([], []))

    # Called the way `main` calls it without `--config`: the namespace it gets has no `config` attribute at
    # all, and every stage below takes the config as an argument of its own.
    args = Namespace(job=None, tracks=str(tracklist), name=None, target=None, without=None, passes=6)
    assert cli_module._run(config_module.load(config_path), args) == 0

    out = capsys.readouterr().out
    # Passes while they keep bringing files in, then process, then import. The sweep is the last stage and
    # writes nothing here.
    assert happened == ["acquire:0", "acquire:1", "acquire:1", "process", "import"], happened
    assert seen[0] == seen[-1], "every stage worked on the one run the tracklist started"
    assert "── run ·" in out, "the run says what it is doing before it starts"
    assert "── sweep" in out, "and each stage of its own says so"
    assert "is exported to rekordbox, traktor" in out


def test_run_stops_at_the_stage_that_failed(tmp_path, capsys, monkeypatch):
    """A stage that fails stops the run where it is: the later stages would write against a run that is not
    ready for them."""
    config_path = make_paths_config(tmp_path)
    tracklist = tmp_path / "list.txt"
    tracklist.write_text("Kiasmos - Blurred\n", encoding="utf-8")

    monkeypatch.setattr(pipeline_passes, "one_pass",
                        lambda config, job, *, retry, attempt=1: acquire.Summary())
    monkeypatch.setattr(cli_module, "_process", lambda config, args: 1)
    monkeypatch.setattr(cli_module, "_import",
                        lambda config, args: pytest.fail("import ran after process failed"))

    assert main(["--config", str(config_path), "run", "--tracks", str(tracklist)]) == 1
    assert "stopped at process" in capsys.readouterr().err


def test_run_places_what_arrived_when_a_pass_dies(tmp_path, capsys, monkeypatch):
    """Every file a pass brings in is written to the run as it goes, so a pass that dies under it does not
    take them with it. Ending the run where the pass ended is how eighteen downloaded files sat in staging
    with nothing pointing at them, and every one of them had been paid for."""
    config_path = make_paths_config(tmp_path)
    tracklist = tmp_path / "list.txt"
    tracklist.write_text("Kiasmos - Blurred\n", encoding="utf-8")

    happened: list[str] = []

    def dying_pass(config, job, *, retry, attempt=1):
        happened.append("acquire")
        raise acquire.ServerStuck("the child had stopped answering")

    def stage(name):
        def run(config, args):
            happened.append(name)
            return 0
        return run

    monkeypatch.setattr(pipeline_passes, "one_pass", dying_pass)
    monkeypatch.setattr(cli_module, "_process", stage("process"))
    monkeypatch.setattr(cli_module, "_import", stage("import"))
    monkeypatch.setattr(cli_module.sweep, "find", lambda config, **kwargs: sweep.Leftovers([], []))

    args = Namespace(job=None, tracks=str(tracklist), name=None, target=None, without=None, passes=6)

    assert cli_module._run(config_module.load(config_path), args) == 1
    assert happened == ["acquire", "process", "import"], happened
    assert "stopped early" in capsys.readouterr().err, "and says the passes failed without pretending"


def test_a_playlist_url_starts_the_run_a_file_would_have(tmp_path, monkeypatch):
    """2026-10-13: a playlist url is passed the same way a file is. So `--tracks` takes both, and what a
    file's stem gave the run a playlist's own name gives it."""
    config = config_module.load(make_paths_config(tmp_path))
    monkeypatch.setattr(spotify, "playlist",
                        lambda source, timeout=None: playlists.Playlist(
                            name="Rock Classics",
                            lines=("Kiasmos - Blurred", "Ntogn - Ame No Hi (Original Mix)")))

    job = cli_module._start(config, Namespace(
        tracks="https://open.spotify.com/playlist/37i9dQZF1DWXRqgorJj26U?si=12ab", name=None))

    assert job.id.endswith("-rock-classics")
    assert [(record.artist, record.title, record.mix) for record in job.records()] == [
        ("Kiasmos", "Blurred", ""), ("Ntogn", "Ame No Hi", "Original Mix")]


def test_a_deezer_share_link_starts_the_run_a_spotify_url_would_have(tmp_path, monkeypatch):
    """The second source is read by the same command, and reaches a run the same way. A share link is what a
    phone hands over, and it carries no id at all — the reader is the one that resolves it."""
    config = config_module.load(make_paths_config(tmp_path))
    monkeypatch.setattr(deezer, "playlist",
                        lambda source, timeout=None: playlists.Playlist(
                            name="01", lines=("Massive Attack - Teardrop",)))

    job = cli_module._start(config, Namespace(
        tracks="https://link.deezer.com/s/34NKfa1yXrklFXuYlrljx", name=None))

    assert job.id.endswith("-01")
    assert [(record.artist, record.title) for record in job.records()] == [
        ("Massive Attack", "Teardrop")]


def test_a_youtube_playlist_url_starts_the_run_a_spotify_url_would_have(tmp_path, monkeypatch):
    """The third source reaches a run the same way, whichever of the two link forms it is given: the list id
    is what a run reads, and it is the same in both."""
    config = config_module.load(make_paths_config(tmp_path))
    monkeypatch.setattr(youtube, "playlist",
                        lambda source, timeout=None: playlists.Playlist(
                            name="Couscoussière", lines=("Tangerine Dream - Stratosfear",)))

    job = cli_module._start(config, Namespace(
        tracks="https://music.youtube.com/playlist?list=PLX4mtKna7vU975Z3p7wfL7xhZxGNuCvdt",
        name=None))

    assert "couscoussi" in job.id
    assert [(record.artist, record.title) for record in job.records()] == [
        ("Tangerine Dream", "Stratosfear")]


def test_a_file_still_starts_its_run_the_way_it_always_did(tmp_path):
    """The path branch is the one that was there first, and a URL is not allowed to disturb it."""
    config = config_module.load(make_paths_config(tmp_path))
    tracklist = tmp_path / "Kiasmos - Blurred.txt"
    tracklist.write_text("Kiasmos - Blurred\n", encoding="utf-8")

    job = cli_module._start(config, Namespace(tracks=str(tracklist), name=None))

    assert job.id.endswith("-kiasmos-blurred")
    assert [(record.artist, record.title) for record in job.records()] == [("Kiasmos", "Blurred")]


def test_a_playlist_that_cannot_be_read_starts_nothing(tmp_path, monkeypatch, capsys):
    """A refused playlist has to arrive as what Spotify said, and it must not leave a run behind."""
    config = config_module.load(make_paths_config(tmp_path))

    def refuse(source, timeout=None):
        raise playlists.PlaylistError("Spotify answered 400 for /api/token: Unauthorized request")

    monkeypatch.setattr(spotify, "playlist", refuse)

    assert cli_module._start(config, Namespace(
        tracks="https://open.spotify.com/playlist/37i9dQZF1DWXRqgorJj26U", name=None)) is None
    assert "400" in capsys.readouterr().err
    assert not list((tmp_path / "state").glob("*")), "nothing is started for a playlist nobody could read"


def test_a_tracklist_that_cannot_be_read_says_so(tmp_path, capsys):
    """A path with a typo in it is the likeliest way this command is ever wrong, and it has to read like the
    playlist refusal beside it rather than like a traceback."""
    config = config_module.load(make_paths_config(tmp_path))

    assert cli_module._start(config, Namespace(tracks=str(tmp_path / "nope.txt"), name=None)) is None
    assert f"cannot read {tmp_path / 'nope.txt'}" in capsys.readouterr().err


class NoReference:
    """A lookup that finds nothing, so the pass stays off the network and settles on its search alone."""

    def find(self, query: str, limit: int = 25) -> list:
        return []


def test_a_run_is_one_pass_unless_more_are_asked_for(tmp_path, monkeypatch, capsys):
    """A later pass meets the same peers again, and the ones that answered with nothing an hour ago answer
    with nothing now. A run asks once; `--passes N` is how a caller asks for a second look."""
    config_path = make_paths_config(tmp_path)
    tracklist = tmp_path / "list.txt"
    tracklist.write_text("Kiasmos - Blurred\n", encoding="utf-8")
    passes: list[bool] = []

    def one_pass(config, job, *, retry, attempt=1):
        passes.append(retry)
        return acquire.Summary()

    monkeypatch.setattr(pipeline_passes, "one_pass", one_pass)
    monkeypatch.setattr(cli_module, "_process", lambda config, args: 0)
    monkeypatch.setattr(cli_module, "_import", lambda config, args: 0)
    monkeypatch.setattr(cli_module.sweep, "find", lambda config, **kwargs: sweep.Leftovers([], []))
    monkeypatch.setattr(cli_module.sweep, "clear", lambda leftovers, log=print: 0)
    monkeypatch.setattr(cli_module, "_tidy", lambda config, args: None)
    monkeypatch.setattr(cli_module, "_queue", lambda job: None)

    assert main(["run", "--tracks", str(tracklist), "--config", str(config_path)]) == 0
    assert passes == [False], "one pass, and it is not a retry"


def test_a_tracklist_on_the_command_line_runs_the_pass_on_the_run_it_started(tmp_path, capsys, monkeypatch):
    """The `--tracks` branch started its run and then used a `job` it never kept, so the documented way to
    hand this command a tracklist raised UnboundLocalError every time. The pass has to run on the run that
    was just started, and `_start` on its own cannot catch that: it returns the job correctly."""
    config_path = make_paths_config(tmp_path)
    tracklist = tmp_path / "Kiasmos - Blurred.txt"
    tracklist.write_text("Kiasmos - Blurred\n", encoding="utf-8")

    monkeypatch.setattr(pipeline_passes.reference, "lookup", lambda config, limit=25: NoReference())
    monkeypatch.setattr(cli_module.slsk, "Daemon", lambda config: Direct(results=[]))

    assert main(["--config", str(config_path), "acquire", "--tracks", str(tracklist)]) == 0

    out = capsys.readouterr().out
    assert "1 with nothing usable" in out, "the pass ran, and reported what it came to"
    job = state.newest(config_module.load(config_path))
    assert job.id.endswith("-kiasmos-blurred")
    assert job.records()[0].status == state.PENDING, "the pass reached the track, and found nothing to take"


def test_a_corrupt_peer_ledger_stops_the_pass_with_a_sentence(tmp_path, capsys, monkeypatch):
    """`peers.Unreadable` is a class of its own, so a truncated ledger was not in the pass's error tuple and
    ended the command in a traceback instead of the one line `peers` already prints."""
    config_path = make_paths_config(tmp_path)
    tracklist = tmp_path / "Kiasmos - Blurred.txt"
    tracklist.write_text("Kiasmos - Blurred\n", encoding="utf-8")
    (tmp_path / "peers.json").write_text("{not json", encoding="utf-8")

    monkeypatch.setattr(pipeline_passes.reference, "lookup", lambda config, limit=25: NoReference())
    monkeypatch.setattr(cli_module.slsk, "Daemon", lambda config: Direct(results=[]))
    monkeypatch.setattr(library, "open", lambda config: None)

    assert main(["--config", str(config_path), "acquire", "--tracks", str(tracklist)]) == 1

    err = capsys.readouterr().err
    assert "cannot read the peer ledger" in err
    assert "Traceback" not in err


def test_a_batch_of_accepts_carries_a_candidate_per_track():
    assert cli_module._picks("12") == [(12, None)], "one track keeps its bare index"
    assert cli_module._picks("4:1, 5:2,9") == [(4, 1), (5, 2), (9, None)]
    with pytest.raises(ArgumentTypeError, match="not IDX"):
        cli_module._picks("Ntogn")


def test_a_batch_of_skips_is_just_several_indexes():
    assert cli_module._indexes("2,17, 28") == [2, 17, 28]
    with pytest.raises(ArgumentTypeError, match="not a list"):
        cli_module._indexes("2,seventeen")


def test_peers_lists_the_ignored_and_lifts_one(tmp_path, capsys):
    """The list is only usable if it can be read and argued with: a peer that was having a bad week rather
    than selling access has to be askable again, and one still banned says how long is left."""
    from music_agent.peers import Ledger

    path = make_paths_config(tmp_path)
    path.write_text(path.read_text(encoding="utf-8")
                    + '[soulseek]\nmaxretry = 1\nbantime_days = 30\n', encoding="utf-8")
    config = config_module.load(path)

    assert main(["--config", str(path), "peers"]) == 0
    assert "no peer has failed" in capsys.readouterr().out

    Ledger.at(config).offence("junk", "nothing arrived")
    assert main(["--config", str(path), "peers"]) == 0
    out = capsys.readouterr().out
    assert "junk" in out and "1/1" in out and "ignored, 29 days left" in out, out

    assert main(["--config", str(path), "peers", "--unban", "junk"]) == 0
    assert "junk forgotten" in capsys.readouterr().out
    assert Ledger.at(config).peers() == [], "forgotten means the failures go with the ban"

    assert main(["--config", str(path), "peers", "--unban", "nobody"]) == 0
    assert "not on the ledger" in capsys.readouterr().out


@pytest.mark.parametrize("redirect_output", [False, True])
def test_a_pass_points_the_daemon_at_staging_and_shares_both_lanes(
    tmp_path, monkeypatch, capsys, redirect_output
):
    """The daemon owns the files and the shares, so the pass sets both before it asks anything: staging where
    this run's downloads land, and the two lanes peers can browse. A daemon with no shared files reads as a
    leecher, and peers queue or ban it."""
    config = config_module.load(make_paths_config(tmp_path))
    job = state.create(config, "run")
    daemon = Direct(results=[], shared_files=0)

    monkeypatch.setattr(cli_module.slsk, "Daemon", lambda config: daemon)
    monkeypatch.setattr(library, "open", lambda config: None)
    monkeypatch.setattr(acquire, "run", lambda *a, **k: acquire.Summary())

    stream = StringIO() if redirect_output else None
    pipeline_passes.one_pass(config, job, retry=False, stream=stream)

    assert daemon.directory == str(config.staging)
    assert daemon.shares == [str(config.lossless), str(config.lossy)]
    output = capsys.readouterr()
    assert "no shared files" in output.err
    if redirect_output:
        assert output.out == ""


@pytest.mark.parametrize(("status", "failed", "unverified", "only", "code"),
                         [(state.IMPORTED, 0, 0, [], 0), (state.TAGGED, 0, 0, [], 1),
                          (state.IMPORTED, 1, 0, [], 1), (state.IMPORTED, 0, 1, [], 1),
                          (state.TAGGED, 0, 0, ["--target", "traktor"], 0)])
def test_an_import_that_reaches_nothing_succeeds_only_when_every_receipt_holds(
        tmp_path, monkeypatch, status, failed, unverified, only, code):
    config_path = make_config(tmp_path)
    seed(config_path, [state.Record(idx=1, artist="Kiasmos", title="Blurred", status=status)])
    summary = exporting.Summary(ran=False, failed=failed)
    refreshed = []
    monkeypatch.setattr(exporting, "run", lambda config, job, **kwargs: [summary])
    monkeypatch.setattr(cli_module, "_refresh_import_receipts",
                        lambda config, job, targets: refreshed.extend(targets) or unverified)
    assert main(["--config", str(config_path), "import", *only]) == code
    assert refreshed, "a run nothing reached still verifies every target's receipt"


def test_admit_prints_the_job_as_one_json_line(tmp_path, monkeypatch, capsys):
    config_path = make_config(tmp_path)
    job = state.create(config_module.load(config_path), "run")
    monkeypatch.setattr("music_agent.spotify_source.admit", lambda config, source: job)

    assert main(["--config", str(config_path), "spotify", "admit", "37i9dQZF1DWXRqgorJj26U"]) == 0

    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1
    assert json.loads(out) == {"job_id": job.id, "finished": False, "searched": False}


def test_admit_failure_is_named_on_stderr_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    config_path = make_config(tmp_path)

    def refuse(config, source):
        raise ValueError("Spotify playlist has no supported tracks to admit.")

    monkeypatch.setattr("music_agent.spotify_source.admit", refuse)

    assert main(["--config", str(config_path), "spotify", "admit", "37i9dQZF1DWXRqgorJj26U"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no supported tracks" in captured.err

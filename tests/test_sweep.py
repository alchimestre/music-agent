"""Staging's own leftovers: an interrupted transfer, and a file no record points at."""

from __future__ import annotations

from pathlib import Path

from music_agent import config as config_module
from music_agent import passes, state, sweep


def make_config(tmp_path: Path) -> config_module.Config:
    path = tmp_path / "config.toml"
    path.write_text(
        f'[paths]\nstaging = "{tmp_path}/staging"\nstate = "{tmp_path}/state"\n',
        encoding="utf-8",
    )
    (tmp_path / "staging").mkdir()
    return config_module.load(path)


def test_an_interrupted_transfer_and_a_loose_file_are_both_found(tmp_path):
    config = make_config(tmp_path)
    part = config.staging / "Kiasmos - Blurred.flac.part"
    part.write_bytes(b"")
    loose = config.staging / "Orphan - Thing.aiff"
    loose.write_bytes(b"audio")

    leftovers = sweep.find(config)

    assert leftovers.partial == (part,)
    assert leftovers.loose == (loose,)


def test_a_file_a_record_still_points_at_is_left_alone(tmp_path):
    """That file is a track a pass still owes, whatever its status is."""
    config = make_config(tmp_path)
    owed = config.staging / "Kiasmos - Blurred.flac"
    owed.write_bytes(b"audio")
    job = state.create(config, "test")
    job.write_records([state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(owed),
                                    status=state.RETRY_LATER)])

    assert sweep.find(config).all == ()


def test_the_finders_own_dotfiles_are_not_the_pipelines_debris(tmp_path):
    config = make_config(tmp_path)
    (config.staging / ".DS_Store").write_bytes(b"junk")

    assert sweep.find(config).all == ()


def test_clearing_removes_them_and_nothing_else(tmp_path):
    config = make_config(tmp_path)
    part = config.staging / "Kiasmos - Blurred.flac.part"
    part.write_bytes(b"")
    owed = config.staging / "Owed - Track.flac"
    owed.write_bytes(b"audio")
    job = state.create(config, "test")
    job.write_records([state.Record(idx=1, artist="Owed", title="Track", local_path=str(owed),
                                    status=state.PENDING)])

    removed = sweep.clear(sweep.find(config), log=lambda *_: None)

    assert removed == 1
    assert not part.exists()
    assert owed.is_file(), "a file a record names is not debris"


def test_an_empty_staging_has_nothing_to_report(tmp_path):
    config = make_config(tmp_path)

    assert sweep.find(config).all == ()
    assert "unaccounted" in sweep.find(config).report()


def test_a_run_clears_what_its_own_transfers_left_and_reports_the_rest(tmp_path):
    config = make_config(tmp_path)
    placed = tmp_path / "lane" / "Kiasmos - Blurred.aiff"
    placed.parent.mkdir()
    placed.write_bytes(b"audio")
    superseded = config.staging / "Kiasmos - Blurred.flac"
    partial = config.staging / "Kiasmos - Swept.flac.part"
    running = config.staging / "Kiasmos - Running.flac.part"
    unplaced = config.staging / "Kiasmos - Held.flac"
    orphan = config.staging / "Andi Otto - Six.aif"
    for path in (superseded, partial, running, unplaced, orphan):
        path.write_bytes(b"audio")
    job = state.create(config, "test")
    job.write_records([
        state.Record(idx=1, artist="Kiasmos", title="Blurred", local_path=str(placed), status=state.TAGGED),
        state.Record(idx=2, artist="Kiasmos", title="Swept", status=state.RETRY_LATER),
        state.Record(idx=3, artist="Kiasmos", title="Held", status=state.RETRY_LATER),
    ])
    for idx, landed in ((1, superseded), (2, config.staging / "Kiasmos - Swept.flac"), (3, unplaced),
                        (3, config.staging / "Kiasmos - Running.flac")):
        job.append_event(state.TRANSFER_STARTED_EVENT, idx=idx, peer="peer", remote_file=landed.name,
                         local_path=str(landed))
    job.append_event(state.TRANSFER_CANCELLED_EVENT, peer="peer", remote_file="Kiasmos - Swept.flac")
    lines: list[str] = []

    removed = passes.clear_staging(config, job, log=lines.append)

    assert removed == 2
    assert not superseded.exists(), "a copy superseded by a placed track is this run's to remove"
    assert not partial.exists(), "a partial of a transfer the daemon confirmed cancelled is dead"
    assert running.is_file(), "a partial whose cancel was never confirmed may still be written to"
    assert unplaced.is_file(), "a track not placed yet keeps its download"
    assert orphan.is_file(), "a file no transfer of this run accounts for is reported, not removed"
    assert any(str(orphan) in line for line in lines)

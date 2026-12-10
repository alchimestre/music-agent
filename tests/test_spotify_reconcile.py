from dataclasses import replace
from types import SimpleNamespace


import pytest

from music_agent import deliveries, receipts, spotify_reconcile, state
from music_agent.config import DEFAULTS

PLAYLIST = {
    'id': 'ABCDEFGHIJKLMNOPQRSTUV',
    'name': 'Source',
    'uri': 'spotify:playlist:ABCDEFGHIJKLMNOPQRSTUV',
}
A = 'spotify:track:AAAAAAAAAAAAAAAAAAAAAA'
B = 'spotify:track:BBBBBBBBBBBBBBBBBBBBBB'
EXTRA = 'spotify:track:CCCCCCCCCCCCCCCCCCCCCC'


@pytest.fixture
def setup_reconcile(tmp_path, monkeypatch):
    config = SimpleNamespace(state_root=tmp_path / 'state', export_targets=('rekordbox', 'traktor'))
    job = state.create(config, 'cleanup')
    snapshot = {
        **PLAYLIST,
        'tracks': [{'uri': A}, {'uri': A}, {'uri': B}],
        'entries': [
            {'idx': 1, 'position': 0, 'uri': A},
            {'idx': 2, 'position': 1, 'uri': A},
            {'idx': 3, 'position': 2, 'uri': B},
        ],
    }
    monkeypatch.setattr('music_agent.spotify_source.snapshot', lambda _: snapshot)
    records = [
        {'idx': idx, 'uri': uri, 'position': position, 'delivered': True,
         'deliveries': {'rekordbox': {'status': 'success'}, 'traktor': {'status': 'success'}}}
        for idx, uri, position in [(1, A, 0), (2, A, 1), (3, B, 2)]
    ]


    class Remote:
        tracks = [A, A, B, EXTRA]
        writes = 0
        fail_before_write = False
        fail_after_write = False
        add_during_write = False

        @classmethod
        def command(cls, arguments):
            if arguments[:2] == ['playlist', 'info']:
                return {**PLAYLIST, 'total_tracks': len(cls.tracks)}
            if arguments[:2] == ['playlist', 'tracks']:
                return {'items': [{'uri': uri} for uri in cls.tracks], 'total': len(cls.tracks)}
            if arguments[:2] == ['playlist', 'remove']:
                return cls.remove_tracks(arguments[2], arguments[3:])
            raise AssertionError(f'Unexpected account command: {arguments}')

        @classmethod
        def remove_tracks(cls, _playlist, uris):
            cls.writes += 1
            if cls.fail_before_write:
                raise TimeoutError('request timed out before server mutation')
            cls.tracks = [uri for uri in cls.tracks if uri not in set(uris)]
            if cls.add_during_write:
                cls.tracks.append('spotify:track:DDDDDDDDDDDDDDDDDDDDDD')
            if cls.fail_after_write:
                raise TimeoutError('response lost after server mutation')

    monkeypatch.setattr('music_agent.spotify_account._command', Remote.command)
    receipt = {'records': records, 'acquired': [1, 2, 3]}
    monkeypatch.setattr('music_agent.receipts.build', lambda *_args, **_kwargs: receipt)
    Remote.receipt = receipt
    return config, job, snapshot, records, Remote


def test_preview_requires_verified_occurrences_and_never_writes(setup_reconcile):
    config, job, _, _, remote = setup_reconcile

    report = spotify_reconcile.reconcile(config, job)

    assert report['scope'] == 'acquired'
    assert report['eligible_occurrences'] and len(report['eligible_occurrences']) == 3
    assert report['removed'] == 0
    assert report['remaining'] == [A, A, B, EXTRA]
    assert remote.writes == 0


def test_apply_removes_only_verified_members_and_preserves_unrelated_tracks(setup_reconcile):
    config, job, _, _, remote = setup_reconcile

    report = spotify_reconcile.reconcile(config, job, apply=True)

    assert report['removed'] == 3
    assert report['remaining'] == [EXTRA]
    assert remote.writes == 1
    assert [event['event'] for event in job.events() if event['event'].startswith('spotify_remove')] == [
        'spotify_remove_intent', 'spotify_remove_result'
    ]


def test_unverified_duplicate_stays_while_independent_delivered_uri_is_removed(setup_reconcile):
    config, job, _, records, remote = setup_reconcile
    records[1]['deliveries']['traktor']['status'] = 'failed'

    report = spotify_reconcile.reconcile(config, job, apply=True)

    assert remote.tracks == [A, A, EXTRA]
    assert remote.writes == 1
    assert report['eligible_uris'] == [B]
    assert report['removed'] == 1


def test_changed_occurrence_count_blocks_instead_of_dropping_duplicate(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    remote.tracks = [A, B, EXTRA]

    report = spotify_reconcile.reconcile(config, job, apply=True)

    assert remote.tracks == [A, B, EXTRA]
    assert remote.writes == 0
    assert report['blocker']


def test_unknown_write_is_reconciled_without_repeating(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    remote.fail_after_write = True

    first = spotify_reconcile.reconcile(config, job, apply=True)
    remote.fail_after_write = False
    second = spotify_reconcile.reconcile(config, job, apply=True)

    assert first['removed'] == 3
    assert second['removed'] == 0
    assert remote.tracks == [EXTRA]
    assert remote.writes == 1
    assert second['remaining'] == [EXTRA]


def test_receipt_membership_must_match_saved_occurrences(setup_reconcile):
    config, job, _, records, remote = setup_reconcile
    records.pop(1)

    report = spotify_reconcile.reconcile(config, job, apply=True)

    assert remote.writes == 0
    assert remote.tracks == [A, A, B, EXTRA]
    assert report['eligible_uris'] == []

def test_unknown_write_without_visible_removal_is_not_retried(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    remote.fail_before_write = True

    first = spotify_reconcile.reconcile(config, job, apply=True)
    remote.fail_before_write = False
    second = spotify_reconcile.reconcile(config, job, apply=True)

    assert first['blocker']
    assert second['blocker']
    assert remote.tracks == [A, A, B, EXTRA]
    assert remote.writes == 1


def test_later_unrelated_addition_is_preserved_and_verified(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    remote.add_during_write = True

    report = spotify_reconcile.reconcile(config, job, apply=True)

    assert report['removed'] == 3
    assert report['remaining'] == [EXTRA, 'spotify:track:DDDDDDDDDDDDDDDDDDDDDD']

def test_reappeared_same_uri_is_not_removed_again(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    spotify_reconcile.reconcile(config, job, apply=True)
    remote.tracks.append(A)

    report = spotify_reconcile.reconcile(config, job, apply=True)

    assert report['blocker']
    assert remote.tracks == [EXTRA, A]
    assert remote.writes == 1


def test_later_delivery_removes_remaining_uri_without_repeating_prior_removal(setup_reconcile):
    config, job, _, records, remote = setup_reconcile
    records[1]['deliveries']['traktor']['status'] = 'failed'
    first = spotify_reconcile.reconcile(config, job, apply=True)
    records[1]['deliveries']['traktor']['status'] = 'success'

    second = spotify_reconcile.reconcile(config, job, apply=True)
    remote.tracks.append(B)
    third = spotify_reconcile.reconcile(config, job, apply=True)

    assert first['removed'] == 1
    assert second['removed'] == 2
    assert third['blocker']
    assert remote.tracks == [EXTRA, B]
    assert remote.writes == 2
def test_acquired_scope_removes_22_tracks_and_leaves_one_held_track(setup_reconcile, monkeypatch):
    config, job, snapshot, _, remote = setup_reconcile
    tracks = [f'spotify:track:{index:022d}' for index in range(1, 24)]
    snapshot['tracks'] = [{'uri': uri} for uri in tracks]
    snapshot['entries'] = [
        {'idx': idx, 'position': idx - 1, 'uri': uri}
        for idx, uri in enumerate(tracks, 1)
    ]
    remote.tracks = tracks + [EXTRA]
    remote.receipt['records'] = [
        {'idx': idx, 'uri': uri, 'position': idx - 1, 'delivered': True,
         'deliveries': {'rekordbox': {'status': 'success'}, 'traktor': {'status': 'success'}}}
        for idx, uri in enumerate(tracks, 1)
    ]
    remote.receipt['acquired'] = list(range(1, 23))
    monkeypatch.setattr('music_agent.spotify_source.snapshot', lambda _: snapshot)

    report = spotify_reconcile.reconcile(config, job, apply=True, scope='acquired')

    assert report['scope'] == 'acquired'
    assert report['removed'] == 22
    assert report['counts'] == {
        'eligible_uris': 22, 'eligible_occurrences': 22, 'removed': 22, 'skipped_held': 1
    }
    assert report['skipped_held'] == 1
    assert remote.tracks == [tracks[-1], EXTRA]


def test_acquired_scope_never_removes_duplicate_uri_with_mixed_provenance(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    remote.receipt['acquired'] = [1, 3]

    report = spotify_reconcile.reconcile(config, job, apply=True, scope='acquired')

    assert remote.tracks == [A, A, EXTRA]
    assert report['eligible_uris'] == [B]
    assert report['skipped_held'] == 1
    assert report['removed'] == 1


def test_acquired_scope_ignores_stale_acquisition_receipt(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    remote.receipt['acquired'] = [999]

    report = spotify_reconcile.reconcile(config, job, apply=True, scope='acquired')

    assert remote.writes == 0
    assert remote.tracks == [A, A, B, EXTRA]
    assert report['eligible_uris'] == []
    assert report['blocker']


def test_reconcile_rejects_unknown_scope(setup_reconcile):
    config, job, _, _, remote = setup_reconcile

    with pytest.raises(ValueError, match='scope'):
        spotify_reconcile.reconcile(config, job, scope='held')

    assert remote.writes == 0


def test_acquired_retry_does_not_recover_unknown_delivered_scope_write(setup_reconcile):
    config, job, _, _, remote = setup_reconcile
    job.append_event(
        'spotify_remove_intent', intent='prior', playlist_id=PLAYLIST['id'],
        before=[A, A, B, EXTRA], uris=[A, B], occurrences=3, scope='delivered',
    )
    remote.tracks = [EXTRA]

    report = spotify_reconcile.reconcile(config, job, apply=True, scope='acquired')

    assert report['removed'] == 0
    assert report['blocker']
    assert remote.writes == 0
    assert remote.tracks == [EXTRA]
    assert [event['event'] for event in job.events() if event['event'].startswith('spotify_remove')] == [
        'spotify_remove_intent'
    ]


@pytest.mark.parametrize("duplicate_verified", [True, False])
def test_acquired_cleanup_follows_downloaded_work_without_skipping_delivery_checks(
    tmp_path, monkeypatch, duplicate_verified,
):
    config = replace(DEFAULTS, state_root=tmp_path / "state")
    audio = tmp_path / "acquired.flac"
    audio.write_bytes(b"audio")
    held_audio = tmp_path / "held.flac"
    held_audio.write_bytes(b"held")
    records = [
        state.Record(idx=idx, artist="Artist", title="Duplicate", status=state.TAGGED,
                     local_path=str(audio)) for idx in (1, 2)
    ]
    records.append(state.Record(idx=3, artist="Artist", title="Held", status=state.FOUND_IN_LIBRARY,
                                local_path=str(held_audio)))
    job = state.create(config, "duplicates", records=records)
    job.append_event("spotify_source", snapshot={
        **PLAYLIST, "tracks": [{"uri": uri} for uri in (A, A, B)],
        "entries": [{"idx": idx, "position": idx - 1, "uri": uri}
                    for idx, uri in enumerate((A, A, B), 1)],
    })
    job.append_event("downloaded", idx=job.execution().records()[0].idx, path=str(audio))
    verified = {idx: {target: {"status": "success"} for target in config.export_targets}
                for idx in (1, 2, 3)}
    if not duplicate_verified:
        verified[2]["traktor"]["status"] = "failed"
    monkeypatch.setattr(deliveries, "delivery_receipts", lambda *_args: verified)
    remote = SimpleNamespace(**PLAYLIST, tracks=[{"uri": uri} for uri in (A, A, B)])
    monkeypatch.setattr(spotify_reconcile.spotify_account, "read_playlist", lambda _: remote)
    monkeypatch.setattr(spotify_reconcile.spotify_account, "remove_tracks",
                        lambda _, uris: setattr(remote, "tracks",
                                                [row for row in remote.tracks if row["uri"] not in uris]))

    report = spotify_reconcile.reconcile(config, job, apply=True, scope="acquired")

    assert receipts.build(config, job)["acquired"] == [1, 2]
    assert report["removed"] == (2 if duplicate_verified else 0)
    assert report["remaining"] == ([B] if duplicate_verified else [A, A, B])


def test_a_preview_reads_the_playlist_without_taking_the_writer_lock(tmp_path, monkeypatch):
    """A preview writes nothing, so it must not lock the state directory for the length of a plan."""
    config = replace(DEFAULTS, state_root=tmp_path / "state")
    job = state.create(config, "preview")
    job.append_event("spotify_source", snapshot={
        **PLAYLIST, "tracks": [{"uri": A}], "entries": [{"idx": 1, "position": 0, "uri": A}],
    })
    monkeypatch.setattr(deliveries, "delivery_receipts", lambda *_args: {})
    remote = SimpleNamespace(**PLAYLIST, tracks=[{"uri": A}])
    monkeypatch.setattr(spotify_reconcile.spotify_account, "read_playlist", lambda _: remote)
    entered = []
    real = spotify_reconcile.store.writer_lock
    monkeypatch.setattr(spotify_reconcile.store, "writer_lock",
                        lambda *args, **kwargs: entered.append(args) or real(*args, **kwargs))

    report = spotify_reconcile.reconcile(config, job, scope="delivered")

    assert report["playlist"]["id"] == PLAYLIST["id"]
    assert entered == [], "a read-only preview took the exclusive writer lock"


def lane_config(config, tmp_path):
    return SimpleNamespace(state_root=config.state_root, export_targets=(),
                           lossless=tmp_path / 'lossless', lossy=tmp_path / 'lossy')


def test_no_export_targets_removes_tracks_placed_in_lanes(setup_reconcile, tmp_path):
    config, job, _, records, remote = setup_reconcile
    lanes = lane_config(config, tmp_path)
    lanes.lossless.mkdir()
    for record in records:
        path = lanes.lossless / f"{record['idx']}.aiff"
        path.touch()
        record.update(status=state.IMPORTED, local_path=str(path), delivered=False, deliveries={})

    report = spotify_reconcile.reconcile(lanes, job, apply=True)

    assert report['removed'] == 3
    assert remote.tracks == [EXTRA]


def test_no_export_targets_refuses_tracks_outside_lanes_or_missing(setup_reconcile, tmp_path):
    config, job, _, records, remote = setup_reconcile
    lanes = lane_config(config, tmp_path)
    lanes.lossless.mkdir()
    outside = tmp_path / 'elsewhere' / '1.aiff'
    outside.parent.mkdir()
    outside.touch()
    placed = lanes.lossless / '3.aiff'
    placed.touch()
    paths = {1: outside, 2: lanes.lossless / '2.aiff', 3: placed}
    for record in records:
        record.update(status=state.IMPORTED, local_path=str(paths[record['idx']]), delivered=False, deliveries={})

    report = spotify_reconcile.reconcile(lanes, job, apply=True)

    assert report['eligible_uris'] == [B]
    assert report['removed'] == 1
    assert remote.tracks == [A, A, EXTRA]

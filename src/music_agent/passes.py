"""Shared acquisition and processing pass helpers."""

from __future__ import annotations

import sys
from pathlib import Path

from . import acquire, exporting, library, peers, process, reference, slsk, sweep
from . import config as config_module
from . import state

ACQUIRE_ERRORS = (slsk.MissingCredential, slsk.PortBusy, slsk.DaemonError, acquire.ServerStuck,
                  library.Unreadable, peers.Unreadable, exporting.UnknownTarget)


def stage(name: str, detail: str = "", *, stream=None) -> None:
    """Report which stage is running."""
    print(f"\n── {name}" + (f" · {detail}" if detail else ""), file=stream)


def tools(config: config_module.Config, *, shelf: library.Library | None = None,
          warn=None) -> process.Tools:
    genres = library.genres(config) if shelf is None else shelf.genres()
    return process.Tools.for_collection(config, genres, warn=warn)


def one_pass(config: config_module.Config, job: state.Job, *, retry: bool,
             attempt: int = 1, log=print, stream=None, progress=None) -> acquire.Summary:
    """Run one acquisition pass against the shared lanes."""
    daemon = slsk.Daemon(config)
    # Reading the library after opening the socket can let upload events fill it and drop the connection.
    shelf = library.open(config)
    work = job.execution()
    lookup = reference.lookup(config)
    # Before the socket opens, for the same reason: the check waits on MusicBrainz, not the daemon.
    checked = acquire.check_collection(work, shelf, lookup, log=log)
    daemon.ensure()
    _ready(daemon, config)
    stage("acquire", f"{len(job.records())} tracks · pass {attempt}{' · retry' if retry else ''}",
          stream=stream)
    return acquire.run(config, work, daemon, lookup, library=shelf, checked=checked, retry=retry,
                       log=log, stream=stream, progress=progress)


def _ready(daemon: slsk.Daemon, config: config_module.Config) -> None:
    """Point the daemon at this pass: staging, the two shared lanes, and a session to search with."""
    config.staging.mkdir(parents=True, exist_ok=True)
    daemon.set_dir(config.staging)
    shared = daemon.share(slsk.share_paths(config))
    if int(shared.get("files") or 0) == 0:
        # A successful share command can still leave the account with no shared files.
        print("the daemon reports no shared files — peers read that as a leecher and may queue or ban",
              file=sys.stderr)


def clear_staging(config: config_module.Config, job: state.Job, *, log=print) -> int:
    """Remove what this job's own transfers left in staging; report everything else staging holds.

    A partial file goes once the daemon has confirmed cancelling its transfer, and a finished file no record
    names is a superseded copy, removed once its track is placed. Nothing else is touched.
    """
    started, cancelled = _transfers(job)
    leftovers = sweep.find(config)
    ours = [path for path in leftovers.all if _downloaded_by(path, started, cancelled)]
    others = sweep.Leftovers([path for path in leftovers.partial if path not in ours],
                             [path for path in leftovers.loose if path not in ours])
    if others.all:
        log("left in staging, no settled transfer of this run accounts for it — `music-agent sweep` "
            "decides:\n" + others.report())
    return sweep.clear(sweep.Leftovers((), ours), log=log)


def _transfers(job: state.Job) -> tuple[dict[Path, state.Record | None], set[Path]]:
    """Where each transfer the job started lands, with its track; and which of those it last cancelled."""
    records = {record.idx: record for record in job.records()}
    started: dict[Path, state.Record | None] = {}
    landing: dict[tuple[str, str], Path] = {}
    cancelled: set[Path] = set()
    for event in job.events():
        key = (str(event.get("peer")), str(event.get("remote_file")))
        if event.get("event") == state.TRANSFER_STARTED_EVENT and event.get("local_path"):
            path = Path(event["local_path"]).resolve()
            landing[key] = path
            started[path] = records.get(event.get("idx"))
            cancelled.discard(path)
        elif event.get("event") == state.TRANSFER_CANCELLED_EVENT and key in landing:
            cancelled.add(landing[key])
    return started, cancelled


def _downloaded_by(path: Path, started: dict[Path, state.Record | None], cancelled: set[Path]) -> bool:
    if path.name.endswith(sweep.PART):
        return Path(str(path).removesuffix(sweep.PART)).resolve() in cancelled
    record = started.get(path.resolve())
    return record is not None and record.status in state.FINISHED

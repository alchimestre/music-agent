"""The acquisition stage: a tracklist, through the reference, to files in staging.

Every outcome is settled by looking for the file, never by the status: the server drops a finished record
sixty seconds after completion, so a later poll answers `not_found` about a download that did succeed.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from enum import Enum
from itertools import islice
from pathlib import Path

from . import lanes, peers, progress as progress_bar, reference, rules, slsk, state, sweep
from .config import Config
from .lanes import Held
from .library import Library
from .parsing import fallback_query, search_queries
from .reference import Lookup
from .rules import Candidate
from .slsk import Daemon, DaemonError

# Offers kept from one search. The daemon answers with everything it collected, and a common title can put
# thousands in one line; the server has already sorted them, and the ladder only ever asks six peers.
MAX_RESULTS = 60

# Candidates attempted per track, per pass. Enough to work past a peer or two who never opens the
# connection, and no more: each one costs its own budget below.
MAX_CANDIDATES = 6

# Search calls in a row that timed out instead of answering. One costs a full deadline to learn nothing; a
# run of them is a daemon that has stopped talking, and the pass stops rather than spending twenty more.
STUCK_AFTER = 4

# A connection that never transferred a byte is rotated after this long. A peer either opens the connection
# quickly or it is not going to.
CONNECT_BUDGET = 12.0

# A peer that declared a queue is behaving normally rather than failing, so it gets a budget worth waiting
# for; a transfer that has started and stopped moving bytes is dead whatever the server says.
QUEUE_BUDGET = 45.0
STALL_BUDGET = 45.0

# One candidate may not own the pass. Every budget above is reset by a byte, so a peer that trickles never
# trips one: 0.107 MB/s sustained on a 99 MB file held a whole pass open for 764 of its 1,772 seconds, and
# the pool ends only when the last record does, so nothing else ran while it did. Past this ceiling the
# candidate is rotated like any other slow peer and the track is left to a later pass, which costs nothing
# that reaching the ceiling did not already cost: a file this slow was not arriving inside the pass.
TRANSFER_CEILING = 600.0

# A finished transfer whose file has not appeared is the `.part` rename, which is quick. Past this, the
# file is not coming.
FINISHED_GRACE = 5.0

# How often a transfer in flight is asked about. The server asks for thirty seconds between polls; that is
# its own conservatism, and asking costs it a dictionary read. The number matters twice: every budget above
# is decided *on a poll*, so this is the resolution they are kept to, and it is how long a file that has
# already landed goes unnoticed, holding its worker.
POLL_INTERVAL = 3.0

# Statuses after which the daemon will never change its mind.
_OVER = frozenset({"failed", "cancelled", "timed_out"})


class ServerStuck(RuntimeError):
    """The daemon stopped answering requests in a row or reported a displaced session.

    `lost_session` tells the two kinds apart for the caller that decides whether to try again. A daemon that
    stopped answering is worth restarting; a session the server took away is the account's, and a second
    daemon loses it the same way.
    """

    def __init__(self, message: str, *, lost_session: bool = False) -> None:
        super().__init__(message)
        self.lost_session = lost_session


class Move(Enum):
    """What to do with the candidate the daemon is holding."""

    WAIT = "wait"
    ROTATE = "rotate"       # give up on this candidate; another may be better
    DONE = "done"
    FAILED = "failed"
    INTERRUPTED = "interrupted"   # the caller stopped the pass; its end claims or cancels the transfer


@dataclass(frozen=True)
class Transfer:
    """What the daemon last said about a download."""

    status: str = ""
    received_bytes: int = 0
    total_bytes: int | None = None
    queue: int = 0
    local_path: str = ""
    message: str = ""


# A queue a peer can declare and still be believed. A real share's is in the tens; paid mirrors and promo
# pools report five and six figures so that every request sits in them forever.
ABSURD_QUEUE = 1000


def budget_for(transfer: Transfer) -> float:
    """How long a candidate the daemon still believes in may sit without a byte before it is let go.

    A transfer that has started and stopped moving is dead whatever the daemon says; a peer whose queue is a
    real queue is behaving normally and gets a budget worth waiting for; anything else is a connection that
    either opens quickly or never will.
    """
    if transfer.status == "completed":
        return FINISHED_GRACE
    if transfer.status in {"in_progress", "paused"}:
        return STALL_BUDGET
    if transfer.status == "queued":
        # A queued transfer is one the peer accepted and put in its queue, which is normal Soulseek. A
        # position in the five and six figures is a paid mirror holding every request it ever gets, and the
        # position is the evidence rather than the excuse.
        return CONNECT_BUDGET if transfer.queue >= ABSURD_QUEUE else QUEUE_BUDGET
    return CONNECT_BUDGET


def move(transfer: Transfer, *, on_disk: bool, stuck_for: float, elapsed: float = 0.0) -> Move:
    """What to do next, given seconds since `received_bytes` last increased.

    Before anything transfers, that is simply how long the download has been running. `elapsed` is how long
    the candidate has had altogether, which is the only thing that stops a peer trickling slowly enough to
    reset every other budget on the way.
    """
    if on_disk:
        return Move.DONE
    if transfer.status == "completed":
        # The daemon's own `.part` rename has not landed yet; the next poll settles it either way.
        return Move.WAIT if stuck_for <= FINISHED_GRACE else Move.FAILED
    if transfer.status in _OVER:
        return Move.FAILED
    if elapsed > TRANSFER_CEILING:
        return Move.ROTATE
    return Move.ROTATE if stuck_for > budget_for(transfer) else Move.WAIT


def offence(decision: Move, report: Transfer) -> str | None:
    """What the peer did wrong, or None when the ending was not the peer's to answer for.

    This distinction is why a peer is ignored at all. A budget we chose to stop at, a queue within reason
    that a peer declared, and a transfer we cancelled or the daemon forgot are not the peer's fault.
    A peer that has already sent bytes has shown it can send them. An offence is a peer that advertised
    a file without delivering any bytes.
    """
    if decision is Move.DONE:
        return None
    if report.received_bytes or report.status in {"cancelled", "completed", "missing"}:
        return None
    if decision is Move.FAILED:
        return report.status or "failed"
    if report.queue and report.queue < ABSURD_QUEUE:
        return None
    return "nothing arrived"


def transfer_of(download: dict) -> Transfer:
    """One `DownloadDto`, as far as the decision needs it.

    The daemon reports the state as a tagged union: only the in-progress and paused kinds carry byte counts,
    and only a queued one carries a position.
    """
    status = download.get("status") or {}
    total = status.get("total_bytes")
    return Transfer(
        status=str(status.get("state") or ""),
        received_bytes=int(status.get("bytes_downloaded") or 0),
        total_bytes=int(total) if total else None,
        queue=int(download.get("queue_position") or 0),
        local_path=slsk.local_path(download),
        message=str(status.get("reason") or ""),
    )


def candidate_of(item: dict) -> Candidate | None:
    """One search result, or None when it names no file we could ask for.

    For a lossless file the server reports its quality score in `bitrate` rather than a kbps rate; harmless,
    because the quality floor only reads that field for lossy files.
    """
    user = str(item.get("username") or "")
    path = str(item.get("filename") or "")
    if not user or not path:
        return None
    duration = item.get("duration_sec")
    return Candidate(
        user=user,
        path=path,
        duration=int(duration) if duration else None,
        bitrate=item.get("bitrate"),
        # Carried through from the search result rather than dropped: a peer that answered with no free slot
        # is a wait, not a failure, and the fact belongs to the candidate rather than to the moment.
        slots=bool(item.get("has_free_slots", True)),
        size_bytes=item.get("filesize"),
        speed=item.get("avg_speed"),
    )


def identifier(candidate: Candidate) -> str:
    """The id the server wants back: `{username}:{filename}`."""
    return f"{candidate.user}:{candidate.path}"


def in_a_lane(lanes: tuple[Path, Path], local_path: str) -> bool:
    """Whether the file already sits in a lane a placed download would land in, rather than in staging."""
    path = Path(local_path)
    return any(path.is_relative_to(lane) for lane in lanes)


class Outcome(Enum):
    """Where a track belongs in the pass's summary."""

    DECIDED = "decided"
    ALREADY_DOWNLOADED = "already_downloaded"
    ALREADY_HELD = "already_held"
    DOWNLOADED = "downloaded"
    IN_REVIEW = "in_review"
    NOTHING_USABLE = "nothing_usable"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


@dataclass
class Summary:
    """What a pass came to, by track."""

    downloaded: list[int] = field(default_factory=list)
    already_downloaded: list[int] = field(default_factory=list)
    already_held: list[int] = field(default_factory=list)
    decided: list[int] = field(default_factory=list)
    in_review: list[int] = field(default_factory=list)
    nothing_usable: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    interrupted: list[int] = field(default_factory=list)  # the caller stopped; the transfer resumes later
    unsearched: list[int] = field(default_factory=list)   # the network stopped answering
    dropped: list[int] = field(default_factory=list)      # every candidate refused, nothing left to try
    # The peers this pass put on the ignore list, by name: a run that silences three mirrors should say so.
    ignored: set[str] = field(default_factory=set)

    def add(self, record: state.Record, outcome: Outcome) -> None:
        """File a track under the list its outcome names."""
        getattr(self, outcome.value).append(record.idx)

    def report(self) -> str:
        parts = [
            f"{len(self.downloaded)} downloaded",
            f"{len(self.in_review)} need a decision",
            f"{len(self.nothing_usable)} with nothing usable",
        ]
        if self.already_held:
            parts.append(f"{len(self.already_held)} already in the library")
        if self.already_downloaded:
            parts.append(f"{len(self.already_downloaded)} already downloaded")
        if self.decided:
            parts.append(f"{len(self.decided)} already settled")
        if self.dropped:
            parts.append(f"{len(self.dropped)} dropped — every offer was refused")
        if self.ignored:
            parts.append(f"{len(self.ignored)} peers ignored — music-agent peers lists them")
        if self.failed:
            parts.append(f"{len(self.failed)} to retry")
        if self.interrupted:
            parts.append(f"{len(self.interrupted)} interrupted")
        if self.unsearched:
            parts.append(f"{len(self.unsearched)} not searched — the daemon had stopped answering")
        return " · ".join(parts)


# A search that comes back with nothing is not a failure. Once the findable tracks are taken, what is left to
# search is the rare ones, and their searches answer nothing one after another, so the tail of a tracklist and
# a dead network look the same from inside a pass. Counting those in a row was a stop signal once, and it ended
# passes over healthy networks. Only the daemon is evidence: no answer at all, or a session it reports lost.


@dataclass
class Watch:
    """Whether the daemon can still search, and the decision to stop asking.

    Both ways a pass stops are read from the daemon rather than inferred from empty answers. A run of calls
    that never answered is a daemon that has stopped talking; `daemon.status` records a session the server
    took away, and from inside a search that is indistinguishable from a rare track — every answer after it
    is an ordinary success with nothing in it. The event is what the loop watches: a thread that sees it
    stops starting work rather than spending a search to find out.
    """

    daemon: "slsk.Daemon | None" = None
    stuck_after: int = STUCK_AFTER
    # Timeouts a daemon that reports itself reconnecting may burn before they count. Each one costs a full
    # search timeout, so this is minutes of grace, not attempts.
    RECONNECTS: int = 8
    dead: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._fails = 0
        self._hung = 0
        self._lost = False
        self._reconnects = 0

    @property
    def session_lost(self) -> bool:
        return self._lost

    def answered(self) -> None:
        """One search that came back, whatever it held.

        An answer resets the run of timeouts, because the daemon is talking. What it held decides nothing:
        the count is the network's, and a live daemon answering with nothing is a rare track. The daemon's own
        status is asked here because a lost session is not visible in a search answer at all.
        """
        if self._lost:
            return
        lost = False
        if self.daemon is not None:
            try:
                lost = self.daemon.session_lost()
            except DaemonError:
                lost = False          # the timeout path stops the pass if the daemon has gone
        if lost:
            self._lost = True
            self.dead.set()
            return
        self.reset_timeouts()

    def reset_timeouts(self) -> None:
        with self._lock:
            self._fails = 0
            self._reconnects = 0

    def timed_out(self) -> None:
        """One search that never answered.

        A daemon that reports its server link down is reconnecting on its own, and a search that cannot be
        forwarded times out exactly like a dead network does. Those are not counted until the daemon has had
        `RECONNECTS` timeouts to come back, because four in a row were ending passes while the account was
        still logged in.
        """
        reconnecting = False
        if self.daemon is not None:
            try:
                reconnecting = self.daemon.disconnected()
            except (DaemonError, slsk.PortBusy, slsk.MissingCredential):
                reconnecting = False      # an unanswering daemon is not evidence either way
        with self._lock:
            if reconnecting:
                self._reconnects += 1
                if self._reconnects <= self.RECONNECTS:
                    return
            self._fails += 1
            if self.stuck_after and self._fails >= self.stuck_after and not self.dead.is_set():
                self._hung = self._fails
                self.dead.set()

    @property
    def hung(self) -> int:
        """How many calls in a row timed out, when that is what stopped the pass. Zero means it did not."""
        with self._lock:
            return self._hung


class Pacer:
    """Let searches start no more often than `interval` seconds apart.

    Nothing between this loop and the network keeps to the network's rate, and neither the daemon nor the
    server reports a search being ignored, so the pace is kept here. A gap between two searches rather than a cap
    on how many run at once, because the open searches are only a consequence of the rate.
    """

    def __init__(self, interval: float, *, clock=time.monotonic, sleep=time.sleep) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._earliest: float | None = None      # when the next search may start

    def wait(self) -> None:
        """Hold this call back until its search may start."""
        with self._lock:
            now = self._clock()
            start = now if self._earliest is None else max(now, self._earliest)
            self._earliest = start + self._interval
            delay = start - now
        if delay > 0:
            self._sleep(delay)


def search(daemon: Daemon, record: state.Record, *, later_pass: bool,
           pacer: Pacer | None = None, ledger: peers.Ledger | None = None) -> list[Candidate]:
    """Search until an untried, takeable offer appears; keep earlier offers for the queue."""
    request = record.request
    tried = set(record.tried)
    found: list[Candidate] = []
    queries = search_queries(record.artist, record.title)
    for query in queries:
        if pacer is not None:
            pacer.wait()
        offered = daemon.search(query, timeout=slsk.SEARCH_TIMEOUT)
        fallback = fallback_query(record.artist, record.title)
        if not offered and fallback is not None and fallback not in queries:
            queries.append(fallback)
        candidates = (candidate for candidate in map(candidate_of, offered) if candidate is not None)
        batch = list(islice(candidates, MAX_RESULTS))
        found.extend(batch)
        eligible = [
            candidate for candidate in batch
            if identifier(candidate) not in tried and (ledger is None or not ledger.ignores(candidate.user))
        ]
        takeable = rules.takeable(rules.Track(request=request, candidates=eligible))
        if later_pass and any(verdict.candidate.slots for verdict in takeable):
            return [candidate for candidate in found if candidate.slots]
        if takeable:
            break
    return found


def merge(record: state.Record, found: list[Candidate]) -> int:
    """Add what the search found to what the record already holds, without repeating anything."""
    known = {identifier(candidate) for candidate in record.candidates}
    added = 0
    for candidate in found:
        key = identifier(candidate)
        if key in known:
            continue
        known.add(key)
        record.candidates.append(candidate)
        added += 1
    return added


def await_transfer(
    daemon: Daemon,
    candidate: Candidate,
    *,
    log,
    sleep,
    clock,
    stop_event=None,
    on_progress=None,
    idx: int | None = None,
) -> tuple[Move, str, Transfer]:
    """Take one candidate as far as it goes. Returns how it ended, where the file is, and what the daemon
    last said about it — the last of those is what the peer's own failure is read from.

    A caller that stops the pass is not an error: the transfer is left to `settle_transfers` at the end of the
    pass, which claims it if it landed and cancels it otherwise.
    """
    payload = daemon.download(
        candidate.user,
        candidate.path,
        size=candidate.size_bytes or 0,
        metadata={
            "bitrate": candidate.bitrate,
            "length_seconds": candidate.duration,
            "peer_free_slots": 1 if candidate.slots else 0,
            "peer_upload_speed": candidate.speed,
        },
    )
    report = transfer_of(payload)
    local_path = report.local_path
    log(f"      asking {candidate.user} for {candidate.name}")
    key = (candidate.user, candidate.path)
    row = _progress_row(idx, candidate, report)
    if on_progress is not None:
        on_progress(row)
    if stop_event is not None and stop_event.is_set():
        return Move.INTERRUPTED, local_path, report

    last_bytes = report.received_bytes
    last_change = clock()
    started = last_change
    while True:
        if stop_event is not None and stop_event.is_set():
            return Move.INTERRUPTED, local_path, report
        stuck_for = clock() - last_change
        on_disk = bool(local_path) and Path(local_path).is_file()
        decision = move(report, on_disk=on_disk, stuck_for=stuck_for, elapsed=clock() - started)
        if decision is not Move.WAIT:
            if report.received_bytes < last_bytes:
                report = replace(report, received_bytes=last_bytes)
            return decision, local_path, report

        # The wait is what is left of the budget, never more than one poll: sleeping the interval regardless
        # would keep every budget to the poll's own grid — 36 s on a 10 s poll costs 40 — and would leave a
        # file that landed mid-interval unnoticed for the rest of it.
        budget = budget_for(report)
        sleep(max(0.0, min(POLL_INTERVAL, budget - stuck_for)))
        current = daemon.downloads().get(key)
        if current is None:
            # The daemon has forgotten the transfer and the file is not on disk: nothing is coming.
            return Move.FAILED, local_path, Transfer(status="missing", received_bytes=last_bytes,
                                                     local_path=local_path)
        report = transfer_of(current)
        local_path = report.local_path or local_path
        if on_progress is not None:
            on_progress(_progress_row(idx, candidate, report))
        if report.received_bytes > last_bytes:
            last_bytes = report.received_bytes
            last_change = clock()


def _progress_row(idx: int | None, candidate: Candidate, report: Transfer) -> dict:
    total = report.total_bytes
    return {
        "idx": idx,
        "peer": candidate.user,
        "remote_file": candidate.path,
        "local_path": report.local_path,
        "status": report.status,
        "received_bytes": report.received_bytes,
        "total_bytes": total,
        "progress": report.received_bytes / total if total else None,
        "queue_position": report.queue or None,
    }


def give_up(job: state.Job, daemon: Daemon, candidate: Candidate, log) -> None:
    """Stop the transfer: a slot it holds blocks the next candidate, and the daemon resumes every transfer
    still in its list on its next start, landing it in staging with no pass waiting for it. Only a cancel
    the daemon confirmed is written down, because that is what lets the run remove its `.part`."""
    try:
        daemon.cancel(candidate.user, candidate.path)
    except Exception as error:                  # a courtesy, never a reason to fail the track
        log(f"      could not cancel {candidate.user}: {error}")
        return
    job.append_event(state.TRANSFER_CANCELLED_EVENT, peer=candidate.user, remote_file=candidate.path)


def settle_transfers(job: state.Job, daemon: Daemon, *, log, cancel: bool) -> None:
    """Account for every transfer this job started that the daemon still lists.

    One that landed goes to its track while the track still waits for a file; with `cancel`, every one not
    landed is stopped. The daemon resumes each transfer nobody cancelled on its next start, so one a pass
    walked away from otherwise lands in staging days later with no record pointing at it.
    """
    started = [event for event in job.events() if event.get("event") == state.TRANSFER_STARTED_EVENT]
    if not started:
        return
    try:
        held = daemon.downloads()
    except DaemonError as error:
        log(f"could not list the daemon's transfers: {error}")
        return
    records = {record.idx: record for record in job.records()}
    claimed: list[state.Record] = []
    for event in started:
        key = (str(event.get("peer")), str(event.get("remote_file")))
        download = held.pop(key, None)
        record = records.get(event.get("idx"))
        staged = str(event.get("local_path") or "")
        if download is None:
            # The daemon drops a finished transfer after a minute; a file it left is still the download.
            if _landed_for(job, record, key, staged, log=log):
                claimed.append(record)
            continue
        report = transfer_of(download)
        landed = report.local_path if report.local_path and Path(report.local_path).is_file() else staged
        if report.status != "completed":
            # A transfer the daemon calls failed can still have left its finished file in staging.
            if _landed_for(job, record, key, landed, log=log):
                claimed.append(record)
            elif cancel and report.status != "cancelled":
                give_up(job, daemon, Candidate(user=key[0], path=key[1]), log)
            continue
        if _landed_for(job, record, key, landed, log=log):
            claimed.append(record)
    if claimed:
        job.write_records(claimed)


def _landed_for(job: state.Job, record: state.Record | None, key: tuple[str, str], local_path: str,
                *, log) -> bool:
    """Record a landed file on the track that asked for it, when that track still has no file."""
    if record is None or not local_path or not Path(local_path).is_file():
        return False
    has_file = bool(record.local_path) and Path(record.local_path).is_file()
    if record.status not in state.LIVE or record.decided() or has_file:
        return False
    offered = next((offer for offer in record.candidates if (offer.user, offer.path) == key),
                   Candidate(user=key[0], path=key[1]))
    record_taken(job, record, offered, local_path)
    log(f"[{record.idx}] {record.label}: claimed {local_path} from {key[0]}")
    return True


def cancel_foreign_transfers(config: Config, job: state.Job, daemon: Daemon, *, log=print) -> None:
    """Stop transfers in the daemon that this job never started.

    The daemon resumes every transfer still in its list on its next start. One an earlier pass walked away
    from would land in staging with no record pointing at it, and one pass runs at a time, so any transfer
    this job did not start belongs to no live pass.
    """
    own = {(str(event.get("peer")), str(event.get("remote_file")))
           for event in job.events() if event.get("event") == state.TRANSFER_STARTED_EVENT}
    try:
        held = daemon.downloads()
    except DaemonError as error:
        log(f"could not list the daemon's transfers: {error}")
        return
    stale = {key: download for key, download in held.items() if key not in own}
    if not stale:
        return
    named = lanes.claimed(config)
    for (user, path), download in stale.items():
        report = transfer_of(download)
        landed = Path(report.local_path) if report.local_path else None
        if report.status == "completed":
            if landed is not None and landed.is_file() and landed.resolve() not in named:
                landed.unlink(missing_ok=True)
                log(f"removed a file an earlier pass's transfer left: {landed}")
            continue
        try:
            daemon.cancel(user, path)
        except Exception as error:              # a courtesy, never a reason to fail the pass
            log(f"could not cancel {user}: {error}")
            continue
        if landed is not None:
            Path(str(landed) + sweep.PART).unlink(missing_ok=True)
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        log(f"cancelled a transfer an earlier pass started: {user} · {name}")


def record_taken(
    job: state.Job,
    record: state.Record,
    candidate: Candidate,
    local_path: str,
    *,
    accepted: bool = False,
    upgrade: Held | None = None,
) -> None:
    """Write down a file that arrived: the record follows it, and the log says where it came from.

    The one place a download is recorded, because `reconcile` rebuilds a record from its own `downloaded`
    event — a second way of recording one would be a second way of losing one. `accepted` is set only by
    `review`.
    """
    record.local_path = local_path
    record.format = candidate.ext
    record.status = state.DOWNLOADED
    if accepted:
        record.decision = state.ACCEPTED
    job.append_event("downloaded", idx=record.idx, path=local_path, peer=candidate.user,
                     size=candidate.size_bytes)
    if upgrade is not None:
        record.notes = f"upgrades {upgrade.path}"
        job.append_event("upgrade_downloaded", idx=record.idx, replaces=upgrade.path, path=local_path)


def drop_exhausted(job: state.Job, log=print) -> list[int]:
    """Decline memberships whose every takeable offer was refused; leave shared work state alone."""
    dropped: list[state.Record] = []
    for record in job.records():
        if record.decided() or record.status != state.RETRY_LATER:
            continue
        refused = set(record.refused)
        takeable = rules.takeable(record.track)
        if not takeable or any(identifier(verdict.candidate) not in refused for verdict in takeable):
            continue
        record.decision = state.DECLINED
        record.notes = "every offer was refused"
        job.append_event("dropped", idx=record.idx, tried=len(record.tried))
        dropped.append(record)
    if dropped:
        job.write_records(dropped)
        log(f"{len(dropped)} dropped — every offer was refused, nothing left to try")
    return [record.idx for record in dropped]


def _prepare(
    job: state.Job,
    record: state.Record,
    lookup: Lookup,
    library: Library | None,
    log,
) -> tuple[Outcome | None, Held | None]:
    """Resolve the reference, then settle what the collection already holds.

    Returns the summary list to file the track under when there is nothing to fetch, and otherwise the lossy
    copy a successful download would replace.
    """
    if record.duration_s is None and not record.candidates:
        # Resolved once, then written into the record: a resumed run never re-queries, and a track that
        # resolved nothing is not re-asked every time — it is simply taken on its name. A length the source
        # gave is the version asked for, and MusicBrainz is not asked to second-guess it.
        seconds = reference.resolve(record.request, lookup)
        record.duration_s = seconds
        job.append_event("reference", idx=record.idx, seconds=seconds)
        log(f"[{record.idx}] {record.label}: "
            + (f"reference {seconds}s" if seconds else "no reference length — taken on its name"))

    if library is None:
        return None, None

    # Nothing is fetched that the collection already holds, unless the copy it holds is lossy and a lossless
    # one can be had — and that is asked before the search, so a track already held costs no request either.
    matched = library.match(record.artist, record.title, record.mix, record.duration_s)
    if matched is None:
        return None, None
    held = matched.held
    if held.lossless:
        record.status = state.FOUND_IN_LIBRARY
        record.local_path = held.path
        record.format = Path(held.path).suffix.lstrip(".") if held.path else record.format
        record.notes = f"already held at {held.path}" if held.path else "already held"
        job.append_event("already_held", idx=record.idx, path=held.path, genre=held.genre)
        log(f"[{record.idx}] {record.label}: already in the library"
            + (f" — {held.path}" if held.path else ""))
        return Outcome.ALREADY_HELD, None
    # Held, but only as a lossy copy: an upgrade rather than a reason to skip, and the lane decides it, not
    # whether the lookup happened to match.
    record.replaces = held.path
    record.genre = held.genre
    if record.duration_s is None and held.seconds is not None:
        record.duration_s = held.seconds
        job.append_event("reference", idx=record.idx, seconds=held.seconds,
                         from_="the copy in the collection")
        log(f"[{record.idx}] {record.label}: reference {held.seconds}s, from the copy in the "
            "collection — MusicBrainz has nothing for this one")
    else:
        log(f"[{record.idx}] {record.label}: held as a lossy copy — looking for a lossless one")
    return None, held


def check_collection(job: state.Job, library: Library, lookup: Lookup, *, log=print,
                     stop_event=None) -> dict[int, Held | None]:
    """Settle every request the collection already holds before the daemon is asked anything.

    Returns the records left to search, each with the lossy copy a download would replace.
    """
    unsettled = [record for record in job.records()
                 if record.status in state.LIVE and not record.decided()
                 and not (record.local_path and Path(record.local_path).is_file())]
    checked: dict[int, Held | None] = {}
    touched: list[state.Record] = []
    for record in unsettled:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            outcome, upgrade = _prepare(job, record, lookup, library, log)
        except Exception as error:          # noqa: BLE001 — the pass asks this track again
            log(f"[{record.idx}] {record.label}: collection check failed — {type(error).__name__}: {error}")
            continue
        touched.append(record)
        if outcome is None:
            checked[record.idx] = upgrade
    if touched:
        job.write_records(touched)
    held = len(touched) - len(checked)
    if held:
        log(f"{held} already in the collection — not searched")
    return checked


class Pass:
    """One pass over a job's records: the network, the pace, and the ignore list inside it.

    Built once, so a per-track attempt carries only the record. The watch, the pacer, the ledger and the
    summary belong to the pass, not to the caller.
    """

    def __init__(self, config: Config, job: state.Job, daemon: Daemon, lookup: Lookup, *,
                 library: Library | None = None, checked: dict[int, Held | None] | None = None,
                 log=print, sleep=None, clock=time.monotonic, retry: bool = False, stop_event=None,
                 pause_event=None, progress=None) -> None:
        self.job = job
        self.config = config
        self._foreign_done = False
        self._foreign_lock = threading.Lock()
        self.daemon = daemon
        self.stop_event = stop_event
        self.pause_event = pause_event
        self.progress = progress
        # MusicBrainz's rate limiter is a module global inside `musicbrainzngs`, and their policy asks for
        # one request a second, so lookups queue here rather than race inside a library not written for it.
        self.lookup = one_at_a_time(lookup)
        self.library = library
        self.checked = checked or {}
        self.log = log
        self.sleep = sleep or daemon.settle
        self.clock = clock
        self.retry = retry
        self.lanes = (config.lossless, config.lossy)
        self.staging = config.staging
        self.watch = Watch(daemon=daemon)
        # A daemon that lost its session before this pass started is not worth one search: every answer
        # would be an ordinary success with nothing in it, which is what a tracklist of rare tracks is.
        self.watch.answered()
        self.pacer = (Pacer(config.search_interval, clock=clock, sleep=self.sleep)
                      if config.search_interval > 0 else None)
        self.ledger = peers.Ledger.at(config)
        self.summary = Summary()

    def ignored_peers(self) -> list[str]:
        return sorted(self.ledger.ignored())

    def _cancel_foreign(self) -> None:
        with self._foreign_lock:
            if self._foreign_done:
                return
            self._foreign_done = True
            cancel_foreign_transfers(self.config, self.job, self.daemon, log=self.log)

    def stopped(self) -> bool:
        """Whether nothing more should be asked of the daemon: it died, lost the session, or was stopped."""
        return self.watch.dead.is_set() or self.watch.session_lost or self.stop_requested()

    def stop_requested(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def paused(self) -> bool:
        return self.pause_event is not None and self.pause_event.is_set()

    def wait_unpaused(self) -> bool:
        """Hold a new request while the queue is paused; False when the caller stopped the pass."""
        while self.paused() and not self.stop_requested():
            self.sleep(0.05)
        return not self.stop_requested()

    def attempt(self, record: state.Record) -> Outcome:
        """Acquire one track. Returns which of the summary's lists it belongs in."""
        inherited = record.status == state.IMPORTED and in_a_lane((self.lanes[1],), record.local_path)
        if not inherited:
            return self._attempt(record)
        # An imported lossy copy a later run inherits is what an upgrade replaces, not a download this run has.
        lossy_path = record.local_path
        record.status = state.PENDING
        record.local_path = ""
        outcome = self._attempt(record)
        if record.status in state.LIVE and Path(lossy_path).is_file():
            # Left as both the file and what it replaces, process would retag it and import would refuse it.
            record.status = state.IMPORTED
            record.local_path = lossy_path
            record.replaces = ""
        return outcome

    def _attempt(self, record: state.Record) -> Outcome:
        job, daemon, lookup, library = self.job, self.daemon, self.lookup, self.library
        log, sleep, clock = self.log, self.sleep, self.clock
        watch, pacer, ledger = self.watch, self.pacer, self.ledger
        ignored = self.summary.ignored
        later_pass = self.retry or bool(record.candidates)
        if not self.wait_unpaused():
            return Outcome.INTERRUPTED
        if record.decided():
            log(f"[{record.idx}] {record.label}: {record.decision} — left alone")
            return Outcome.DECIDED

        if record.status == state.FOUND_IN_LIBRARY and Path(record.local_path).is_file():
            # The collection check already answered this track, and the collection does not change under a pass.
            # Asking again costs a MusicBrainz reference per track per pass: 130 of the 305 tracks in a run on
            # 2026-10-17 were already held, and every pass spent five minutes re-resolving them to reach the same
            # answer before it searched anything. Checked before the lane file, which a held record points at.
            return Outcome.ALREADY_HELD
        if record.status == state.FOUND_IN_LIBRARY:
            # A held record with no file — an older run saved none, or the copy has since gone — is asked again.
            record.status = state.PENDING
            record.local_path = ""

        if record.local_path and Path(record.local_path).is_file():
            # The file is the truth, not the status: a record this run has already placed must not be searched
            # for again, because until the import runs the collection still points at the copy it replaces.
            # A file already in its lane had this download: a second copy is refused by `place` as a name taken.
            if record.status in {state.CONVERTED, state.DOWNLOADED, state.NORMALIZED, state.TAGGED,
                                 state.IMPORTED, state.RETRY_LATER} or in_a_lane(self.lanes, record.local_path):
                return Outcome.ALREADY_DOWNLOADED

        if record.idx in self.checked:
            outcome, upgrade = None, self.checked[record.idx]
        else:
            outcome, upgrade = _prepare(job, record, lookup, library, log)
        if outcome is not None:
            return outcome

        self._cancel_foreign()
        found = search(daemon, record, later_pass=later_pass, pacer=pacer, ledger=ledger)
        # Before the peers are filtered: a search that came back at all is the daemon talking, whatever it held.
        watch.answered()
        kept = [candidate for candidate in found if not ledger.ignores(candidate.user)]
        if len(kept) != len(found):
            log(f"[{record.idx}] {record.label}: {len(found) - len(kept)} files from ignored peers")
        added = merge(record, kept)
        job.append_event("searched", idx=record.idx, added=added, offered=len(record.candidates))

        tried = set(record.tried)
        takeable = rules.takeable(record.track)
        if not takeable:
            record.status = state.PENDING
            if record.needs_you():
                log(f"[{record.idx}] {record.label}: offered a file that needs a decision")
                return Outcome.IN_REVIEW
            log(f"[{record.idx}] {record.label}: nothing usable offered")
            return Outcome.NOTHING_USABLE
        untried = (verdict for verdict in takeable if identifier(verdict.candidate) not in tried)
        queue = [verdict.candidate for verdict in sorted(untried, key=rules.ladder)]
        before = len(queue)
        queue = [candidate for candidate in queue if not ledger.ignores(candidate.user)]
        silenced = before - len(queue)
        if upgrade is not None:
            # A lossless copy is strictly better than the lossy one held; a lossy copy is not better than the
            # copy already held, so only the better lane is worth fetching.
            queue = [candidate for candidate in queue if candidate.lossless]
            if not queue:
                record.status = state.PENDING
                job.append_event("no_upgrade_offered", idx=record.idx, replaces=upgrade.path)
                log(f"[{record.idx}] {record.label}: nothing lossless offered — the copy held stands")
                return Outcome.ALREADY_HELD

        if not queue and silenced:
            record.status = state.RETRY_LATER
            job.append_event("only_ignored_peers", idx=record.idx, ignored=silenced)
            log(f"[{record.idx}] {record.label}: every offer left is from an ignored peer")
            return Outcome.FAILED

        for candidate in queue[:MAX_CANDIDATES]:
            if not self.wait_unpaused():
                job.append_event("interrupted", idx=record.idx)
                return Outcome.INTERRUPTED
            if ledger.ignores(candidate.user):
                # Banned by an earlier file of its own in this same pass: the rest of its offers are the same
                # question, already answered.
                silenced += 1
                continue
            record.tried.append(identifier(candidate))

            # Written before the request: a pass killed while waiting on the daemon's answer still owns it.
            job.append_event(state.TRANSFER_STARTED_EVENT, idx=record.idx, peer=candidate.user,
                             remote_file=candidate.path, local_path=str(self.staging / candidate.name))
            decision, local_path, report = await_transfer(
                daemon, candidate, log=log, sleep=sleep, clock=clock,
                stop_event=self.stop_event, on_progress=self.progress, idx=record.idx)
            if decision is Move.INTERRUPTED:
                job.append_event("interrupted", idx=record.idx)
                log(f"[{record.idx}] {record.label}: stopped — the end of the pass settles {candidate.user}'s "
                    "transfer")
                return Outcome.INTERRUPTED

            staged = self.staging / candidate.name
            if decision is not Move.DONE and staged.is_file():
                decision, local_path = Move.DONE, str(staged)

            if decision is Move.DONE:
                ledger.delivered(candidate.user)
                record_taken(job, record, candidate, local_path, upgrade=upgrade)
                if upgrade is not None:
                    log(f"[{record.idx}] {record.label}: a lossless copy from {candidate.user} → {local_path}"
                        f"  (replacing the lossy one at import)")
                else:
                    log(f"[{record.idx}] {record.label}: from {candidate.user} → {local_path}")
                return Outcome.DOWNLOADED

            why = offence(decision, report)
            if why is not None:
                record.refused.append(identifier(candidate))
            give_up(job, daemon, candidate, log)
            if decision is Move.ROTATE:
                log(f"      {candidate.user} went nowhere; rotating ({len(record.tried)} tried)")
            else:
                log(f"      {candidate.user} failed")
            job.append_event("candidate_lost", idx=record.idx, peer=candidate.user,
                             path=candidate.path, why=decision.value, reason=why or "")
            if why is not None and ledger.offence(candidate.user, why):
                ignored.add(candidate.user)
                job.append_event("peer_ignored", idx=record.idx, peer=candidate.user, reason=why)
                log(f"      {candidate.user} ignored — {ledger.maxretry} failures in "
                    f"{ledger.findtime.days} days (music-agent peers --unban {candidate.user})")

        record.status = state.RETRY_LATER
        job.append_event("exhausted", idx=record.idx, tried=len(record.tried))
        if silenced:
            log(f"[{record.idx}] {record.label}: everything asked failed, {silenced} offers left from ignored "
                "peers — left to retry")
        else:
            log(f"[{record.idx}] {record.label}: every candidate failed — left to retry")
        return Outcome.FAILED


def one_at_a_time(lookup: Lookup) -> Lookup:
    """The lookup, wrapped so it is asked once at a time.

    MusicBrainz's rate limiter is a module global inside `musicbrainzngs` and their policy asks for one
    request a second, so lookups queue here rather than race inside a library not written for it.
    """
    lock = threading.Lock()

    class Serialised:
        def find(self, query: str, limit: int = reference.LIMIT) -> list[reference.Recording]:
            with lock:
                return lookup.find(query, limit)

    return Serialised()


def _drain(pool: ThreadPoolExecutor, work, schedule: list[state.Record], limit: int) -> None:
    """Run the schedule with at most `limit` tracks in flight, so a stopped pass stops submitting."""
    records = iter(schedule)
    pending = {}

    def submit_next() -> bool:
        try:
            record = next(records)
        except StopIteration:
            return False
        pending[pool.submit(work, record)] = record
        return True

    for _ in range(limit):
        if not submit_next():
            break
    while pending:
        finished, _ = wait(pending, return_when=FIRST_COMPLETED)
        for future in finished:
            future.result()
            pending.pop(future)
            submit_next()


def run(
    config: Config,
    job: state.Job,
    daemon: Daemon,
    lookup: Lookup,
    *,
    library: Library | None = None,
    checked: dict[int, Held | None] | None = None,
    log=print,
    sleep=None,
    clock=time.monotonic,
    retry: bool = False,
    stream=None,
    stop_event=None,
    pause_event=None,
    progress=None,
) -> Summary:
    """The whole pass: every record the job holds, `workers` of them at a time, writing as it goes.

    The transfers and the waiting on them overlap; the searching does not, and goes out at
    `config.search_interval`, because that rate is the network's and not this loop's.
    """
    # The tracks no pass has asked about yet go first. A daemon that stops early leaves the rest of the list
    # unasked, and a pass that starts at the top of the file spends every attempt on the same head: on
    # 2026-10-16 five passes over 315 tracks, between 20:54 and 22:28, searched the first 91 records over and
    # over and never reached the other 224.
    settle_transfers(job, daemon, log=log, cancel=False)
    asked = job.searched()
    records = job.records()
    # Only the order the pass works through is sorted; the records are written back as they were read, so the
    # file a person opens stays in track order and a run does not churn it every pass.
    schedule = sorted(records, key=lambda record: (record.idx in asked, record.idx))
    bar = progress_bar.Bar(len(schedule), log=log, stream=stream)
    unsearched: list[int] = []

    # One track's story stays readable while others are running, so lines are printed under the bar's lock.
    def say(line: str) -> None:
        bar.say(line)

    pass_ = Pass(config, job, daemon, lookup, library=library, checked=checked, log=say, sleep=sleep,
                 clock=clock, retry=retry, stop_event=stop_event, pause_event=pause_event,
                 progress=progress)
    summary = pass_.summary
    already_ignored = pass_.ignored_peers()
    if already_ignored:
        log(f"{len(already_ignored)} peers ignored — music-agent peers lists them, --unban USER relents")

    def work(record: state.Record) -> None:
        if pass_.stopped():
            # The daemon is gone, so the pass stops asking; the record is left exactly as it was, and nothing
            # is written about a search that never happened. Not settled either: the bar counts what the pass
            # got through, and settling these one by one races it through the rest of the list as if it had.
            unsearched.append(record.idx)
            return
        bar.begin(record.idx, record.label)
        try:
            outcome = pass_.attempt(record)
        except DaemonError as error:
            record.status = state.RETRY_LATER
            outcome = Outcome.FAILED
            if error.unanswered:
                pass_.watch.timed_out()
            else:
                pass_.watch.reset_timeouts()
            reason = "the daemon did not answer" if error.unanswered else "the server refused"
            say(f"[{record.idx}] {record.label}: {reason} — {error}")
            job.append_event("refused", idx=record.idx, error=str(error))
        except Exception as error:          # noqa: BLE001 — one malformed reply must not end the pass
            record.status = state.RETRY_LATER
            outcome = Outcome.FAILED
            say(f"[{record.idx}] {record.label}: {type(error).__name__} — {error}")
            job.append_event("failed", idx=record.idx, error=f"{type(error).__name__}: {error}")
        summary.add(record, outcome)
        bar.settle(record.idx, record.label, outcome.value)
        job.write_records([record])

    if schedule:
        workers = max(1, config.workers)
        if pass_.pacer is not None:
            say(f"one search every {config.search_interval:g}s"
                " — the network's rate, not this loop's")
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                _drain(pool, work, schedule, workers)
        except BaseException:
            # The pass is over either way, and a bar left drawn under the traceback outlives it.
            bar.close()
            raise
        finally:
            settle_transfers(job, daemon, log=say, cancel=True)

    if unsearched:
        unsearched.sort()
        summary.unsearched.extend(unsearched)

    if pass_.watch.hung or pass_.watch.session_lost:
        summary.failed.sort()
        summary.dropped = drop_exhausted(job, log=say)
        summary.failed = [idx for idx in summary.failed if idx not in set(summary.dropped)]
        if pass_.watch.session_lost:
            # The daemon answered, and every answer was empty because it had no session to search with.
            # Named here because from the inside this is indistinguishable from the network holding nothing,
            # and a pass that stops on it while returning success is a pass that lies.
            job.append_event("lost_session", unsearched=len(summary.unsearched))
            reason = (
                f"the daemon was left without a session — {len(summary.unsearched)} tracks were never "
                f"searched. Another client has the account, or the server has stopped answering this one, "
                f"and a fresh daemon loses it the same way until the server lets go."
            )
        else:
            job.append_event("server_stuck", consecutive=pass_.watch.hung,
                             unsearched=len(summary.unsearched))
            reason = (f"{pass_.watch.hung} daemon requests went unanswered in a row — "
                      f"{len(summary.unsearched)} tracks were never searched. The run is open, so a fresh "
                      f"pass picks it up.")
        job.write_status(config)
        bar.close()
        raise ServerStuck(reason, lost_session=pass_.watch.session_lost)

    # A track whose every candidate refused is closed here rather than put to a person: there is nothing
    # left to try, and asking about it would only be asking permission to stop.
    summary.dropped = drop_exhausted(job, log=say)
    summary.failed = [idx for idx in summary.failed if idx not in set(summary.dropped)]

    # The lists fill in whatever order the tracks finish, so they are put back in track order to report.
    for name in ("downloaded", "already_downloaded", "already_held", "in_review",
                 "nothing_usable", "failed", "unsearched", "dropped"):
        getattr(summary, name).sort()

    job.write_status(config)
    bar.close()
    # Deliberately not finished: the pipeline ends at the import, so this and `process` leave the run open
    # and the next command picks the same one up without being told which.
    return summary

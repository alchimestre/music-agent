---
name: music-agent
description: >
  Drive the music-agent CLI: turn a tracklist — a file, or a public Spotify, Deezer or YouTube playlist — into
  tracks acquired from Soulseek, processed once, and exported to every configured collection (`rekordbox`
  and Traktor by default). Covers `run`, which does all of it in one command, the stage commands behind it,
  what each stage prints, and the rare track the queue still asks about. Use when a tracklist should become
  files in every configured collection, and when a run's state or its queue is the question.
metadata:
  requires: "the music-agent CLI on PATH, with the credentials from .env loaded into its environment"
---

## Agent tools

When the `music-agent` MCP server is available, use its structured operations instead of shell orchestration:

| Request | Tool |
|---|---|
| Run one Spotify playlist pass | `run_playlist(source)` |
| Read a pass’s progress or outcome | `pass_status(job_id)` |
| Recover delivery after a collection failure | `deliver_pass(job_id)` to preview, then `deliver_pass(job_id, apply=true)` |
| Remove this pass’s acquired tracks from Spotify | `cleanup_playlist(job_id)` to preview, then `cleanup_playlist(job_id, apply=true)` |
| Also remove verified already-held tracks | Explicitly select `scope="delivered"` for cleanup |

`run_playlist` returns a job ID without waiting. Keep it; status and recovery use that same job.
Delivery recovery never acquires or processes audio. Cleanup requires current success in every configured collection,
records its intent and verifies the live playlist afterward. Do not replace it with raw URI removal or ad hoc receipt repair.
No cleanup is implicit. Ask only when the requested cleanup scope is ambiguous.
If these tools are absent, use the CLI commands below. Never inspect implementation code to run a normal pass.

# The pipeline

One command does all of it:

```sh
set -a; source .env; set +a
music-agent run --tracks <file|dir|URL>
```

It acquires, processes, exports to every `[export] targets` entry in order, and clears staging, printing a
line as each stage starts. It asks nothing along the way: what the rules would not settle is
printed once at the end. **This is the whole job for an ordinary tracklist**, and the rest of this file is
what it does.

The stage commands are the same code, one stage at a time, for when a stage needs running on its own — after
a failure, or on a run that was interrupted.

`music-agent` reads `config.toml` beside the package, or `~/.config/music-agent/config.toml` for an installed
copy, so it works from any directory. The credentials and the Soulseek listening port come from the environment —
copy `.env.example` to `.env` and fill it in — and every command that reaches the network stops with a
missing key until they are loaded.

```
music-agent run --tracks <file|dir|URL>             # all of it, in order, one command (see above)
music-agent acquire --tracks <file|dir|URL>         # the tracklist, searched and downloaded into staging
music-agent status --queue                      # what the run has not settled, by why (see 3)
music-agent review                              # the queue as text; the flags below write a decision
music-agent process                             # identified, genred, converted, normalized, tagged
music-agent retag                               # re-derive the genre on files already tagged (see 6)
music-agent reconcile                           # rebuild the records from the files this run made (see 7)
music-agent status --files                      # what nothing points at, and what points at nothing (see 7)
music-agent import                              # rekordbox, then Traktor (see 8)
music-agent dedupe                              # one row per track, dry run; --apply merges (see 10)
music-agent backfill                            # a row for every file, dry run; --apply adds (see 10)
music-agent sweep                               # staging's own leftovers, dry run; --apply clears (see 11)
music-agent tidy                                # every leftover check at once, writing nothing (see 10, 11)
```

Every stage prints where it is: a `── stage · what it is working on` line as it starts, one line per track, and
one summary line at the end. Read those three and the run's position is never in doubt.

The vocabulary — run, track, candidate, Ready, Unchecked length, Needs you, reference, and the decision axis
(accepted / skipped / not found) — is defined in `GLOSSARY.md` beside the package. Read it once; every
command's output is written in it, and a report in those words is the difference between a status and a guess.

## 1. Get the tracklist into a file, or hand `acquire` a URL

One `Artist - Title` per line, or a CSV whose header names both columns. A file, because the CLI owns parsing
it and there is then exactly one reading of the input.

A **public Spotify, Deezer or YouTube playlist** goes where the file goes. Spotify and Deezer need nothing
configured — no account, no app, no key:

```sh
music-agent acquire --tracks https://open.spotify.com/playlist/37i9dQZF1DWXRqgorJj26U
music-agent acquire --tracks https://www.deezer.com/playlist/66079435
music-agent acquire --tracks https://music.youtube.com/playlist?list=PLX4mtKna7vU975Z3p7wfL7xhZxGNuCvdt
```

YouTube needs **`yt-dlp`** on `PATH` (`brew install yt-dlp`): a YouTube playlist is a page assembled by
YouTube's own scripts, and `yt-dlp` is the interface that does not change with it. `--flat-playlist` lists the
entries without fetching a single video.

It takes either URL, a `spotify:playlist:`, `deezer:playlist:` or `list=` link, or a file, and the run is
named after the playlist instead of after a file's stem. Deezer also answers the share link a phone hands over
(`https://link.deezer.com/s/…`): it carries no id, so the CLI follows it to the playlist before asking.
YouTube answers both the `watch?v=…&list=…` form the address bar gives and the `music.youtube.com/playlist`
form; a link with no `list=` is one video, not a tracklist, and is refused.

A store or a video site writes what the entry *is* into its own title, and the CLI reads it back to the track.
Spotify's dash tail (`Dreams - 2004 Remaster`) comes off, because MusicBrainz holds those recordings bare and
a title that keeps the tail resolves nothing at all. A parenthesised or bracketed version is read for what it
is: a master naming (`Original Mix`, `Album Version`, `Remastered 2018`, `Mixed`), a source
(`From "Men In Black" Soundtrack`) and a video's own label (`Official Video`, `[Official Video]`,
`Full Album Stream`) come off, and a version that is its own recording survives
(`23 (Zinc VIP)`, `Bullit (Radio Edit)`, `Spaceman (Drown The Fish Remix)`). A request that demanded
`Official Video` as its mix would match no file a peer holds; one that dropped `(Zinc VIP)` would resolve the
reference to the original's length and then refuse the VIP file as too long.

A video's channel is the publisher, not the artist — `Mort Garson - Topic` is Music's own channel for the
artist and `ArtistVEVO` is the label's — so the artist comes from a credit the title writes
(`Timboletti - Helva Selva`) and from the channel otherwise, with `- Topic` and `VEVO` taken off.

There is no separate command for a playlist and no file to write first: the URL is the tracklist, and it is
read once, by the same reader. To read back what a run holds, its own list is `tracks.jsonl` beside its
`events.jsonl`, under `<state root>/<run id>/`.

What is worth saying before a run starts: a Spotify playlist carries each track's own length, and that length is
the **reference**. A list that states no length resolves one from MusicBrainz, and a list of well-covered
classics will come back with a reference that is hard to pin — `Dreams` is held as 21 recordings from 126 s to
301 s — so an offer whose length matches none of them is refused rather than guessed at. That is the rule
working, not the playlist failing; a list of newer or rarer tracks does better.

**Done when** the run holds every track that was asked for, in the order it was asked for.

## Manage account playlists

The public Spotify URL above remains an anonymous reader for acquisition. Separate account playlist commands
use [spogo](https://github.com/steipete/spogo), an unofficial client using undocumented Spotify endpoints;
those endpoints can change or stop working.

Install spogo and import the existing local browser session:

```sh
brew install steipete/tap/spogo
spogo auth import --browser BROWSER
```

Choose a supported browser with an existing Spotify session; Arc is an option. Never paste cookies or
passwords into `music-agent` arguments, configuration, logs, or chat. The local cookie cache is sensitive
authentication material.

```sh
music-agent spotify playlists
music-agent spotify read PLAYLIST
music-agent spotify read PLAYLIST --json
music-agent spotify read PLAYLIST --out PATH
music-agent spotify add PLAYLIST URI...
music-agent spotify remove PLAYLIST URI...
music-agent spotify remove PLAYLIST URI... --apply
```

`read` prints text by default. `--json` selects JSON; `--out PATH` writes the default text format to a file.
`remove` is a dry run by default and removes all occurrences of each URI only with `--apply`. Reordering is
not supported.

### Delivery-aware account playlist runs

For an account playlist requested by name, ID, URL or URI, use the deterministic workflow:

```sh
music-agent spotify run "SOURCE" --json
```

Add `--remove-delivered` only when source cleanup was requested; it removes with scope `delivered`, which includes already-held tracks.
Resume with `music-agent spotify run --job ID --json`; do not create another job or reconstruct mappings.
Identical ordered source snapshots reuse the same job. Unsupported source rows remain recorded but are not acquired.

1. Read the compact completion JSON, not the full log.
2. Report acquired and already-held counts, review labels/reasons/notes, blank genres and pending targets.
3. Use `stop_reason` to distinguish collection-blocked, disconnected, displaced, no-acquisition and user-stopped runs.
4. Read `progress.json` for bounded current stage updates; preserve required harness supervision/watchdogs.
5. Use `spotify reconcile --job ID` to preview this pass’s acquired-track cleanup; add `--apply` only when requested.

`receipt.json` and `run.log` stay beside the job. `status --job ID --json` recomputes current delivery evidence.
All configured targets must have current success receipts for every duplicate occurrence of a removed URI.
Add `--scope delivered` only when cleanup explicitly includes already-held tracks; the default is `acquired` on every surface.
Unknown removals are reconciled without retry; unrelated additions are preserved.
spogo offers no snapshot/CAS removal: a same-URI concurrent edit cannot be detected atomically.
Do not restart the daemon or loop on coded stop reasons. Closing a collection app is not needed for acquisition.
Traktor delivery requires `traktor-nml verify --json PATH...`; never treat aggregate counts as per-file proof.



## 2. Acquire

```
music-agent acquire --tracks <file|dir|URL> --name <what to call the run>
```

Read what it prints. Each track takes its **reference** from the source, or resolves one from MusicBrainz when
the source states no length, searches Soulseek, and either settles, lands in review, or comes back with nothing
usable. A credit of several artists is searched whole, then one artist at a time until a file is takeable, and
one credited artist in a peer's path is enough to match. Before the daemon is asked anything, every unsettled
track is checked against the collection, and the ones it already holds are settled there, so a run costs
nothing for music that is already in the collection.

A pass shows its position while it runs: one line rewritten in place at a terminal, and one line per track as
it settles when the output is captured — which is the form a harness reads back. Each line carries the count,
what the track came to, and its label.

Searching is paced: one search every `search_interval` seconds in `config.toml`, 6.47 by default — 34
searches per 220 seconds, the rate slsk-batchdl ships, with its warning that higher values earn 30-minute bans.
Asked to search faster, decline to lower it: a slow pass costs minutes, a ban stalls every pass on the account.

The client is `soulseek-rs daemon`: one process that holds the account and answers JSON-RPC on a Unix socket
in `state_dir` (`~/.local/share/soulseek-rs/state` by default). A pass starts it when nothing answers there
and leaves it running, so the session and any unfinished transfers belong to the daemon and the next pass
picks them up; its log is `daemon.log` beside the socket. `soulseek-rs daemon status` says what it is doing.

Two failures can stop a pass, and each says so in one line. A search that comes back empty is never one of
them: that is the network answering, and once the findable tracks are taken, what is left to search is the
rare ones, whose searches come back empty one after another.

- **Nothing answering.** Four calls in a row that time out instead of returning means the daemon has stopped
  talking. The pass stops; the stages after it still place what arrived, and a later run continues.
- **Session displaced.** The daemon reports `session_loss: "displaced"`: another login took the account. Every
  search after that comes back empty, and a fresh daemon loses the same session while another client holds
  the account, so the passes stop there instead of asking again. `"disconnected"` is not this — the daemon
  logs back in on its own.

Tracks a stopped pass never reached are reported as **not searched** and left exactly as they were.

The one port that must be free is `SLSK_LISTEN_PORT` (20000 by default). A Soulseek client left on it by an
earlier run is logged in on the same account, so the server hands it every search reply and the pass sees an
empty network. A pass refuses to start while another client of the account, or any process, holds the port: it
names what it found and signals nothing. Stop that client yourself, then run again.

One pass at a time, and never kill one mid-session. A pass that is killed abruptly — SIGKILL, a closed
terminal — leaves the server holding that session until its own timeout, and every login after it is refused
for twelve to seventeen minutes. The cure is to wait, and it is worth knowing that a brand-new account still
logs in and searches from the same machine while this is happening, which is what makes it easy to mistake
for a network fault. Two passes at once cannot work for the same reason: the later one displaces the first
one's session.

While it is up the daemon shares: `paths.lossless` and `paths.lossy` are handed to it at the start of every
pass, so peers see a client with a library rather than a leecher, and the daemon answers uploads while it
runs. Staging is not one of them, since it holds what is still being worked on.

Peers that advertise a file and then deliver nothing are counted per user, across runs: `maxretry` failures
inside `findtime_days` earn an ignore lasting `bantime_days`, and an ignored peer's files never enter a record.
Only endings that are the peer's count — a refusal, a failure, a connection that never opened — never a queue
it declared, a budget the pass chose to stop at, or bytes it has already sent. A declared queue in the five and
six figures is the exception, because that is what a paid mirror reports to hold every request forever: claiming
one counts as the failure. The pass reports the count at the end of a run:

```
music-agent peers                  # who is on the list, and how much of the ignore is left
music-agent peers --unban USER     # forget a peer, failures and all
```

**Done when** every track in the run is accounted for: settled, in review, or already held.

## 3. Work the review queue

```
music-agent status --queue
```

The queue is nearly always empty, and that is the design: the pass settles a track whenever it can, including
when a length nobody could check leaves one offer standing. **One review pass is the most anyone is asked
for.** What is left in the queue is the case nothing can read: a file whose own name names no track.

It splits what the run has not settled by **why**, and keeping those apart is the point of the split — four
different facts, which printed as one number would state something about the network as if it were something
about the tracks:

| heading | what it means | what it calls for |
|---|---|---|
| *N need a decision* | the file's name says nothing, so nothing but a person can settle it | a person picks one, or skips the track |
| *N not searched* | no pass has reached the track | the pass: `acquire --retry` |
| *N the network offered nothing* | a search answered and held no files | another pass, when the network is answering |
| *N with nothing usable* | files were offered and every one was ruled out | another pass, later |
| *N settled by hand* | the decision axis, plus the tracks a pass closed itself | nothing |

A track the rule **can** settle is in none of them, and a track whose every offer was refused is closed by the
pass that refused them: nothing is left to try, so it is dropped rather than left as a row waiting for somebody
to say so.

**A reported length must be within ±1 s of the reference.** If either length is missing, a matching name is
enough for a new track, not for an upgrade. Among takeable files, the ladder prefers lossless, then higher
bitrate, then faster peers. The pass logs which candidate it took and why.

Everything else the rule decides alone and never shows: a file below the 192 kbps floor, a different version, a
different artist, a length outside the window, a preview clip.

**An upgrade is never a question at all.** When the track is one the collection holds as a lossy copy
(`replaces`), nothing about it reaches the queue: a lossy offer cannot improve on the copy that plays. An
upgrade in a queue is a bug — say so rather than working it.

A batch is one login, not one per track:

```
music-agent review --accept 12 --candidate 2   # fetch that one and hand the record to process
music-agent review --accept 4:1,5:1,9:2        # a batch — IDX:CANDIDATE per track
music-agent review --skip 2,17,28              # passed over for now
music-agent review --not-found 12              # no usable copy exists; this run asks no more
```

`--accept` is the only one that needs the network: it fetches that file from that peer, and takes a file
already in staging from there rather than fetching it twice. A batch goes through **one** server and as many
transfers as `workers` allows, and reports per track what came through and what was refused. `--skip` and
`--not-found` are writes and nothing else, and every later pass of this run leaves a decided track alone.

```
music-agent acquire --retry
```

is the later pass: it re-searches what failed, preferring peers with free slots, and moves on to candidates it
has not already asked. A `run` is **one pass**; `--passes N` asks for more, and any pass that brings nothing in
ends the loop early. A pass stops outright if the account has another client on it. `--retry` remains for the
stage-by-stage route.

Tried and refused offers are remembered per track across runs, so a track whose peers all failed once stays
stuck. `acquire --retry --forget-tried` clears that memory for the tracks left to retry, then runs the pass; a
track already declined, by a person or because every offer was refused, stays closed.

## 4. Process

```
music-agent process
```

Identifies every file from its own sound, converts lossless audio to 16-bit/44.1 kHz AIFF (an AIFF in any
other format too), normalizes loudness, and writes the tags both collections read. A canonical genre family stays; raw file genres resolve through the taxonomy
or come off. A lossless upgrade inherits the collection's canonical family.
Artist, title and file names come out in the Latin alphabet: a name in another script takes the source
playlist's own Latin name when it has one, and is transliterated otherwise; accented Latin is kept.

A lossy file keeps its own codec, and only two codecs are taken at all — **MP3 and AAC-in-m4a** — because
those are the only two a rekordbox row can point at. A peer's `.ogg`, `.opus` or `.wma` is refused at the
search, so it is never fetched in the first place.

Where the lane already holds the file's name, nothing is overwritten: the download is deleted and the record
settles as one the collection already holds. That is the one case a
duplicate reaches this stage, and it comes from a track whose length was never resolved — the check that
skips what the collection already has cannot answer without one.

**Done when** the run reports its counts and every track it processed is tagged.

## 5. Genres

The genre vocabulary is not this repo's, and deliberately so: it is **music-tagger's**, whose taxonomy names
the collection's families (tier 1) and the names the rest of the world uses for each. `[genres] taxonomy` in
`config.toml` points at that file. With no taxonomy configured, no track gets a genre and one line says so.

A name with no line in the taxonomy is left **blank**, including an unrecognized download tag.
`status --queue` lists the tracks that came out ungenred with the names seen on them, most
frequent first. That list is a report, not a question: nothing is asked, and which family a name belongs to is
the library owner's call. The same list is what a missing taxonomy leaves behind, with nothing under it.

The second and third tiers of the typology — the My Tag columns, Smartlists, the classification pass — are
music-tagger's work and not this pipeline's. Reach for that project when the tiers need filling; this stage
only writes the family into the Genre field.

**Done when** every processed track either carries a family or is named in that list.

## 6. Re-tag when the vocabulary has moved

A run preserves a canonical family already carried by the track. It resolves raw tags again, including
when processing resumes from a saved checkpoint.

```
music-agent retag
```

Re-identifies each track already placed and resolves its genre again, even when it carries a canonical
family. Where nothing resolves, the old name comes off. A track whose services or taxonomy could not be
consulted is left as it is. Report how many it re-tagged, left blank, or could not ask about.

Retag changes files, not existing collection rows. In rekordbox, Reload Tag on those tracks. For Traktor, with
Traktor closed, run `traktor-nml` first and show its plan whenever it is not `0 repointed · 0 added`, a plan
that only refreshes genres included; then `traktor-nml apply`. The plan refreshes each entry's Genre from the
file, including a blank value.

**Done when** the files carry what the taxonomy resolves today, and whatever came out blank is in the ungenred
list.

## 7. Rebuild the records when they disagree with the files

When records disagree with files, rebuild them from disk. `retag` only touches placed records; `process`
handles downloads and saved conversion or normalization checkpoints.

```
music-agent reconcile
```

sets each record back to what its own file says, for the records this run **downloaded**: the run's events are
the provenance, so a track already in the collection is never adopted by name, and a record with no file to
find is named rather than guessed at.

**Done when** every record agrees with its file, or the ones that cannot be found have been said out loud.

Two more ways records and files can disagree are reported rather than repaired:

```
music-agent status --files
```

names three things: the staging files no record of the run points at (a placement refused because the name was
taken, a cancelled transfer's `.part`), the lane files no row and no record points at (a re-download left
beside the copy the collection kept), and the rows whose file has gone. Nothing is repaired — the pipeline
cannot tell which copy of a stem the collection's row is meant to keep, and guessing is the mistake that
report exists to prevent — so say what is there and let the owner say what should go.

## 8. Import — every configured collection

```
music-agent import
```

One loop over `[export] targets`, in the order the config names them. A target that is not installed is
reported and skipped; a target whose tool refuses is reported as failed and the run stays open. The run is
finished only after every target that ran has succeeded.

**`rekordbox`** has to be closed — pyrekordbox refuses to commit while the app runs, and the command says so
rather than writing half a run. A `rekordbox-mcp` left running by a harness is stopped first, since it is a
second writer on the same file. The collection is copied aside, the whole run commits once, and the run is
closed.

**`traktor`** delegates to the project that owns `collection.nml` — `[traktor] command` in `config.toml`, or
`traktor-nml` on `PATH`. That project reads this run's records as data, where `replaces` → `local_path` is how
it learns which file replaced which. It runs its `plan`, applies it if it would change anything, and reports
both. Nothing about Traktor is decided here.

That handshake needs the replaced file **gone first**: planned while it is still on disk, the new copy reads as
an addition and the old entry outlives it. So with another target also delivering in the same run, a Traktor
plan is refused while any file this run replaces is still present — deliver the collection that removes it,
then preview and deliver again. When Traktor is the only target, the pipeline moves each replaced file into a
`.music-agent-replaces-*` directory beside it, plans, applies, verifies every new file, and only then deletes
the old audio; anything failing between those steps puts the file back.

`--target NAME` narrows the loop; `--without NAME` leaves one out. `dedupe`, `backfill` and `tidy` read
rekordbox's database, and say so when rekordbox is not a configured target.

**Done when** each target reports what it did and `music-agent status` shows the run finished.

## 9. Traktor's own last step

Traktor's collection carries no analysis of its own: the entries this import added have no grid and no
waveform until the app analyzes them. That is the one thing left to a person, and it needs the app:

1. Open Traktor.
2. Run **Check Consistency → Analyze**.

Two things its report can say that are for a person rather than the tool: a file whose name carries a
byte-order mark has to be renamed, and a track with no file was left for `traktor-nml purge`.

**Done when** the analysis pass has run for the tracks the import added.

## 10. One row per track, and a row for every file

Neither is a run's step: `import` is scoped to one run's records, and these two are what keeps the collection
equal to the lanes anyway. Rekordbox has to be closed for both.

```
music-agent dedupe             # two rows that are one track — what it would merge, writing nothing
music-agent dedupe --apply     # one backup, one merge
music-agent backfill           # lane files the collection has no row for — what it would add
music-agent backfill --apply   # one backup, one commit
```

**`dedupe`** is for after something was imported by hand, which is how a second row appears beside a track the
collection already held — usually a lossy copy the pipeline had already upgraded. The row holding the better
copy survives — **lossless beats lossy**, then the row more of the library leans on (plays, playlist lines, My
Tags, cues), then the measured one, then the older — and everything the other still held moves onto it: a
playlist line or a My Tag is dropped only where the survivor already has one in the same place. The redundant
**file** is deleted from the lanes.

**`backfill`** is the other direction: a file in a lane with no row gets one, minted from what the file itself
says (its tags, falling back to its name — never invented), and a file whose track the collection already holds
under another file is refused with that row named, because that one is a duplicate for `dedupe` instead.

What `dedupe` leaves behind in Traktor is a dead entry for the file that left the lanes, so say the second half
of it: run `traktor-nml purge` (the tool this pipeline calls in section 8).

**Done when** a second `dedupe` and a second `backfill` both find nothing, and `music-agent status --files`
says nothing was left behind.

## 11. Staging's own leftovers

```
music-agent sweep              # what it would clear
music-agent sweep --apply      # and this clears it
```

A pass that is interrupted, or refused a placement, leaves a shell behind: an interrupted transfer's `.part`,
which is incomplete by definition, and a converted file no record points at any more. Neither is anything a
later pass will pick up, and both read as work in progress to whoever opens the folder.

A pass ends by cancelling every daemon transfer its run started and did not land, and claims any that landed
for a track still waiting on a file. `run` then removes what that run's own transfers left in staging — the
`.part` of a cancelled one, and a finished copy no record names once its track is placed — and lists the rest
rather than deleting it, because a loose file could still be wanted. Nothing a record names is in the list —
that file is a track a pass still owes — and no lane is touched. The collection is not read or written.

**Done when** a second `sweep` finds nothing.

## Longer runs

Start long runs as background shell jobs in the parent harness with `PYTHONUNBUFFERED=1`, keeping stdout
attached. The pass's completed/total lines feed the harness's live progress widget. In omp, use
`bash` with `async: true`, `pty: false`, and a deadline long enough for the pass.

Report the stage counts, the review queue with its reasons, and the ungenred list when the command finishes.

Stop a tool you started. A `rekordbox-mcp` holds the database the import writes, and the harness restarts it
when it wants it, so stopping it needs nobody's permission. Leave `soulseek-rs daemon` alone: a pass starts
it and keeps it running on purpose.
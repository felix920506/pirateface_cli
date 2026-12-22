"""pf smart-seed: the loop. Polls the Smart Seeding plan on a jittered cadence, applies each plan inside the
Smart Seeding directory, and seeds what it holds. The first plan fetch is one-shot -- a missing or failing
endpoint ends the invocation with a clean error -- while a running Smart Seeding node backs off on failures,
keeps every file it holds and deletes nothing when a fetch fails."""

import contextlib
import dataclasses
import random
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import libtorrent as lt

from pirateface import config, ui
from pirateface._internal.key import KEY_FILE, read_key
from pirateface.client.files import Unsafe, _relative, files_in
from pirateface.client.torrent.session import _get_session
from pirateface.fleet import account, apply, heartbeat, plan
from pirateface.fleet.download import FetchError, Unusable, _torrent_params, fetch_model
from pirateface.fleet.node import node_id
from pirateface.fleet.rates import RateSnapshot
from pirateface.fleet.stats import reporting
from pirateface.fleet.store import (
    STAGE,
    DirectoryBusy,
    HeldFile,
    Store,
    StoreError,
    allocated_bytes,
    built_here,
    file_path,
    lock,
    on_disk,
    remove_unrecorded,
    torrent_dir,
    torrent_file,
    unrecorded,
)
from pirateface.magnet import _CHECKING
from pirateface.seed import user
from pirateface.seed.clients import LoginRefused

_INFOHASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

POLL_SECONDS = 45 * 60  # the plan is re-asked about every 45 minutes, +/- 25% jitter
JITTER = 0.25
BACKOFF_START = 60  # the first pause after a failed fetch or apply; doubles to the cap
BACKOFF_CAP = 30 * 60
ASK_SECONDS = 120  # the startup question about unrecorded files; no answer keeps them


class Session:
    """The client Smart Seeding's torrents run in: here pf's own libtorrent session, whose torrents seed only while
    pf runs. fleet/qbittorrent.py has the same calls for qBittorrent. handles maps each infohash to its open handle."""

    name = "pf's own BitTorrent session"

    def __init__(self, fleet_dir):
        self.fleet_dir = fleet_dir
        self.handles = {}

    def resume(self, held):
        """At startup: what is held seeds again, and every torrent gets the account's tracker."""
        account.start(self.handles)
        _resume_held(self.fleet_dir, held, self.handles)

    def keep_seeding(self, held):
        """Before each plan is applied: nothing to do, no one else changes this session's torrents."""

    def fetch(self, model, files):
        """(the torrent's folder name, the files placed), or FetchError."""
        return fetch_model(model, files, self.fleet_dir, self.handles)

    @contextlib.contextmanager
    def dropping(self, entry, last):
        """Around deleting one held file; last: nothing else of its torrent is held."""
        yield
        if last:
            self.release(entry.infohash)

    def release(self, infohash):
        """Stop seeding a torrent nothing is held of."""
        handle = self.handles.pop(infohash, None)
        if handle is not None:
            with contextlib.suppress(Exception):
                _get_session().remove_torrent(handle)


def client_of(args, fleet_dir):
    """The client the torrents run in: --client qbittorrent, else pf's own session. Unusable when qBittorrent
    cannot be used."""
    if getattr(args, "client", None) != "qbittorrent":
        return Session(fleet_dir)
    from pirateface.fleet.qbittorrent import QBittorrentSession

    user.YES = user.YES or getattr(args, "yes", False)  # -y also answers the question about announcing to every tier
    return QBittorrentSession(fleet_dir, max_down=config.SWARM_DOWNLOAD_RATE, max_up=config.SWARM_UPLOAD_RATE)


def fleet_dir_of(args):
    """--dir when given, else a dedicated Smart Seeding subdirectory of the CLI's cache directory."""
    return Path(args.dir) if args.dir else Path(config.CACHE_DIR) / "fleet"


def run(args):
    if args.max_down is not None:
        config.SWARM_DOWNLOAD_RATE = args.max_down
    if args.max_up is not None:
        config.SWARM_UPLOAD_RATE = args.max_up
    if args.build and not read_key():
        sys.exit(
            f"error: --build needs your Pirate Face key: get it from {config.API}/settings, then set PIRATEFACE_KEY "
            f"or save it in {KEY_FILE}"
        )
    fleet_dir = fleet_dir_of(args)
    try:
        fleet_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    if not args.build and any(fleet_dir.glob(f"{STAGE}/*/files/*.torrent")):
        from pirateface.work import keep  # imports this module

        keep.finish_listed(fleet_dir)
    try:
        with lock(fleet_dir, exclusive=args.build):
            _run_locked(args, fleet_dir)
    except (DirectoryBusy, Unusable, LoginRefused) as e:
        sys.exit(f"error: {e}")
    except OSError as e:
        if not args.build:
            raise
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")


def _builder(args, fleet_dir, held, handles):
    """What builds queued models with --build, else None. Imported only then: it imports this module."""
    if not args.build:
        return contextlib.nullcontext()
    from pirateface.fleet import builder

    return builder.opened(args, read_key(), fleet_dir, held, handles)


def _run_locked(args, fleet_dir):
    try:
        held = Store(fleet_dir)
        held.load()
    except (OSError, StoreError) as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    node = node_id(fleet_dir)
    name = getattr(args, "name", None)
    client = client_of(args, fleet_dir)
    handles = client.handles
    with reporting(args.stats_dir, fleet_dir, handles) as stats, _builder(args, fleet_dir, held, handles) as builder:
        try:
            if args.budget or args.unrecorded:  # a budget of 0 has no space for them to take
                _handle_unrecorded(fleet_dir, held, args.unrecorded or "ask", builder and builder.keeper.lane)
        except OSError as e:
            sys.exit(f"error: could not clean up the Smart Seeding directory {fleet_dir}: {e}")
        _seed(args, fleet_dir, held, client, stats, node, name, builder)


def _seed(args, fleet_dir, held, client, stats, node, name, builder):
    client.resume(held)
    plan_box = {}
    live = RateSnapshot(client.handles, plan_box)
    heartbeat.send(args.budget, held.entries, live, node, name)  # the first beat, before the first plan
    heartbeat.start(args.budget, held, live, node, name)
    if not args.budget:
        print(
            "[pirateface] smart-seed: --budget 0: nothing is downloaded, and the models built here are not kept. "
            f"Files already in {fleet_dir} stay and are seeded: {len(held.entries)}"
        )
        if stats:
            stats.phase("waiting")
        while True:  # no plan is asked for, so none can fetch or evict anything
            with contextlib.suppress(OSError):
                builder.keeper.room()  # drops what is gone or damaged: a node that takes no jobs checks nothing else
            builder.wait(POLL_SECONDS)
    try:
        current = plan.fetch(args.budget, held.held_roots(), node, name)
    except plan.Unavailable as e:
        sys.exit(f"error: {e}")
    plan_box["plan"] = current
    ui.aligned(
        [
            ("smart-seed", "pledged " + ui.gb(args.budget) + f" in {fleet_dir}"),
            ("plan", f"{len(current.models)} models, {ui.gb(current.allocated_bytes)} allocated"),
            ("holding", f"{len(held.entries)} files"),
            ("client", client.name),
        ]
    )
    _loop(args, fleet_dir, held, current, client, live, plan_box, stats, node, name, builder)


def _loop(args, fleet_dir, held, current, client, live, plan_box, stats, node, name, builder):
    backoff = BACKOFF_START
    wait = builder.wait if builder else time.sleep
    while True:
        try:
            _apply(args.budget, current, fleet_dir, held, client, stats, builder.reserve() if builder else 0)
            if stats:
                stats.phase("refreshing")
            nxt = plan.fetch(args.budget, held.held_roots(), node, name)
        except plan.Unavailable as e:
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            if stats:
                stats.phase("retry", backoff)
            wait(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        except (OSError, RuntimeError) as e:
            # A local failure (disk, manifest): every held file is kept; ask again after a pause.
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            if stats:
                stats.phase("retry", backoff)
            wait(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        backoff = BACKOFF_START
        current = nxt
        plan_box["plan"] = nxt  # the next beat sees the new plan's in-flight files
        heartbeat.send(args.budget, held.entries, live, node, name)  # a beat after every rotation
        delay = POLL_SECONDS * random.uniform(1 - JITTER, 1 + JITTER)
        if stats:
            stats.phase("waiting", delay)
        wait(delay)


def _apply(budget_bytes, current, fleet_dir, held, client, stats=None, reserve=0):
    """One plan applied: prune entries whose files are gone, evict only what frees space for named
    higher-priority files, fetch the missing files, and record what was placed."""
    held.entries = [entry for entry in held.entries if on_disk(fleet_dir, entry)]
    client.keep_seeding(held)
    _demote_unverified(fleet_dir, held, client.handles)
    built = built_here(fleet_dir, held.entries)
    decision = apply.decide(current, held.entries, budget_bytes, fleet_dir, built, reserve)
    if stats:
        stats.begin_plan(len(decision.skipped))
    for entry in decision.evictions:
        _evict(entry, fleet_dir, held, client)
    for job in decision.jobs:
        if stats:
            stats.phase("fetching")
        _fetch(job, held, client, stats)
        held.save()  # a fetch can take hours: a restart must not lose what earlier ones placed
    for repo_id, path, why in decision.skipped:
        print(f"[pirateface] smart-seed: skipped {repo_id} {path}: {why}")
    held.save()


def _ask(prompt, timeout):
    """One line from the terminal, or None when nothing was entered within timeout seconds (or stdin closed).
    A thread rather than select() so it also works on Windows consoles; an unanswered reader thread is a
    daemon and nothing else reads stdin afterwards."""
    box = {}

    def read():
        with contextlib.suppress(EOFError, OSError):
            box["answer"] = input(prompt)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    return box.get("answer")


def _handle_unrecorded(fleet_dir, held, mode, lane=None):
    """Files in the Smart Seeding directory that the manifest does not list (old-layout leftovers, fetches
    cut short before they were recorded). They always count against the budget; this decides whether they
    stay. mode "delete" removes them, "keep" leaves them for the operator to repair, and "ask" (the default)
    asks on a terminal -- Enter deletes -- and keeps them when there is no terminal, or no answer within
    ASK_SECONDS, so an unattended start never deletes anything. lane: this run's own unfinished build, not listed."""
    found = [path for path in unrecorded(fleet_dir, held.entries) if not (lane and path.is_relative_to(lane))]
    if not found:
        return
    total = sum(allocated_bytes(path) for path in found)
    groups = {}
    for path in found:
        parts = path.relative_to(fleet_dir).parts
        key = "/".join(parts[:2]) if len(parts) > 2 and _INFOHASH.fullmatch(parts[0]) else parts[0]
        count, size = groups.get(key, (0, 0))
        groups[key] = (count + 1, size + allocated_bytes(path))
    print(
        f"[pirateface] smart-seed: {len(found)} files ({ui.gb(total)} on disk) in {fleet_dir} are not in the "
        "manifest; they count against the budget and are never evicted:"
    )
    for key, (count, size) in sorted(groups.items()):
        print(f"[pirateface] smart-seed:   {key}: {count} files, {ui.gb(size)}")
    left = {path.parts[-3] for path in fleet_dir.glob(f"{STAGE}/*/files/*.torrent")}
    if mode == "ask" and not left:
        if not sys.stdin.isatty():
            print(
                "[pirateface] smart-seed: kept them (no terminal to ask on); "
                "rerun with --unrecorded delete to free the space"
            )
            return
        answer = _ask(
            f"Delete them? Keep them only to repair them by hand. No answer in {ASK_SECONDS} s keeps them. [Y/n] ",
            ASK_SECONDS,
        )
        if answer is None:
            print(
                f"\n[pirateface] smart-seed: no answer in {ASK_SECONDS} s; kept them. "
                "Rerun with --unrecorded delete to free the space"
            )
            return
        mode = "keep" if answer.strip().lower() in ("n", "no") else "delete"
    if mode != "keep" and left:
        for folder in sorted(left):
            worker = folder.removeprefix("work").removeprefix("-")
            command = f"pf seed --build --name {worker}" if worker else "pf work --seed"
            print(
                "[pirateface] smart-seed: kept them; a submitted model still has to be moved in. "
                f"Run it once first: {command} --budget SIZE --dir {fleet_dir}"
            )
        return
    if mode == "keep":
        print("[pirateface] smart-seed: kept them; they stay counted against the budget")
        return
    removed, freed = remove_unrecorded(fleet_dir, found)
    print(f"[pirateface] smart-seed: deleted {removed} unrecorded files, freeing {ui.gb(freed)}")


def _resume_held(fleet_dir, held, handles):
    """After a restart: add every held torrent back to the session so its files seed again. libtorrent checks
    them in the background, outside any stall timer, and _demote_unverified acts on the result. A torrent the
    site serves no .torrent for is added by magnet without waiting: once a peer sends its metadata, libtorrent
    checks the files on disk and seeds what verifies."""
    repos = {}
    for entry in held.entries:
        if not entry.partial and entry.infohash not in handles and on_disk(fleet_dir, entry):
            repos.setdefault(entry.infohash, entry.repo_id)
    added = 0
    for infohash, repo_id in repos.items():
        try:
            atp = _torrent_params(
                SimpleNamespace(infohash=infohash, repo_id=repo_id), torrent_file(fleet_dir, infohash)
            )
        except FetchError as e:
            print(f"[pirateface] smart-seed: {repo_id}: {e}; not re-added")
            continue
        ti = atp.ti
        if ti is not None:
            try:
                files_in(lt.bdecode(ti.info_section()))
            except Unsafe as e:
                print(f"[pirateface] smart-seed: {repo_id}: {e}; not re-added")
                continue
        atp.save_path = str(torrent_dir(fleet_dir, infohash))
        atp.flags |= lt.torrent_flags.default_dont_download
        h = _get_session().add_torrent(atp)
        handles[infohash] = h
        added += 1
    if added:
        print(f"[pirateface] smart-seed: re-added {added} held torrents; libtorrent is checking their files")


def _file_indexes(ti):
    """{path: index} of a torrent's files, by the path the manifest names."""
    fs = ti.files()
    # A torrent of one file in a folder keeps the folder in what _relative returns.
    return {
        _relative(ti, i).removeprefix(f"{ti.name()}/" if fs.num_files() == 1 else ""): i for i in range(fs.num_files())
    }


def _checked(handle):
    """{path: whether every byte is verified} of a torrent's files, {} until libtorrent has checked them."""
    try:
        st = handle.status()
        if not st.has_metadata or st.state in _CHECKING:
            return {}
        ti, have = handle.torrent_file(), handle.file_progress(lt.torrent_handle.piece_granularity)
        return {path: have[i] >= ti.files().file_size(i) for path, i in _file_indexes(ti).items()}
    except Exception:  # no handle, or one mid-removal
        return {}


def _demote_unverified(fleet_dir, held, handles):
    """Held files whose torrent finished its check without every byte of the file verified become partials, so
    the heartbeat and the plan stop counting them as held until they are whole again."""
    kept, checked = [], {infohash: _checked(h) for infohash, h in handles.items()}
    for entry in held.entries:
        short = not entry.partial and checked.get(entry.infohash, {}).get(entry.path) is False
        try:
            size = allocated_bytes(file_path(fleet_dir, entry)) if short else 0
        except OSError:  # a file gone: the prune on the next cycle handles it
            short = False
        kept.append(dataclasses.replace(entry, partial=True, size_bytes=size) if short else entry)
    held.entries = kept


def _evict(entry, fleet_dir, held, client):
    """Delete one held file the plan named for eviction -- only files this command placed, only inside
    the Smart Seeding directory -- and stop seeding the torrent when its last file is gone."""
    last = not any(other.infohash == entry.infohash for other in held.entries if other is not entry)
    with client.dropping(entry, last):
        if on_disk(fleet_dir, entry):
            file_path(fleet_dir, entry).unlink()
            print(f"[pirateface] smart-seed: evicted {entry.repo_id} {entry.path} ({ui.gb(entry.size_bytes)})")
    held.entries.remove(entry)  # only now: a file that could not be deleted still takes its space


def _record_fetched(held, model, name, placed, partials):
    """Record the files a fetch placed, then its partials, moving each re-recorded file to the end."""
    records = [(file, file.size_bytes, False) for file in placed]
    records.extend((file, size, True) for file, size in partials)
    for file, size_bytes, partial in records:
        held.entries = [
            entry for entry in held.entries if not (entry.infohash == model.infohash and entry.path == file.path)
        ]
        held.entries.append(
            HeldFile(
                path=file.path,
                file_root=file.file_root,
                infohash=model.infohash,
                repo_id=model.repo_id,
                torrent_name=name,
                size_bytes=size_bytes,
                partial=partial,
            )
        )


def _fetch(job, held, client, stats=None):
    """Download one model's missing files, then record them. A model whose bytes did not arrive keeps
    whatever files did: libtorrent re-checks them on the next attempt instead of starting over. Placed
    files are recorded complete; files with partial bytes on disk are recorded as partials so the
    disk budget counts them and they can be evicted like any other held file."""
    model = job.model
    try:
        name, placed = client.fetch(model, job.files)
        partials = ()
        failed = False
    except (FetchError, RuntimeError, TimeoutError, OSError) as e:
        failed = True
        if stats:
            stats.failed(e)
        prefix = "" if isinstance(e, FetchError) else f"{model.repo_id}: "
        print(f"[pirateface] smart-seed: {prefix}{e}; its held files are kept, asking again later")
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
        partials = getattr(e, "partials", ())
    if not name:
        _release_if_unheld(model.infohash, held, client)
        return
    _record_fetched(held, model, name, placed, partials)
    if failed:
        _release_if_unheld(model.infohash, held, client)


def _release_if_unheld(infohash, held, client):
    """Drop a failed fetch's torrent from the session when nothing of it is held. A stalled handle otherwise stays
    for the life of the process with the merkle trees libtorrent allocated for it; the next fetch adds it again."""
    if any(entry.infohash == infohash for entry in held.entries):
        return
    client.release(infohash)

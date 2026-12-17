"""pf smart-seed: the loop. Polls the Smart Seeding plan on a jittered cadence, applies each plan inside the
Smart Seeding directory, and seeds what it holds. The first plan fetch is one-shot -- a missing or failing
endpoint ends the invocation with a clean error -- while a running Smart Seeding node backs off on failures,
keeps every file it holds and deletes nothing when a fetch fails."""

import contextlib
import dataclasses
import random
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from pirateface import config, ui
from pirateface.fleet import apply, heartbeat, plan
from pirateface.fleet.download import FetchError
from pirateface.fleet.session import Session
from pirateface.fleet.store import HeldFile, Store, StoreError, allocated_bytes, file_path, on_disk

POLL_SECONDS = 45 * 60  # the plan is re-asked about every 45 minutes, +/- 25% jitter
JITTER = 0.25
BACKOFF_START = 60  # the first pause after a failed fetch or apply; doubles to the cap
BACKOFF_CAP = 30 * 60


class _RateSnapshot:
    """Live per-file transfer rates and download progress for the heartbeat: asks the client for each held or
    planned torrent's Transfer and maps (infohash, path) to (upload_bps, download_bps) plus a per-file progress in
    [0.0, 1.0], plus the aggregate download rate. A torrent that is not running, or whose transfer cannot be read,
    is just absent from the snapshot. Held files and the selected-but-still-downloading files the current plan
    names are listed; held files win the dedup over plan files. Upload is split equally across the listed files,
    download equally across the still-incomplete ones (0 when all are complete); the remainder lands on the first
    files, so the per-file sums match the torrent totals. The current plan lives in plan_box (a dict with a
    "plan" key), updated by the loop on every rotation."""

    def __init__(self, client, plan_box=None):
        self._client = client
        self._plan_box = plan_box if plan_box is not None else {}
        self._lock = threading.Lock()

    def __call__(self, entries):
        with self._lock:
            current_plan = self._plan_box.get("plan")
        rates = {}
        live_progress = {}
        pending = []
        total_download = 0
        held_by_hash = {}
        for entry in entries:
            held_by_hash.setdefault(entry.infohash, []).append(entry)
        plan_by_hash = {}
        plan_paths = {}
        if current_plan is not None:
            for model in current_plan.models:
                for plan_file in model.files:
                    plan_by_hash.setdefault(model.infohash, []).append(plan_file)
                    plan_paths.setdefault(model.infohash, set()).add(plan_file.path)
        for infohash in dict.fromkeys([*held_by_hash, *plan_by_hash]):
            try:
                transfer = self._client.transfer(infohash)
            except Exception:  # noqa: S112 - a beat must never fail the node
                continue
            if transfer is None:
                continue
            held = []
            seen_paths = set()
            for entry in held_by_hash.get(infohash, []):
                if entry.path in seen_paths:
                    continue
                seen_paths.add(entry.path)
                if entry.path in transfer.files:
                    held.append(entry)
            held_paths = {entry.path for entry in held}
            plan_files = [
                plan_file
                for plan_file in plan_by_hash.get(infohash, [])
                if plan_file.path not in held_paths  # held files win the dedup: a held file is already listed
                and plan_file.path in transfer.files
            ]
            if not held and not plan_files:
                continue
            total_download += transfer.download_bps
            listed = [entry.path for entry in held] + [plan_file.path for plan_file in plan_files]
            base_up, extra_up = divmod(transfer.upload_bps, len(listed))
            up_by_path = {}
            per_file_progress = {}
            incomplete = []
            for path in listed:
                size, done = transfer.files[path]
                p = 1.0 if size == 0 else min(1.0, max(0.0, done / size))
                per_file_progress[path] = p
                if p < 1.0:
                    incomplete.append(path)
            base_down, extra_down = divmod(transfer.download_bps, len(incomplete)) if incomplete else (0, 0)
            down_by_path = {}
            for j, path in enumerate(incomplete):
                down_by_path[path] = base_down + (1 if j < extra_down else 0)
            for k, path in enumerate(listed):
                up_by_path[path] = base_up + (1 if k < extra_up else 0)
            for entry in held:
                key = (infohash, entry.path)
                rates[key] = (up_by_path[entry.path], down_by_path.get(entry.path, 0))
                # a held file the plan does not name is complete and still reports 1.0
                live_progress[key] = (
                    per_file_progress[entry.path] if entry.path in plan_paths.get(infohash, set()) else 1.0
                )
            for plan_file in plan_files:
                key = (infohash, plan_file.path)
                rates[key] = (up_by_path[plan_file.path], down_by_path.get(plan_file.path, 0))
                live_progress[key] = per_file_progress[plan_file.path]
                pending.append(SimpleNamespace(path=plan_file.path, file_root=plan_file.file_root, infohash=infohash))
        return rates, live_progress, total_download, pending


def fleet_dir_of(args):
    """--dir when given, else a dedicated Smart Seeding subdirectory of the CLI's cache directory."""
    return Path(args.dir) if args.dir else Path(config.CACHE_DIR) / "fleet"


def client_of(args, fleet_dir):
    """The client the torrents run in: --client qbittorrent, else pf's own session. Exits with the reason when
    qBittorrent cannot be used."""
    if getattr(args, "client", None) != "qbittorrent":
        return Session(fleet_dir)
    from pirateface.fleet.qbittorrent import QBittorrentSession, Unusable

    try:
        return QBittorrentSession(fleet_dir, max_down=config.SWARM_DOWNLOAD_RATE, max_up=config.SWARM_UPLOAD_RATE)
    except Unusable as e:
        sys.exit(f"error: {e}")


def run(args):
    if args.max_down is not None:
        config.SWARM_DOWNLOAD_RATE = args.max_down
    if args.max_up is not None:
        config.SWARM_UPLOAD_RATE = args.max_up
    fleet_dir = fleet_dir_of(args)
    try:
        fleet_dir.mkdir(parents=True, exist_ok=True)
        held = Store(fleet_dir)
        held.load()
    except (OSError, StoreError) as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    client = client_of(args, fleet_dir)
    _keep_seeding(client, held)  # after a restart, what is held seeds again before the first plan
    plan_box = {}
    live = _RateSnapshot(client, plan_box)
    heartbeat.send(args.budget, held.entries, live)  # the first beat, before the first plan
    heartbeat.start(args.budget, held, live)
    try:
        current = plan.fetch(args.budget, held.held_roots())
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
    _loop(args, fleet_dir, held, current, client, live, plan_box)


def _loop(args, fleet_dir, held, current, client, live, plan_box):
    backoff = BACKOFF_START
    while True:
        try:
            _apply(args.budget, current, fleet_dir, held, client)
            nxt = plan.fetch(args.budget, held.held_roots())
        except plan.Unavailable as e:
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            time.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        except (OSError, RuntimeError) as e:
            # A local failure (disk, manifest): every held file is kept; ask again after a pause.
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            time.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        backoff = BACKOFF_START
        current = nxt
        plan_box["plan"] = nxt  # the next beat sees the new plan's in-flight files
        heartbeat.send(args.budget, held.entries, live)  # a beat after every rotation
        time.sleep(POLL_SECONDS * random.uniform(1 - JITTER, 1 + JITTER))


def _apply(budget_bytes, current, fleet_dir, held, client):
    """One plan applied: prune entries whose files are gone, make sure what is held seeds, evict only what
    frees space for named higher-priority files, fetch the missing files, and record what was placed."""
    held.entries = [entry for entry in held.entries if on_disk(fleet_dir, entry)]
    client.keep_seeding(held.entries)  # a client that cannot be reached: the loop backs off and asks again
    _demote_unverified(fleet_dir, held, client)
    decision = apply.decide(current, held.entries, budget_bytes, fleet_dir)
    for entry in decision.evictions:
        _evict(entry, fleet_dir, held, client)
    for job in decision.jobs:
        _fetch(job, fleet_dir, held, client)
        held.save()  # a fetch can take hours: a restart must not lose what earlier ones placed
    for repo_id, path, why in decision.skipped:
        print(f"[pirateface] smart-seed: skipped {repo_id} {path}: {why}")
    held.save()


def _keep_seeding(client, held):
    """At startup, every held torrent seeds again: the client adds back the ones it lost and checks their files in
    the background, outside any stall timer, and _demote_unverified acts on the result. A client that cannot be
    reached is asked again when the first plan is applied."""
    try:
        client.keep_seeding(held.entries)
    except (OSError, RuntimeError) as e:
        print(f"[pirateface] smart-seed: could not check what {client.name} seeds: {e}", file=sys.stderr)


def _demote_unverified(fleet_dir, held, client):
    """Held files whose torrent finished its check without every byte of the file verified become partials, so
    the heartbeat and the plan stop counting them as held until they are whole again."""
    transfers = {}
    kept = []
    for entry in held.entries:
        if entry.partial:
            kept.append(entry)
            continue
        if entry.infohash not in transfers:
            try:
                transfers[entry.infohash] = client.transfer(entry.infohash)
            except Exception:  # a torrent mid-removal or a client gone: the next cycle asks again
                transfers[entry.infohash] = None
        transfer = transfers[entry.infohash]
        size, done = transfer.files.get(entry.path, (0, 0)) if transfer is not None and transfer.checked else (0, 0)
        short = done < size
        if short:
            with contextlib.suppress(OSError):  # a file gone: the prune on the next cycle handles it
                entry = dataclasses.replace(
                    entry, partial=True, size_bytes=allocated_bytes(file_path(fleet_dir, entry))
                )
        kept.append(entry)
    held.entries = kept


def _evict(entry, fleet_dir, held, client):
    """Delete one held file the plan named for eviction -- only files this command placed, only inside
    the Smart Seeding directory -- and stop seeding the torrent when its last file is gone."""
    held.entries.remove(entry)
    last = not any(other.infohash == entry.infohash for other in held.entries)
    with client.dropping(entry, last):
        if on_disk(fleet_dir, entry):
            file_path(fleet_dir, entry).unlink()
            print(f"[pirateface] smart-seed: evicted {entry.repo_id} {entry.path} ({ui.gb(entry.size_bytes)})")


def _fetch(job, fleet_dir, held, client):
    """Download one model's missing files, then record them. A model whose bytes did not arrive keeps
    whatever files did: libtorrent re-checks them on the next attempt instead of starting over. Placed
    files are recorded complete; files with partial bytes on disk are recorded as partials so the
    disk budget counts them and they can be evicted like any other held file."""
    model = job.model
    try:
        name, placed = client.fetch(model, job.files, fleet_dir)
        partials = ()
        failed = False
    except FetchError as e:
        print(f"[pirateface] smart-seed: {e}; its held files are kept, asking again later")
        failed = True
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
        partials = getattr(e, "partials", ())
    except (RuntimeError, TimeoutError, OSError) as e:
        print(f"[pirateface] smart-seed: {model.repo_id}: {e}; its held files are kept, asking again later")
        failed = True
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
        partials = getattr(e, "partials", ())
    if not name:
        _release_if_unheld(model.infohash, held, client)
        return
    for file in placed:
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
                size_bytes=file.size_bytes,
                partial=False,
            )
        )
    for file, actual in partials:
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
                size_bytes=actual,
                partial=True,
            )
        )
    if failed:
        _release_if_unheld(model.infohash, held, client)


def _release_if_unheld(infohash, held, client):
    """Drop a failed fetch's torrent from the client when nothing of it is held. A stalled handle otherwise stays
    for the life of the process with the merkle trees libtorrent allocated for it; the next fetch adds it again."""
    if any(entry.infohash == infohash for entry in held.entries):
        return
    client.release(infohash)

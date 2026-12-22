"""Smart Seeding in the user's qBittorrent (pf smart-seed --client qbittorrent), over its Web API.

Each plan model is one torrent in qBittorrent, saved to its own folder in the Smart Seeding directory
(<fleet>/<infohash>/, as pf's own session does), tagged TAG, force-started so
qBittorrent's queue never holds it back, and with no share limit so a ratio rule never stops or removes it. Only
the plan's files get a priority; qBittorrent downloads them and seeds them for as long as it runs, also after pf
exits. pf keeps doing everything else: it reads the plan, records what is held, and deletes evicted files itself.

qBittorrent must see the Smart Seeding directory at the same path pf does (not in a container with other mounts,
or on another machine), and pf must be able to delete what it writes there. Both are checked, and pf stops when they
do not hold. pf only ever changes the torrents it tagged that save into this run's directory: a torrent the user
already has, or one of another Smart Seeding directory, is left alone, and that model is skipped.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
import urllib.error
import uuid
from pathlib import Path
from types import SimpleNamespace

import libtorrent as lt

from pirateface import config, ui
from pirateface._internal.key import read_key
from pirateface.client import api
from pirateface.client.files import Unsafe, files_in
from pirateface.fleet.download import (
    DEADLINE_SECONDS,
    MIN_RATE_BPS,
    MIN_RATE_WINDOW,
    FetchError,
    Unusable,
    _partial_size,
    torrent_bytes,
)
from pirateface.fleet.store import file_path, torrent_dir, torrent_file
from pirateface.magnet import _CHECKING
from pirateface.seed.clients import HELP, LoginRefused, QBittorrent
from pirateface.seed.user import SEEDING_TRACKER, SeedError, seeding_tracker

TAG = "pirateface-smart-seed"
MIN_VERSION = (4, 5)  # stopCondition on torrents/add and torrents/export both arrived in 4.5.0
POLL_SECONDS = 1.0
RECHECK_START = 10.0  # how long qBittorrent may take to show that a recheck began
PROBE_SECONDS = 60.0  # how long the check that qBittorrent shares the directory may take
SEE_SECONDS = 10.0  # how long after its first bytes a file may take to show on disk
CHECKING = ("checkingDL", "checkingUP", "checkingResumeData", "moving")
BROKEN = ("error", "missingFiles")
STOPPED = ("pausedDL", "pausedUP", "stoppedDL", "stoppedUP")
# No ratio or seeding-time rule may stop or remove a Smart Seeding torrent: -1 is "no limit" (-2 would be the
# global setting). qBittorrent 5.3 also requires the mode and action on setShareLimits; older versions ignore them.
NO_SHARE_LIMITS = {
    "ratioLimit": -1,
    "seedingTimeLimit": -1,
    "inactiveSeedingTimeLimit": -1,
    "shareLimitsMode": "Default",
    "shareLimitAction": "Default",
}
ADD_OPTIONS = {
    "autoTMM": "false",  # automatic management would move it to a category's folder
    "contentLayout": "Original",  # the torrent's own folder, where the manifest looks
    "useDownloadPath": "false",  # no separate folder for unfinished files
    "tags": TAG,
    **NO_SHARE_LIMITS,
}


def _version(text):
    match = re.match(r"v?(\d+)\.(\d+)", str(text).strip())
    return tuple(int(part) for part in match.groups()) if match else None


def _cannot_delete(path):
    """True when this process may not delete the file: that takes write access to its folder, and in a sticky one
    (/tmp) also owning the file or the folder."""
    folder = path.parent
    if not os.access(folder, os.W_OK | os.X_OK):
        return True
    if os.name == "nt" or not folder.stat().st_mode & 0o1000:
        return False
    return os.geteuid() not in (0, folder.stat().st_uid, path.stat().st_uid)


@contextlib.contextmanager
def _sigterm_unwinds():
    """While a download runs, SIGTERM leaves by the way Ctrl-C does, so the download is stopped in qBittorrent."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    stopping = []

    def stop(signum, _frame):
        stopping.append(signum)
        if len(stopping) == 1:  # a repeat must not cut the way out short
            raise SystemExit(128 + signum)

    before = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


def _with_trackers(data, mine):
    """The .torrent with the site's trackers, and the account's own (mine, or None) alone on the last tier, in place
    of another account's. They go in before the add: qBittorrent does not announce to the account's tracker when it
    is added later. The info dict's bytes are copied as they are, so the infohash stays the same."""
    torrent = lt.bdecode(data)
    tiers = torrent.get(b"announce-list") or [[torrent[b"announce"]] if b"announce" in torrent else []]
    if mine:
        tiers = [[url for url in tier if not SEEDING_TRACKER.fullmatch(url.decode(errors="replace"))] for tier in tiers]
    listed = {url for tier in tiers for url in tier}
    tiers.append([url.encode() for url in api.TRACKERS if url.encode() not in listed])
    if mine:
        tiers.append([mine.encode()])
    tiers = [tier for tier in tiers if tier]
    if tiers:
        torrent[b"announce"], torrent[b"announce-list"] = tiers[0][0], tiers
    info = lt.torrent_info(data).info_section()
    return b"d%se" % b"".join(
        lt.bencode(key) + (info if key == b"info" else lt.bencode(value)) for key, value in sorted(torrent.items())
    )


def _probe_torrent(payload):
    """(.torrent, v1 infohash) of a one-piece file called probe. Private and without trackers: no peer hears of it."""
    size, digest = len(payload), hashlib.sha1(payload).digest()
    info = {b"length": size, b"name": b"probe", b"piece length": size, b"pieces": digest, b"private": 1}
    return lt.bencode({b"info": info}), hashlib.sha1(lt.bencode(info)).hexdigest()


class _Watch:
    """The stall rules pf's own session uses (magnet._wait_download), over qBittorrent's numbers: no new payload
    for STALL_TIMEOUT, an average below MIN_RATE_BPS once MIN_RATE_WINDOW has passed, or the overall deadline. A
    hash check is not a stall: the clocks start again once it ends."""

    def __init__(self, received):
        self.start = self.last_change = time.monotonic()
        self.start_received = self.last_received = received

    def check(self, received, checking):
        now = time.monotonic()
        if checking:
            self.start = self.last_change = now
            self.start_received = self.last_received = received
            return
        if received != self.last_received:
            self.last_received, self.last_change = received, now
        elif now - self.last_change > config.STALL_TIMEOUT:
            raise TimeoutError(f"stalled for {config.STALL_TIMEOUT:.0f}s")
        elapsed = now - self.start
        if elapsed > DEADLINE_SECONDS:
            raise TimeoutError(f"exceeded a {DEADLINE_SECONDS / 3600:.1f} h deadline")
        average = (received - self.start_received) / elapsed if elapsed else 0
        if elapsed > MIN_RATE_WINDOW and average < MIN_RATE_BPS:
            raise TimeoutError(f"averaged {average / 1024:.1f} KiB/s over {elapsed:.0f}s")


def _matches(torrent, infohash):
    """True when qBittorrent's entry is the torrent the plan names by infohash (v1, v2, or v2 cut to 40)."""
    ids = {str(torrent.get(k) or "").casefold() for k in ("hash", "infohash_v1", "infohash_v2")}
    return bool({infohash.casefold(), infohash[:40].casefold()} & ids)


def _relative(name):
    """The paths a plan may use for one of qBittorrent's file names: as given, and inside the torrent's folder."""
    return [name, name.split("/", 1)[1]] if "/" in name else [name]


def _named(entry, paths):
    """True when one of qBittorrent's file entries is one of these plan paths."""
    return any(path in paths for path in _relative(entry["name"].replace("\\", "/")))


def _by_path(files):
    """Plan path -> qBittorrent's file entry (pad files are not listed, so `index` is qBittorrent's own)."""
    found = {}
    for entry in files:
        for path in _relative(entry["name"].replace("\\", "/")):
            found.setdefault(path, entry)
    return found


class _Files:
    """A torrent's file list as libtorrent's torrent_info gives it, from qBittorrent's own (which leaves out pad files)."""

    def __init__(self, rows):
        self.rows = rows

    def name(self):
        return self.rows[0]["name"].split("/", 1)[0]

    def files(self):
        return self

    def num_files(self):
        return len(self.rows)

    def file_path(self, i):
        return self.rows[i]["name"].replace("/", os.sep)

    def file_size(self, i):
        return self.rows[i]["size"]


class _Handle:
    """One torrent in qBittorrent, answering the calls the runner, the heartbeat (rates.py) and --stats-dir (stats.py)
    make on a libtorrent handle. qBittorrent's totals go back to the day it was added; these start at zero when pf
    first sees it, as a handle in pf's own session does."""

    def __init__(self, qbt, row):
        self.qbt, self.hash = qbt, row["hash"]
        self.before = int(row.get("uploaded") or 0), int(row.get("downloaded") or 0)

    def _rows(self):
        return sorted(json.loads(self.qbt.call("torrents/files?hash=" + self.hash)), key=lambda row: row["index"])

    def torrent_file(self):
        return _Files(self._rows())

    def file_progress(self, _flags=0):
        return [int(row.get("progress", 0) * row["size"]) for row in self._rows()]

    def status(self):
        """Raises RuntimeError, as libtorrent does, when the torrent cannot be read."""
        try:
            row = json.loads(self.qbt.call("torrents/info?hashes=" + self.hash))[0]
        except Exception as e:
            raise RuntimeError(f"qBittorrent did not report {self.hash}") from e
        up, down = int(row.get("upspeed") or 0), int(row.get("dlspeed") or 0)
        state = row.get("state", "")
        return SimpleNamespace(
            has_metadata=True,  # always added from a .torrent
            # The progress of a torrent that lost its files means as little as during a check.
            state=_CHECKING[0] if state in CHECKING + BROKEN else state,
            upload_rate=up,
            download_rate=down,
            upload_payload_rate=up,
            download_payload_rate=down,
            all_time_upload=max(0, int(row.get("uploaded") or 0) - self.before[0]),
            all_time_download=max(0, int(row.get("downloaded") or 0) - self.before[1]),
            num_peers=int(row.get("num_seeds") or 0) + int(row.get("num_leechs") or 0),
        )


class QBittorrentSession:
    """Smart Seeding's torrents in qBittorrent. max_down / max_up: bytes per second, 0 for no cap. A download cap
    applies to each torrent (Smart Seeding fetches one model at a time); the upload cap is split across every
    Smart Seeding torrent and rebalanced as they come and go."""

    name = "qBittorrent"

    def __init__(self, fleet_dir, max_down=0, max_up=0, qbt=None):
        self.fleet_dir = Path(fleet_dir)
        self.max_down, self.max_up = max_down or 0, max_up or 0
        self.handles = {}  # plan infohash -> _Handle
        if qbt is None:
            try:
                qbt = QBittorrent()
            except LoginRefused as e:
                raise Unusable(str(e)) from e
            except Exception as e:  # not running, or the Web UI is off
                raise Unusable(f"qBittorrent is not reachable ({HELP})") from e
        self.qbt = qbt
        self.mine = None  # the account's own tracker, once the site named it: a credential, never printed
        self.asked = False
        self.readded = set()  # infohashes added again in this run to carry it
        try:
            self._check_setup()
            self._check_shared()
        except (OSError, RuntimeError, ValueError) as e:
            raise Unusable(f"could not check that qBittorrent can run Smart Seeding: {e}") from e

    # -- the client calls ------------------------------------------------------------------------------------

    def fetch(self, model, files):
        """Download the model's selected files into the Smart Seeding directory, as download.fetch_model does
        in pf's own session. Returns (the torrent's folder name, the files placed); raises FetchError carrying
        torrent_name, placed and partials when this cycle cannot get every byte."""
        new = not self._dir(model.infohash).exists()
        torrent, name = self._ensure(model)
        h, folder = torrent["hash"], self._dir(model.infohash) / name
        by_path = _by_path(self._files(h))
        pairs = []
        for file in files:
            entry = by_path.get(file.path)
            if entry is None:
                print(f"[pirateface] smart-seed: {model.repo_id} has no file {file.path} in its torrent; skipped")
                continue
            pairs.append((file, entry))
        if not pairs:
            raise FetchError(f"{model.repo_id}: none of the plan's files are in its torrent")
        wanted = {entry["index"] for _, entry in pairs}
        # Files of this torrent already complete keep their priority; anything else unfinished is not wanted.
        idle = [e["index"] for e in by_path.values() if e["index"] not in wanted and e.get("progress", 0) < 1]
        total = sum(entry["size"] for _, entry in pairs)
        with _sigterm_unwinds():
            try:
                self._priority(h, idle, 0)
                self._priority(h, wanted, 1)
                self._limit_download(h)
                self._run(h)
                self._recheck_deleted(h, folder, pairs)
                ui.banner(model.repo_id, len(pairs), total, "the Smart Seeding plan")
                self._wait(h, folder, pairs, total)
            except BaseException as e:
                error = self._stopped(h, folder, pairs, f"{model.repo_id}: {e}")
                if isinstance(e, Unusable) and new:
                    # Nothing was in the torrent's folder before this fetch, and pf cannot delete what is there now.
                    with contextlib.suppress(Exception):
                        self.qbt.call("torrents/delete", {"hashes": h, "deleteFiles": "true"})
                if not isinstance(e, Exception) or isinstance(e, (Unusable, LoginRefused)):
                    raise
                raise error from e
        return name, tuple(file for file, _ in pairs)

    def _stopped(self, h, folder, pairs, cause):
        """A fetch ended early (a stall, an error, qBittorrent gone, Ctrl-C): qBittorrent would keep fetching after pf
        stops looking, into bytes nobody records. What is whole stays and is recorded, the rest stops being wanted.
        Returns the FetchError that says what is on disk."""
        try:
            now, state = _by_path(self._files(h)), self._state(h)
        except Exception:  # qBittorrent is gone too (a restart): what it last said stands, and the disk is measured
            now, state = {}, ""
        progress = {file.path: now.get(file.path, entry) for file, entry in pairs}
        with contextlib.suppress(Exception):
            self._priority(h, [e["index"] for e in progress.values() if e.get("progress", 0) < 1], 0)
        placed = tuple(file for file, _ in pairs if progress[file.path].get("progress", 0) >= 1)
        partials = []
        for file, _ in pairs if state not in CHECKING else ():  # bytes still being checked are unknown, not partial
            if file not in placed:
                entry = progress[file.path]
                size = _partial_size(folder / file.path, int(entry.get("progress", 0) * entry["size"]))
                if size > 0:
                    partials.append((file, size))
        error = FetchError(f"{cause}; {len(placed)} of {len(pairs)} files are on disk")
        error.torrent_name = folder.name
        error.placed = placed
        error.partials = tuple(partials)
        return error

    def resume(self, held):
        """At startup: as keep_seeding, but a qBittorrent that cannot be reached is asked again by the first plan."""
        try:
            self.keep_seeding(held)
        except (OSError, RuntimeError) as e:
            print(f"[pirateface] smart-seed: could not check what qBittorrent seeds: {e}", file=sys.stderr)

    def keep_seeding(self, held):
        """Before each plan: every held file's torrent is in qBittorrent and running (re-added if it was removed,
        rechecked if it lost its files, started if stopped); a Smart Seeding torrent nothing is held of is removed
        (its files stay); files no fetch is waiting on stop downloading; the upload cap is rebalanced."""
        self._ask_tracker()
        wanted = {}
        for entry in held.entries:
            if not entry.partial:
                wanted.setdefault(entry.infohash, []).append(entry)
        mine = [t for t in self.qbt.torrents() if self._ours(t)]
        # Claimed up front: a held model whose check fails this time must not lose its torrent below.
        claimed = {t["hash"] for t in mine if any(_matches(t, infohash) for infohash in wanted)}
        for infohash, files in wanted.items():
            try:
                self._keep(infohash, files, claimed)
            except (FetchError, OSError, RuntimeError, ValueError) as e:  # one model never stops the rest
                print(f"[pirateface] smart-seed: could not keep {files[0].repo_id} seeding: {e}")
        for torrent in mine:
            if torrent["hash"] not in claimed:
                with contextlib.suppress(Exception):
                    self.qbt.remove(torrent["hash"])
        for infohash in [k for k, handle in self.handles.items() if handle.hash not in claimed]:
            self.handles.pop(infohash, None)  # in place: --stats-dir reads this dict
        self._limit_uploads()

    @contextlib.contextmanager
    def dropping(self, entry, last):
        """Around deleting one held file: the last file of a torrent takes the torrent out of qBittorrent first
        (keeping files). Otherwise the file stops being wanted, the torrent stops so nothing reads the file while
        it goes, and afterwards it starts again and rechecks, so qBittorrent knows those pieces are gone."""
        path = file_path(self.fleet_dir, entry)
        if path.is_file() and _cannot_delete(path):
            raise Unusable(self._not_deletable(path))
        torrent = self._find(entry.infohash)
        if torrent is None or not self._ours(torrent):
            yield
            return
        h = torrent["hash"]
        if last:
            self._drop(entry.infohash, h)
            yield
            return
        found = _by_path(self._files(h)).get(entry.path)
        if found is not None:
            self._priority(h, [found["index"]], 0)
        self.qbt.stop(h)
        try:
            yield
        finally:
            self._run(h)
            self.qbt.call("torrents/recheck", {"hashes": h})

    def release(self, infohash):
        torrent = self._find(infohash)
        if torrent is not None and self._ours(torrent):
            self._drop(infohash, torrent["hash"])
        self.handles.pop(infohash, None)

    # -- setup -----------------------------------------------------------------------------------------------

    def _check_setup(self):
        """Refuse a qBittorrent that cannot do this: older than 4.5, or renaming unfinished files (.!qB), which
        would leave partial files where pf does not see them. Every other setting that matters is set per
        torrent when it is added (save path, layout, no incomplete-files folder, no share limit, force start)."""
        version = _version(self.qbt.call("app/version"))
        if version is not None and version < MIN_VERSION:
            raise Unusable(f"Smart Seeding needs qBittorrent 4.5 or later; this one is {version[0]}.{version[1]}")
        prefs = json.loads(self.qbt.call("app/preferences"))
        if prefs.get("incomplete_files_ext"):
            raise Unusable(
                "qBittorrent renames unfinished files (.!qB), so pf could not count or evict them. Turn off "
                "Options > Downloads > Append .!qB extension to incomplete files, then run this again"
            )
        if read_key():
            try:
                self.qbt.ensure_announce_all()
            except SeedError as e:
                print(f"[pirateface] smart-seed: {e}; seeding does not count on your account until that is turned on")

    def _check_shared(self):
        """Refuse a qBittorrent that does not read this directory: held models would be downloaded again, whole, where
        pf cannot see them. It is given a small file pf writes here to check, as a torrent of its own."""
        folder = self.fleet_dir.resolve() / f".probe-{uuid.uuid4().hex}"
        payload = os.urandom(16 * 1024)
        data, v1 = _probe_torrent(payload)
        try:
            folder.mkdir()
            (folder / "probe").write_bytes(payload)
            self.qbt.add(data, folder, paused=True, stopped=True, options=ADD_OPTIONS)
            h = self.qbt._wait_for_added([v1])["hash"]
            self.qbt.call("torrents/recheck", {"hashes": h})
            shared = self.qbt._wait_for_recheck(h, [v1], PROBE_SECONDS)
            # Still waiting behind another torrent's check: not known. A fetch looks again at its first bytes.
            busy = not shared and self._state(h) in CHECKING
        finally:
            with contextlib.suppress(Exception):
                self.qbt.remove(v1)
            shutil.rmtree(folder, ignore_errors=True)
        if not shared and not busy:
            raise Unusable(self._not_shared())

    def _not_shared(self):
        return (
            f"qBittorrent does not use the same {self.fleet_dir} as pf, so its files would go where pf cannot count or "
            "delete them. In a container, mount the folder at the same path; on this machine, let qBittorrent's user "
            "read and write it. It cannot be on another machine"
        )

    @staticmethod
    def _not_deletable(path):
        return (
            f"pf may not delete {path}, which qBittorrent wrote, so it could not keep to the budget. Run qBittorrent "
            "as the same user as pf, or give pf's user write access to the folders qBittorrent creates"
        )

    def _ask_tracker(self):
        """Find the account's tracker, asking again each cycle until the site names it. Without a key, nothing."""
        if self.mine or not read_key():
            return
        self.mine = seeding_tracker()
        if self.mine:
            print("[pirateface] smart-seed: qBittorrent announces to your account's tracker")
        elif not self.asked:
            print(
                "[pirateface] smart-seed: no account tracker from Pirate Face, so no seeding points yet; asking again"
            )
        self.asked = True

    # -- torrents --------------------------------------------------------------------------------------------

    def _ours(self, torrent):
        """Tagged by pf when it was added (the tag is part of the add itself), and saving into a folder of this Smart
        Seeding directory. The tag alone is also on the torrents of another directory's run, or set by the user; the
        folder alone may hold the user's own torrents. Neither is pf's to change or remove."""
        tags = {tag.strip() for tag in str(torrent.get("tags") or "").split(",")}
        saved = str(torrent.get("save_path") or "")
        return TAG in tags and bool(saved) and Path(saved).resolve().parent == self.fleet_dir.resolve()

    def _dir(self, infohash):
        """The torrent's own save path, where pf's own session saves it too."""
        return torrent_dir(self.fleet_dir, infohash)

    def _misplaced(self, torrent, infohash):
        """True when one of pf's torrents saves into another torrent's folder: the plan named a hybrid by its other
        hash before. Removed (files kept) and added again, it rechecks the files where pf keeps them."""
        return Path(torrent["save_path"]).resolve() != self._dir(infohash).resolve()

    def _find(self, infohash):
        """qBittorrent's entry for the plan's infohash, or None. A hybrid or v2 torrent's id in qBittorrent is
        its v2 hash cut to 40 digits, which a plan naming the v1 hash does not show: one filtered query first, the
        whole list only when it finds nothing."""
        if handle := self.handles.get(infohash):
            rows = json.loads(self.qbt.call("torrents/info?hashes=" + handle.hash))
            if rows:
                return rows[0]
            self.handles.pop(infohash, None)
        ids = (infohash, infohash[:40])
        torrent = self.qbt.find_by_hash(*ids) or self.qbt.find(*ids)
        if torrent is not None:
            self.handles[infohash] = _Handle(self.qbt, torrent)
        return torrent

    def _files(self, h):
        return json.loads(self.qbt.call("torrents/files?hash=" + h))

    def _state(self, h):
        rows = json.loads(self.qbt.call("torrents/info?hashes=" + h))
        return rows[0].get("state", "") if rows else ""

    def _ensure(self, model):
        """(qBittorrent's entry, the torrent's folder name) for the model, adding it when qBittorrent lacks it.
        A torrent that is not this run's is left alone: FetchError, nothing changed."""
        torrent = self._find(model.infohash)
        if torrent is not None:
            if not self._ours(torrent):
                raise FetchError(
                    f"{model.repo_id}: qBittorrent already has this torrent, saving to "
                    f"{torrent.get('save_path') or 'another folder'}; Smart Seeding leaves it alone"
                )
            if not self._misplaced(torrent, model.infohash):
                return torrent, self._name(torrent["hash"])
            return self._add(model.repo_id, model.infohash, replacing=torrent["hash"])
        return self._add(model.repo_id, model.infohash)

    def _drop(self, infohash, h):
        """Take a torrent out of qBittorrent, keeping its files."""
        self.qbt.remove(h)
        self.handles.pop(infohash, None)

    def _name(self, h):
        """The torrent's folder name under the save path, from its own metadata."""
        info = lt.bdecode(self.qbt.export(h))[b"info"]
        return info[b"name"].decode()

    def _add(self, repo_id, infohash, replacing=None):
        """Add the model's torrent stopped, with nothing downloaded yet. Its file list passes the same refusal every
        download path uses before it is added. replacing: the id of its entry in qBittorrent, removed first (files
        kept). A model without a .torrent is skipped."""
        data = self._site_torrent(repo_id, infohash)
        if data is None:
            raise FetchError(f"{repo_id}: the site has no .torrent for it, which qBittorrent needs; skipped")
        info = lt.bdecode(data)[b"info"]
        try:
            files_in(info)
        except Unsafe as e:
            raise FetchError(f"{repo_id}: {e}") from e
        hashes = lt.torrent_info(data).info_hashes()
        ids = [str(hashes.v1), str(hashes.v2), str(hashes.v2)[:40]]
        if replacing:
            self._drop(infohash, replacing)
            deadline = time.monotonic() + 10
            while self.qbt.find_by_hash(*ids) and time.monotonic() < deadline:  # removed in the background
                time.sleep(0.2)
        options = {**ADD_OPTIONS, **({"dlLimit": self.max_down} if self.max_down else {})}
        folder = self._dir(infohash).resolve()
        try:
            data = _with_trackers(data, self.mine)
            ids += self.qbt.add(data, folder, paused=True, stopped=True, options=options)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"qBittorrent did not take the torrent (HTTP {e.code})") from None
        torrent = self.qbt._wait_for_added(ids)
        h = torrent["hash"]
        self.handles[infohash] = _Handle(self.qbt, torrent)
        try:
            # Again for a qBittorrent that ignores them on torrents/add.
            self.qbt.call("torrents/setShareLimits", {"hashes": h, **NO_SHARE_LIMITS})
            self._limit_uploads()
        except BaseException:
            with contextlib.suppress(Exception):
                self._drop(infohash, h)
            raise
        return torrent, info[b"name"].decode()

    def _site_torrent(self, repo_id, infohash):
        """The .torrent of exactly this infohash: the one saved for a model built here, else the site's, else None."""
        data = torrent_bytes(
            SimpleNamespace(infohash=infohash, repo_id=repo_id), torrent_file(self.fleet_dir, infohash)
        )
        if not data:
            return None
        try:
            hashes = lt.torrent_info(data).info_hashes()
        except RuntimeError:
            return None
        if str(hashes.v1) == infohash or (hashes.has_v2() and str(hashes.v2) == infohash):
            return data
        return None

    def _keep(self, infohash, files, claimed):
        """One held model's torrent in qBittorrent, running, wanting only its held files."""
        torrent = self._find(infohash)
        if torrent is not None and not self._ours(torrent):
            return  # the user's own copy of the torrent: theirs to run
        added = torrent is None or self._misplaced(torrent, infohash) or self._lacks_tracker(torrent, infohash)
        if added:
            torrent, _ = self._add(files[0].repo_id, infohash, replacing=torrent and torrent["hash"])
        h = torrent["hash"]
        claimed.add(h)
        held_paths = {entry.path for entry in files}
        listed = self._files(h)
        # Held files are wanted (a recheck that finds one damaged repairs it); unfinished others are not:
        # they are the leftovers of a fetch pf stopped looking at, and no budget counts them.
        idle = [e for e in listed if not _named(e, held_paths) and e.get("progress", 0) < 1 and e.get("priority", 1)]
        self._priority(h, [e["index"] for e in idle], 0)
        if added:
            self._priority(h, [e["index"] for e in listed if _named(e, held_paths)], 1)
            print(f"[pirateface] smart-seed: added {files[0].repo_id} to qBittorrent; it checks the held files")
        if torrent.get("state") in BROKEN:
            self._run(h)
            self.qbt.call("torrents/recheck", {"hashes": h})
            print(f"[pirateface] smart-seed: {files[0].repo_id} lost files in qBittorrent; rechecking it")
        elif added or torrent.get("state") in STOPPED or not torrent.get("force_start"):
            self._run(h)

    def _lacks_tracker(self, torrent, infohash):
        """True, once per run, for a torrent added before the account's tracker was known, or for another account."""
        if not self.mine or infohash in self.readded or self.mine in self.qbt.trackers(torrent["hash"]):
            return False
        self.readded.add(infohash)
        return True

    # -- small calls -----------------------------------------------------------------------------------------

    def _priority(self, h, indices, priority):
        ids = "|".join(str(i) for i in sorted(set(indices)))
        if ids:
            self.qbt.call("torrents/filePrio", {"hash": h, "id": ids, "priority": priority})

    def _run(self, h):
        """Start in forced mode: qBittorrent's queue limits never hold a Smart Seeding torrent back."""
        self.qbt.call("torrents/setForceStart", {"hashes": h, "value": "true"})

    def _limit_download(self, h):
        self.qbt.call("torrents/setDownloadLimit", {"hashes": h, "limit": self.max_down})

    def _limit_uploads(self):
        mine = [t["hash"] for t in self.qbt.torrents() if self._ours(t)]
        if mine:
            limit = max(1, self.max_up // len(mine)) if self.max_up else 0
            self.qbt.call("torrents/setUploadLimit", {"hashes": "|".join(mine), "limit": limit})

    def _recheck_deleted(self, h, folder, pairs):
        """qBittorrent still counts the bytes of a file deleted behind its back (by hand, or by --unrecorded delete)
        and would call it complete. Recheck, and return once the check shows, so _wait sees real progress."""
        gone = {f.path: e.get("progress", 0) for f, e in pairs if e["size"] and not (folder / f.path).is_file()}
        gone = {path: progress for path, progress in gone.items() if progress > 0}
        if not gone:
            return
        self.qbt.call("torrents/recheck", {"hashes": h})
        deadline = time.monotonic() + RECHECK_START
        while time.monotonic() < deadline and self._state(h) not in CHECKING:
            now = _by_path(self._files(h))
            if any(path in now and now[path].get("progress", 0) < progress for path, progress in gone.items()):
                return
            time.sleep(min(0.25, POLL_SECONDS))

    def _wait(self, h, folder, pairs, total):
        """Block until every wanted file is complete, with the stall rules of pf's own session. Each file is looked at
        as soon as it is on disk: one pf cannot see or delete is Unusable, before the rest is downloaded."""
        bar = ui.repo_progress(folder.name)
        watch = first_bytes = None
        unseen = {folder / file.path for file, _ in pairs}
        try:
            while True:
                rows = json.loads(self.qbt.call("torrents/info?hashes=" + h))
                if not rows:
                    raise RuntimeError("the torrent was removed from qBittorrent")
                row = rows[0]
                by_path = _by_path(self._files(h))
                current = [by_path.get(file.path, entry) for file, entry in pairs]
                done = sum(min(e["size"], int(e.get("progress", 0) * e["size"])) for e in current)
                files_done = sum(e.get("progress", 0) >= 1 for e in current)
                for path in [path for path in unseen if path.is_file()]:
                    if _cannot_delete(path):
                        raise Unusable(self._not_deletable(path))
                    unseen.discard(path)
                if done and len(unseen) == len(pairs):
                    first_bytes = first_bytes or time.monotonic()
                    if time.monotonic() - first_bytes > SEE_SECONDS:
                        raise Unusable(self._not_shared())
                elif files_done == len(current):
                    return
                state = row.get("state", "")
                if state in BROKEN:
                    raise RuntimeError(f"qBittorrent reports {state} (its log says why)")
                received = int(row.get("downloaded") or 0)
                watch = watch or _Watch(received)
                watch.check(received, state in CHECKING)
                bar.total, bar.n = total, done
                ui.set_status(
                    bar,
                    f"{files_done}/{len(current)} files · {done / 1e6:.1f}/{total / 1e6:.1f} MB · "
                    f"{int(row.get('dlspeed') or 0) / 1e6:.1f} MB/s",
                )
                time.sleep(POLL_SECONDS)
        finally:
            bar.close()

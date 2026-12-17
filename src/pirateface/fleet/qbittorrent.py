"""Smart Seeding in the user's qBittorrent (pf smart-seed --client qbittorrent), over its Web API.

Each plan model is one torrent in qBittorrent, saved to its own folder in the Smart Seeding directory
(<fleet>/<infohash>/, as pf's own session does), tagged TAG, force-started so
qBittorrent's queue never holds it back, and with no share limit so a ratio rule never stops or removes it. Only
the plan's files get a priority; qBittorrent downloads them and seeds them for as long as it runs, also after pf
exits. pf keeps doing everything else: it reads the plan, records what is held, and deletes evicted files itself.

qBittorrent must see the Smart Seeding directory at the same path pf does (not in a container with other mounts,
or on another machine). pf only ever changes torrents it tagged: a torrent the user already has is left alone, and
that model is skipped.
"""

import contextlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import uuid
from pathlib import Path
from types import SimpleNamespace

import libtorrent as lt

from pirateface import config, ui
from pirateface.client import api
from pirateface.client.files import Unsafe, files_in
from pirateface.fleet.download import (
    DEADLINE_SECONDS,
    MIN_RATE_BPS,
    MIN_RATE_WINDOW,
    FetchError,
    _magnet,
    _partial_size,
    torrent_bytes,
)
from pirateface.fleet.store import torrent_dir, torrent_file
from pirateface.magnet import _CHECKING
from pirateface.seed.clients import HELP, LoginRefused, QBittorrent
from pirateface.seed.clients.qbittorrent import _field, _multipart_body

TAG = "pirateface-smart-seed"
MIN_VERSION = (4, 5)  # stopCondition on torrents/add and torrents/export both arrived in 4.5.0
POLL_SECONDS = 1.0
RECHECK_START = 10.0  # how long qBittorrent may take to show that a recheck began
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


class Unusable(Exception):
    """qBittorrent cannot run Smart Seeding: not reachable, refused the login, too old, or set up in a way that
    would put files where pf does not look for them."""


def _version(text):
    match = re.match(r"v?(\d+)\.(\d+)", str(text).strip())
    return tuple(int(part) for part in match.groups()) if match else None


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
            has_metadata=state not in ("metaDL", "forcedMetaDL"),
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
        self._check_setup()

    # -- the client calls ------------------------------------------------------------------------------------

    def fetch(self, model, files):
        """Download the model's selected files into the Smart Seeding directory, as download.fetch_model does
        in pf's own session. Returns (the torrent's folder name, the files placed); raises FetchError carrying
        torrent_name, placed and partials when this cycle cannot get every byte."""
        torrent, name = self._ensure(model)
        by_path = _by_path(self._files(torrent["hash"]))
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
        self._priority(torrent["hash"], idle, 0)
        self._priority(torrent["hash"], wanted, 1)
        self._limit_download(torrent["hash"])
        self._run(torrent["hash"])
        self._recheck_deleted(torrent["hash"], self._dir(model.infohash) / name, pairs)
        total = sum(entry["size"] for _, entry in pairs)
        ui.banner(model.repo_id, len(pairs), total, "the Smart Seeding plan")
        try:
            self._wait(torrent["hash"], name, pairs, total)
        except BaseException as e:
            # A stall, an error, or Ctrl-C: qBittorrent would keep fetching after pf stops looking, into bytes
            # nobody records. Whatever is whole stays and is recorded; the rest stops being wanted.
            try:
                fresh = _by_path(self._files(torrent["hash"]))
            except Exception:  # qBittorrent gone too: what was last seen stands, and the first error is raised
                fresh = {}
            progress = {file.path: fresh.get(file.path, entry) for file, entry in pairs}
            unfinished = [e["index"] for e in progress.values() if e.get("progress", 0) < 1]
            with contextlib.suppress(Exception):
                self._priority(torrent["hash"], unfinished, 0)
            if not isinstance(e, (RuntimeError, TimeoutError)):
                raise
            placed = tuple(file for file, _ in pairs if progress[file.path].get("progress", 0) >= 1)
            partials, state = [], CHECKING[0]
            with contextlib.suppress(Exception):
                state = self._state(torrent["hash"])
            if fresh and state not in CHECKING:  # bytes still being checked are unknown, not partial
                for file, _ in pairs:
                    if file not in placed:
                        entry = progress[file.path]
                        verified = int(entry.get("progress", 0) * entry["size"])
                        size = _partial_size(self._dir(model.infohash) / name / file.path, verified)
                        if size > 0:
                            partials.append((file, size))
            error = FetchError(f"{model.repo_id}: {e}; {len(placed)} of {len(pairs)} files are on disk")
            error.torrent_name = name
            error.placed = placed
            error.partials = tuple(partials)
            raise error from e
        placed = tuple(file for file, _ in pairs)
        if not any((self._dir(model.infohash) / name / file.path).is_file() for file in placed):
            raise FetchError(
                f"{model.repo_id}: qBittorrent says the files are complete, but they are not in {self.fleet_dir}. "
                "qBittorrent must see the Smart Seeding directory at the same path (not a container or another "
                "machine); its torrent is left in qBittorrent"
            )
        return name, placed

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

    # -- torrents --------------------------------------------------------------------------------------------

    @staticmethod
    def _ours(torrent):
        """Tagged by pf when it was added (the tag is part of the add itself). Never judged by save path: a
        --dir shared with other downloads must not make the user's own torrents pf's to remove."""
        return TAG in {tag.strip() for tag in str(torrent.get("tags") or "").split(",")}

    def _dir(self, infohash):
        """The torrent's own save path, where pf's own session saves it too."""
        return torrent_dir(self.fleet_dir, infohash)

    def _misplaced(self, torrent, infohash):
        """True when qBittorrent saves one of pf's torrents anywhere but its own folder: an older layout, or a
        move by hand. Removed (files kept) and added again, it rechecks the files where pf keeps them."""
        saved = str(torrent.get("save_path") or "")
        return not saved or Path(saved).resolve() != self._dir(infohash).resolve()

    def _find(self, infohash, *ids):
        """qBittorrent's entry for the plan's infohash, or None. A hybrid or v2 torrent's id in qBittorrent is
        its v2 hash cut to 40 digits, which a plan naming the v1 hash does not show: ids are the torrent's other
        hashes when they are known. One filtered query first; the whole list only when it finds nothing."""
        if handle := self.handles.get(infohash):
            rows = json.loads(self.qbt.call("torrents/info?hashes=" + handle.hash))
            if rows:
                return rows[0]
            self.handles.pop(infohash, None)
        ids = (infohash, infohash[:40], *ids)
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
        A torrent the user has outside the Smart Seeding directory is theirs: FetchError, nothing changed."""
        torrent = self._find(model.infohash)
        if torrent is not None:
            if not self._ours(torrent):
                raise FetchError(
                    f"{model.repo_id}: qBittorrent already has this torrent, saving to "
                    f"{torrent.get('save_path') or 'another folder'}; Smart Seeding leaves it alone"
                )
            if not self._misplaced(torrent, model.infohash):
                return torrent, self._name(torrent["hash"])
            self._drop(model.infohash, torrent["hash"])
        return self._add(model.repo_id, model.infohash)

    def _drop(self, infohash, h):
        """Take a torrent out of qBittorrent, keeping its files."""
        self.qbt.remove(h)
        self.handles.pop(infohash, None)

    def _name(self, h):
        """The torrent's folder name under the save path, from its own metadata."""
        info = lt.bdecode(self.qbt.export(h))[b"info"]
        return info[b"name"].decode()

    def _add(self, repo_id, infohash):
        """Add the model's torrent stopped, with nothing wanted yet: the site's .torrent when it is listed there
        (its file list and commit-pinned web seed are known at once), else the magnet, stopped as soon as a peer
        sends the file list. Either way the file list passes the same refusal every download path uses before
        any byte moves; a refused one is removed again."""
        data = self._site_torrent(repo_id, infohash)
        ids = ()
        if data is not None:
            try:
                info = lt.bdecode(data)[b"info"]
                files_in(info)
            except Unsafe as e:
                raise FetchError(f"{repo_id}: {e}") from e
            hashes = lt.torrent_info(data).info_hashes()
            if hashes.has_v2():
                ids = (str(hashes.v1), str(hashes.v2), str(hashes.v2)[:40])
            self._post_add(infohash, torrent=data, stopped=True)
        else:
            trackers = "".join("&tr=" + urllib.parse.quote(url, safe="") for url in api.TRACKERS)
            self._post_add(infohash, url=_magnet(infohash) + trackers, stop_condition="MetadataReceived")
        torrent = self._wait_for(infohash, repo_id, ids)
        h = torrent["hash"]
        try:
            self.qbt.call("torrents/addTags", {"hashes": h, "tags": TAG})
            if data is None:
                self._wait_metadata(h, repo_id)
                info = lt.bdecode(self.qbt.export(h))[b"info"]
                files_in(info)
            self.qbt.call("torrents/addTrackers", {"hash": h, "urls": "\n".join(api.TRACKERS)})
            # Again for a qBittorrent that ignores them on torrents/add.
            self.qbt.call("torrents/setShareLimits", {"hashes": h, **NO_SHARE_LIMITS})
            self._limit_uploads()
        except Unsafe as e:
            self._drop(infohash, h)
            raise FetchError(f"{repo_id}: {e}") from e
        except BaseException:
            with contextlib.suppress(Exception):
                self.qbt.remove(h)
            self.handles.pop(infohash, None)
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

    def _post_add(self, infohash, torrent=None, url=None, stopped=False, stop_condition=None):
        b = uuid.uuid4().hex
        options = {
            "savepath": str(self._dir(infohash).resolve()),
            "autoTMM": "false",  # automatic management would move it to a category's folder
            "contentLayout": "Original",  # the torrent's own folder, where the manifest looks
            "useDownloadPath": "false",  # no separate folder for unfinished files
            "tags": TAG,
            **NO_SHARE_LIMITS,
        }
        if stopped:
            options.update(paused="true", stopped="true")  # qBittorrent v4 reads paused, v5 reads stopped
        if stop_condition:
            options.update(stopCondition=stop_condition)
        if self.max_down:
            options["dlLimit"] = str(self.max_down)
        fields = [(_field(b, key), f"{value}\r\n") for key, value in options.items()]
        if url:
            fields.append((_field(b, "urls"), f"{url}\r\n"))
        if torrent:
            fields.append(
                (_field(b, "torrents", filename="model.torrent", content_type="application/x-bittorrent"), torrent)
            )
        try:
            answer = self.qbt.call(
                "torrents/add", body=_multipart_body(b, fields), content_type=f"multipart/form-data; boundary={b}"
            ).strip()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"qBittorrent did not take the torrent (HTTP {e.code})") from None
        if answer == "Fails.":
            raise RuntimeError("qBittorrent did not take the torrent")

    def _wait_for(self, infohash, repo_id, ids=(), timeout=30):
        deadline = time.monotonic() + timeout
        while (torrent := self._find(infohash, *ids)) is None:
            if time.monotonic() > deadline:
                raise FetchError(f"{repo_id}: qBittorrent did not report the added torrent")
            time.sleep(0.5)
        return torrent

    def _wait_metadata(self, h, repo_id):
        deadline = time.monotonic() + config.METADATA_TIMEOUT
        while not self._files(h):
            if time.monotonic() > deadline:
                raise FetchError(f"{repo_id}: no peer sent the file list in time")
            time.sleep(0.5)

    def _keep(self, infohash, files, claimed):
        """One held model's torrent in qBittorrent, running, wanting only its held files."""
        torrent = self._find(infohash)
        if torrent is not None and not self._ours(torrent):
            return  # the user's own copy of the torrent: theirs to run
        if torrent is not None and self._misplaced(torrent, infohash):
            self._drop(infohash, torrent["hash"])
            torrent = None
        added = torrent is None
        if added:
            torrent, _ = self._add(files[0].repo_id, infohash)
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

    def _wait(self, h, name, pairs, total):
        """Block until every wanted file is complete, with the stall rules of pf's own session."""
        bar = ui.repo_progress(name)
        watch = None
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
                if files_done == len(current):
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

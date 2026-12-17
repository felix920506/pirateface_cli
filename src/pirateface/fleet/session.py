"""Where Smart Seeding's torrents run: pf's own libtorrent session (Session, the default) or the user's qBittorrent
over its Web API (fleet/qbittorrent.py). The runner talks to either through the same five calls:

    fetch(model, files, fleet_dir) -> (torrent name, files placed); raises download.FetchError
    keep_seeding(entries)          -> every held file's torrent seeds: at startup and before each plan is applied
    dropping(entry, last)          -> a context manager around deleting one held file's bytes
    release(infohash)              -> stop seeding a torrent nothing is held of
    transfer(infohash)             -> a Transfer for the heartbeat, or None when the torrent is not running
"""

import contextlib
from dataclasses import dataclass, field
from types import SimpleNamespace

import libtorrent as lt

from pirateface.client.files import Unsafe, _relative, files_in, real_files
from pirateface.client.torrent.session import _get_session
from pirateface.fleet.download import FetchError, _torrent_params, fetch_model
from pirateface.fleet.store import on_disk, torrent_dir
from pirateface.magnet import _CHECKING


@dataclass(frozen=True)
class Transfer:
    """One torrent's live rates (bytes per second) and, by path inside the torrent, (size, bytes verified).
    checked is False while the client is still checking the files on disk, or has no file list yet: the bytes
    verified are not final then."""

    upload_bps: int
    download_bps: int
    files: dict = field(default_factory=dict)
    checked: bool = True


class Session:
    """pf's own libtorrent session. Its torrents seed only while pf smart-seed runs. `handles` maps each model's
    infohash to its open handle, so several plan models on one swarm share it."""

    name = "pf's own BitTorrent session"

    def __init__(self, fleet_dir):
        self.fleet_dir = fleet_dir
        self.handles = {}

    def fetch(self, model, files, fleet_dir):
        return fetch_model(model, files, fleet_dir, self.handles)

    def keep_seeding(self, entries):
        """Add every held torrent without a handle back to the session, so its files seed again after a restart.
        libtorrent checks them in the background; no file is downloaded until a fetch asks for it. A torrent the
        site serves no .torrent for is added by magnet without waiting: once a peer sends its metadata,
        libtorrent checks the files on disk and seeds what verifies."""
        repos = {}
        for entry in entries:
            if not entry.partial and entry.infohash not in self.handles and on_disk(self.fleet_dir, entry):
                repos.setdefault(entry.infohash, entry.repo_id)
        added = 0
        for infohash, repo_id in repos.items():
            try:
                atp = _torrent_params(SimpleNamespace(infohash=infohash, repo_id=repo_id))
            except FetchError as e:
                print(f"[pirateface] smart-seed: {repo_id}: {e}; not re-added")
                continue
            if atp.ti is not None:
                try:
                    files_in(lt.bdecode(atp.ti.info_section()))
                except Unsafe as e:
                    print(f"[pirateface] smart-seed: {repo_id}: {e}; not re-added")
                    continue
            atp.save_path = str(torrent_dir(self.fleet_dir, infohash))
            atp.flags |= lt.torrent_flags.default_dont_download
            self.handles[infohash] = _get_session().add_torrent(atp)
            added += 1
        if added:
            print(f"[pirateface] smart-seed: re-added {added} held torrents; libtorrent is checking their files")

    @contextlib.contextmanager
    def dropping(self, entry, last):
        if last:
            self.release(entry.infohash)
        yield

    def release(self, infohash):
        handle = self.handles.pop(infohash, None)
        if handle is not None:
            with contextlib.suppress(Exception):
                _get_session().remove_torrent(handle)

    def transfer(self, infohash):
        handle = self.handles.get(infohash)
        if handle is None:
            return None
        status = handle.status()
        if not status.has_metadata:
            return Transfer(int(status.upload_rate), int(status.download_rate), checked=False)
        torrent = handle.torrent_file()
        sizes = torrent.files()
        progress = handle.file_progress(lt.torrent_handle.piece_granularity)
        files = {_relative(torrent, i): (sizes.file_size(i), progress[i]) for i in real_files(sizes)}
        return Transfer(int(status.upload_rate), int(status.download_rate), files, status.state not in _CHECKING)

"""#405: after a restart, held files are back in the session and checked; a failed check demotes the file."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface.client.files import _file_index
from pirateface.fleet import runner, session
from pirateface.fleet.store import HeldFile, Store


def _held(infohash, name="Name", path="x.bin", size=4, partial=False, repo="org/Name"):
    return HeldFile(
        path=path, file_root="", infohash=infohash, repo_id=repo, torrent_name=name, size_bytes=size, partial=partial
    )


def _make_torrent(root, payload):
    """A real torrent named Name with x.bin and config.json inside: (bencoded .torrent, v1 infohash)."""
    src = root / "src" / "Name"
    src.mkdir(parents=True)
    (src / "x.bin").write_bytes(payload)
    (src / "config.json").write_bytes(b"{}")  # two files, like every real listing
    fs = lt.file_storage()
    lt.add_files(fs, str(src))
    ct = lt.create_torrent(fs)
    lt.set_piece_hashes(ct, str(src.parent))
    data = lt.bencode(ct.generate())
    return data, str(lt.torrent_info(data).info_hashes().v1)


class ResumeHeldTests(unittest.TestCase):
    """#405: after a restart, held files are back in the session and checked; a failed check demotes the file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.fleet = Path(self.tmp.name) / "fleet"
        self.payload = bytes(range(256)) * 400
        self.data, self.ih = _make_torrent(Path(self.tmp.name), self.payload)
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.parent.mkdir(parents=True)
        target.write_bytes(self.payload)
        self.held = Store(self.fleet)
        self.held.entries = [_held(self.ih, size=len(self.payload))]
        self.client = session.Session(self.fleet)
        self.handles = self.client.handles
        self.session = lt.session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
            }
        )

    def tearDown(self):
        for h in self.handles.values():
            self.session.remove_torrent(h)
        del self.session
        self.tmp.cleanup()

    def resume(self, data):
        with (
            mock.patch.object(session, "_get_session", return_value=self.session),
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.torrent_file", return_value=data),
        ):
            t0 = time.monotonic()
            runner._keep_seeding(self.client, self.held)
            return time.monotonic() - t0

    def checked(self):
        h = self.handles[self.ih]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            st = h.status()
            if st.state in (lt.torrent_status.seeding, lt.torrent_status.finished, lt.torrent_status.downloading):
                return h
            time.sleep(0.1)
        self.fail(f"check did not finish: {h.status().state}")

    def test_restart_seeds_held_files(self):
        self.resume(self.data)
        h = self.checked()
        ti = h.torrent_file()
        i = _file_index(ti, "x.bin")
        other = _file_index(ti, "config.json")
        self.assertEqual(h.file_progress(lt.torrent_handle.piece_granularity)[i], len(self.payload))
        self.assertEqual(h.file_priority(other), 0)
        runner._demote_unverified(self.fleet, self.held, self.client)
        self.assertFalse(self.held.entries[0].partial)

    def test_corrupt_held_file_becomes_partial(self):
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.write_bytes(b"\xff" + self.payload[1:])
        self.resume(self.data)
        h = self.checked()
        i = _file_index(h.torrent_file(), "x.bin")
        self.assertEqual(h.file_priority(i), 0)
        runner._demote_unverified(self.fleet, self.held, self.client)
        self.assertTrue(self.held.entries[0].partial)
        self.assertEqual(self.held.held_roots(), [])

    def test_no_torrent_file_does_not_block_or_demote(self):
        self.assertLess(self.resume(None), 1.0)
        self.assertIn(self.ih, self.handles)
        runner._demote_unverified(self.fleet, self.held, self.client)
        self.assertFalse(self.held.entries[0].partial)

    def test_missing_file_not_readded(self):
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.unlink()
        self.resume(self.data)
        self.assertNotIn(self.ih, self.handles)
        self.assertFalse(target.exists())

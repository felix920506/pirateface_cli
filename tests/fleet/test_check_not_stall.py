"""#401: a hash check of files already on disk is not a stall; the manifest survives a mid-cycle restart."""

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface import config
from pirateface.fleet import runner
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import Store
from pirateface.magnet import _wait_download

SIZE = 1000


class _Handle:
    """A handle that hash-checks for check_s seconds and then holds the whole file, or never progresses."""

    def __init__(self, check_s, never=False):
        self.t_end = time.monotonic() + check_s
        self.never = never

    def _checking(self):
        return time.monotonic() < self.t_end

    def status(self):
        if self.never:
            state = lt.torrent_status.downloading
        else:
            state = lt.torrent_status.checking_files if self._checking() else lt.torrent_status.seeding
        return SimpleNamespace(
            state=state,
            errc=SimpleNamespace(value=lambda: 0, message=lambda: ""),
            total_payload_download=0,
            download_rate=0,
        )

    def file_progress(self, _granularity):
        return [0] if self.never or self._checking() else [SIZE]


_TI = SimpleNamespace(files=lambda: SimpleNamespace(file_size=lambda _i: SIZE), name=lambda: "t")


def _plan(*names):
    models = tuple(
        PlanModel(
            repo_id=f"org/{n}",
            infohash=n * 40,
            reason="test",
            files=(PlanFile(path=f"{n}.bin", file_root="", size_bytes=10, seeders=0, leechers=0),),
        )
        for n in names
    )
    return Plan(budget_bytes=10**6, allocated_bytes=10 * len(names), evict=(), models=models)


class CheckingIsNotStallTests(unittest.TestCase):
    """#401: a hash check of files already on disk is not a stall; the manifest survives a mid-cycle restart."""

    def wait(self, h):
        with mock.patch.object(config, "STALL_TIMEOUT", 0.5):
            _wait_download(h, _TI, [0], SIZE, min_rate_bps=1, min_rate_window=0.5, deadline_seconds=60)

    def test_long_check_is_not_a_stall(self):
        self.wait(_Handle(check_s=2))

    def test_no_progress_still_stalls(self):
        with self.assertRaises(TimeoutError):
            self.wait(_Handle(check_s=0, never=True))

    def test_manifest_saved_after_each_fetch(self):
        plan = _plan("a", "b")
        first = plan.models[0].files
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            fetch = mock.Mock(side_effect=[("a", first), KeyboardInterrupt])
            with mock.patch.object(runner, "fetch_model", fetch), self.assertRaises(KeyboardInterrupt):
                runner._apply(10**6, plan, fleet, Store(fleet), runner.Session(fleet))
            again = Store(fleet)
            again.load()
            self.assertEqual([(e.infohash, e.path) for e in again.entries], [("a" * 40, "a.bin")])

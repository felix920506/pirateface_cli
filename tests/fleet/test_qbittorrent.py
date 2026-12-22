"""Smart Seeding in qBittorrent (pf smart-seed --client qbittorrent), against an in-memory qBittorrent.

The fake replaces only the HTTP layer of the real QBittorrent client: the Web API calls, their form fields and the
multipart add all go through the code pf runs. A "download" in the fake writes the wanted files' bytes to the save
path, as qBittorrent would; a stalled one moves nothing.

What a mistake here costs: a torrent the user already had is reprioritised, stopped or removed; files land where
the manifest does not look, or where pf cannot delete them; a stalled fetch keeps downloading after pf stopped
counting it.
"""

import functools
import http.client
import io
import json
import os
import signal
import tempfile
import unittest
import urllib.error
import urllib.parse
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface import config
from pirateface.cli import smart_seed
from pirateface.client import api
from pirateface.fleet import qbittorrent, runner
from pirateface.fleet.download import FetchError, Unusable
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.qbittorrent import TAG, QBittorrentSession, _with_trackers
from pirateface.fleet.rates import RateSnapshot
from pirateface.fleet.stats import Stats
from pirateface.fleet.store import HeldFile, Store
from pirateface.seed import hybrid
from pirateface.seed.clients import LoginRefused, QBittorrent

FILES = {"a.bin": b"A" * 3000, "b.bin": b"B" * 5000}
_KEEP = []


def _torrent():
    """(data, v1, v2, name) of a small real hybrid torrent with the two FILES."""
    tmp = tempfile.TemporaryDirectory()
    _KEEP.append(tmp)
    root = Path(tmp.name) / "acme-model"
    root.mkdir()
    for path, data in FILES.items():
        (root / path).write_bytes(data)
    data, v1, v2 = hybrid.build(root, ["udp://tracker.test:6969/announce"])
    return data, v1, v2, "acme-model"


DATA, V1, V2, NAME = _torrent()


def _model():
    files = tuple(PlanFile(path, "", len(data), 0, 0) for path, data in FILES.items())
    return PlanModel("acme/model", V1, "test", files)


def _held(path, partial=False):
    return HeldFile(path, "", V1, "acme/model", NAME, len(FILES[path]), partial)


def _store(entries):
    return SimpleNamespace(entries=entries)


def _multipart(body, content_type):
    message = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    fields = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True)
        fields[name] = payload if part.get_filename() else payload.decode().strip()
    return fields


class FakeQbt(QBittorrent):
    """qBittorrent's Web API in memory. download: "complete" writes the wanted files when the torrent is started,
    "stall" never moves a byte. elsewhere: the folder its files really go to, as in a container without the mount."""

    def __init__(self, version="v5.0.2", prefs=None, download="complete", elsewhere=None):  # no real login
        self.base = "http://fake"
        self.elsewhere = elsewhere
        self.credentials = None
        self.refused = False
        self.version = version
        self.prefs = {"incomplete_files_ext": False, **(prefs or {})}
        self.download = download
        self.rows, self.files, self.torrent_data = {}, {}, {}
        self.log = []  # (path, form fields)

    # -- the fake's own state -----------------------------------------------------------------------------

    def put(self, data, save_path, tags="", state="stoppedDL"):
        ti = lt.torrent_info(data)
        h = str(ti.info_hashes().v2)[:40] if ti.info_hashes().has_v2() else str(ti.info_hashes().v1)
        fs = ti.files()
        self.rows[h] = {
            "hash": h,
            "infohash_v1": str(ti.info_hashes().v1),
            "infohash_v2": str(ti.info_hashes().v2) if ti.info_hashes().has_v2() else "",
            "name": ti.name(),
            "save_path": save_path,
            "state": state,
            "tags": tags,
            "force_start": False,
            "downloaded": 0,
            "dlspeed": 0,
            "upspeed": 0,
        }
        real = [i for i in range(fs.num_files()) if not fs.file_flags(i) & fs.flag_pad_file]
        self.files[h] = [
            {
                "index": n,
                "name": fs.file_path(i).replace("\\", "/"),
                "size": fs.file_size(i),
                "progress": 0.0,
                "priority": 1,
            }
            for n, i in enumerate(real)
        ]
        self.torrent_data[h] = data
        return h

    def disk(self, h, entry):
        """Where one file really is."""
        path = Path(self.rows[h]["save_path"], entry["name"])
        return Path(self.elsewhere, *path.parts[1:]) if self.elsewhere else path

    def calls(self, path):
        return [form for p, form in self.log if p == path]

    def _download(self, h):
        row = self.rows[h]
        if self.download != "complete":
            row["state"] = "stalledDL"
            return
        for entry in self.files[h]:
            if entry["priority"] > 0 and entry["progress"] < 1:
                target = self.disk(h, entry)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(FILES.get(entry["name"].split("/", 1)[1], b"\0" * entry["size"]))
                entry["progress"] = 1.0
                row["downloaded"] += entry["size"]
        row["state"] = "forcedUP"

    # -- the HTTP layer -------------------------------------------------------------------------------------

    def _open(self, path, body, content_type, timeout):
        path, _, query = path.partition("?")
        args = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if content_type and content_type.startswith("multipart/"):
            form = _multipart(body, content_type)
        else:
            form = {k: v[0] for k, v in urllib.parse.parse_qs((body or b"").decode()).items()}
        self.log.append((path, {**args, **form}))
        answer = self.answer(path, {**args, **form})
        return answer if isinstance(answer, bytes) else json.dumps(answer).encode()

    def answer(self, path, a):
        if path == "app/version":
            return self.version.encode()
        if path == "app/preferences":
            return self.prefs
        if path == "torrents/info":
            wanted = set(filter(None, a.get("hashes", "").split("|")))
            return [dict(r) for h, r in self.rows.items() if not wanted or h in wanted]
        if path == "torrents/files":
            return [dict(e) for e in self.files.get(a["hash"], [])]
        if path == "torrents/export":
            return self.torrent_data[a["hash"]]
        if path == "torrents/add":
            h = self.put(a["torrents"], a["savepath"], tags=a.get("tags", ""))
            return {"added_torrent_ids": [h]}
        if path == "torrents/trackers":
            tiers = lt.bdecode(self.torrent_data[a["hash"]]).get(b"announce-list", [])
            return [{"url": "** [DHT] **"}, *({"url": url.decode()} for tier in tiers for url in tier)]
        if path == "torrents/setShareLimits":
            required = (
                "ratioLimit",
                "seedingTimeLimit",
                "inactiveSeedingTimeLimit",
                "shareLimitAction",
                "shareLimitsMode",
            )
            if missing := [k for k in required if k not in a]:  # qBittorrent 5.3 answers 400
                raise urllib.error.HTTPError(path, 400, f"Missing required parameters: {missing}", {}, io.BytesIO())
        hashes = a.get("hashes", a.get("hash", "")).split("|")
        if path == "torrents/filePrio":
            ids = {int(i) for i in a["id"].split("|")}
            for entry in self.files[a["hash"]]:
                if entry["index"] in ids:
                    entry["priority"] = int(a["priority"])
        elif path == "torrents/setForceStart":
            for h in hashes:
                self.rows[h]["force_start"] = True
                self._download(h)
        elif path == "torrents/stop":
            for h in hashes:
                self.rows[h]["state"] = "stoppedUP"
        elif path == "torrents/delete":
            for h in hashes:
                if h in self.rows and a["deleteFiles"] == "true":
                    for entry in self.files[h]:
                        self.disk(h, entry).unlink(missing_ok=True)
                self.rows.pop(h, None)
        elif path == "torrents/recheck":
            for h in hashes:
                self.rows[h]["state"] = "stalledUP"
                for entry in self.files[h]:
                    entry["progress"] = 1.0 if self.disk(h, entry).is_file() else 0.0
                whole = all(entry["progress"] == 1 for entry in self.files[h])
                self.rows[h].update(progress=float(whole), amount_left=int(not whole))
        return b"Ok."


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fleet = Path(tmp.name) / "fleet"
        self.fleet.mkdir()
        self.dir = self.fleet / V1  # the torrent's own folder in the Smart Seeding directory
        patches = [
            mock.patch.object(api, "download", return_value=None),
            mock.patch.object(api, "torrent_file", return_value=DATA),
            mock.patch.object(api, "TRACKERS", ["udp://tracker.test:6969/announce"]),
            mock.patch("pirateface.fleet.qbittorrent.POLL_SECONDS", 0.01),
            mock.patch("pirateface.ui.banner"),
            mock.patch.object(qbittorrent, "read_key", return_value=None),  # not this machine's own key
            mock.patch.object(QBittorrent, "_RECHECK_START_GRACE", 0.01),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def session(self, qbt=None, **options):
        self.qbt = qbt or FakeQbt()
        session = QBittorrentSession(self.fleet, qbt=self.qbt, **options)
        self.qbt.log.clear()  # the checks at startup
        return session


class Setup(Base):
    def test_refuses_a_qbittorrent_before_4_5(self):
        with self.assertRaisesRegex(Unusable, "4.5 or later"):
            self.session(FakeQbt(version="v4.4.5"))

    def test_refuses_renamed_incomplete_files(self):
        with self.assertRaisesRegex(Unusable, r"\.!qB"):
            self.session(FakeQbt(prefs={"incomplete_files_ext": True}))

    def test_a_folder_qbittorrent_does_not_share_stops_pf_before_anything_is_added(self):
        with tempfile.TemporaryDirectory() as container:
            qbt = FakeQbt(elsewhere=container)
            with self.assertRaisesRegex(Unusable, "does not use the same"):
                self.session(qbt)
        self.assertEqual((qbt.rows, list(self.fleet.iterdir())), ({}, []))
        self.assertEqual(len(qbt.calls("torrents/add")), 1)  # only the probe

    def test_the_check_of_a_shared_folder_leaves_nothing_behind(self):
        qbt = FakeQbt()
        QBittorrentSession(self.fleet, qbt=qbt)
        self.assertEqual((qbt.rows, list(self.fleet.iterdir())), ({}, []))
        self.assertFalse(qbt.calls("torrents/setForceStart") + qbt.calls("torrents/start"))

    def test_pf_exits_with_the_reason(self):
        args = SimpleNamespace(
            budget=1, dir=str(self.fleet), max_down=None, max_up=None, build=False, client="qbittorrent"
        )
        for error in (Unusable("not shared"), LoginRefused("refused")):
            with (
                mock.patch.object(qbittorrent, "QBittorrentSession", side_effect=error),
                self.assertRaisesRegex(SystemExit, f"error: {error}"),
            ):
                runner.run(args)

    def test_build_is_refused(self):
        args = SimpleNamespace(budget=1, max_size=None, build=True, client="qbittorrent")
        with mock.patch("pirateface.fleet.run") as run, self.assertRaisesRegex(SystemExit, "--build does not work"):
            smart_seed.run(args)
        run.assert_not_called()


class Fetch(Base):
    def test_adds_the_site_torrent_into_the_smart_seeding_directory_and_downloads_only_the_plan_files(self):
        session = self.session()
        model = _model()
        name, placed = session.fetch(model, model.files[:1])
        self.assertEqual((name, [f.path for f in placed]), (NAME, ["a.bin"]))
        (add,) = self.qbt.calls("torrents/add")
        self.assertEqual(add["savepath"], str(self.dir.resolve()))
        self.assertEqual(
            {k: add[k] for k in ("autoTMM", "contentLayout", "useDownloadPath", "tags", "stopped", "paused")},
            {
                "autoTMM": "false",
                "contentLayout": "Original",
                "useDownloadPath": "false",
                "tags": TAG,
                "stopped": "true",
                "paused": "true",
            },
        )
        self.assertEqual(lt.torrent_info(add["torrents"]).info_section(), lt.torrent_info(DATA).info_section())
        self.assertTrue((self.dir / NAME / "a.bin").is_file())
        self.assertFalse((self.dir / NAME / "b.bin").exists())  # never wanted, never written
        (limits,) = self.qbt.calls("torrents/setShareLimits")
        self.assertEqual(limits["ratioLimit"], "-1")
        self.assertEqual((add["ratioLimit"], add["seedingTimeLimit"], add["shareLimitAction"]), ("-1", "-1", "Default"))

    def test_after_the_add_the_torrent_is_found_by_its_own_hash_not_the_whole_list(self):
        session = self.session()
        model = _model()  # names the hybrid torrent by its v1 hash; qBittorrent's id for it is the v2 hash
        session.fetch(model, model.files)
        after = self.qbt.log[[p for p, _ in self.qbt.log].index("torrents/add") + 1]
        self.assertEqual(after[0], "torrents/info")
        self.assertIn(V2[:40], after[1]["hashes"].split("|"))

    def test_the_planned_torrent_is_asked_for_by_infohash_and_one_saved_here_comes_first(self):
        other, _ = _other_torrent()  # what the repo lists now: another revision
        with (
            mock.patch.object(api, "download", return_value=DATA) as site,
            mock.patch.object(api, "torrent_file", return_value=other),
        ):
            session = self.session()
            self.assertEqual(session._site_torrent("acme/model", V1), DATA)
            site.assert_called_once_with(f"/api/torrents/{V1}.torrent")
            self.dir.mkdir()
            (self.dir / f"{V1}.torrent").write_bytes(DATA)  # pf work --seed built it
            self.assertEqual(session._site_torrent("acme/model", V1), DATA)
            site.assert_called_once()

    def test_a_file_deleted_behind_qbittorrents_back_is_downloaded_again(self):
        session = self.session()
        model = _model()
        session.fetch(model, model.files)
        (self.dir / NAME / "a.bin").unlink()
        recheck = self.qbt.answer

        def answer(path, a):  # after the check, a started torrent goes on downloading what is missing
            result = recheck(path, a)
            if path == "torrents/files" and self.qbt.calls("torrents/recheck"):
                self.qbt._download(a["hash"])
            return result

        with mock.patch.object(self.qbt, "answer", answer):
            session.fetch(model, model.files[:1])
        self.assertEqual(len(self.qbt.calls("torrents/recheck")), 1)
        self.assertEqual((self.dir / NAME / "a.bin").read_bytes(), FILES["a.bin"])

    def test_stats_count_only_this_run(self):
        session = self.session()
        h = self.qbt.put(DATA, str(self.dir), tags=TAG, state="forcedUP")
        self.qbt.rows[h].update(uploaded=1000, downloaded=500, num_seeds=1, num_leechs=2, force_start=True)
        stats = Stats(session.handles)
        (self.dir / NAME).mkdir(parents=True)
        (self.dir / NAME / "a.bin").write_bytes(FILES["a.bin"])
        session.keep_seeding(_store([_held("a.bin")]))
        self.qbt.rows[h].update(uploaded=1300, upspeed=7)
        row = stats.snapshot()
        self.assertEqual((row["uploaded_bytes"], row["downloaded_bytes"]), (300, 0))
        self.assertEqual((row["upload_Bps"], row["peers"]), (7, 3))
        self.qbt.rows.clear()
        self.assertEqual(stats.snapshot()["torrents"], [])  # gone from qBittorrent: skipped, not fatal

    def test_a_torrent_the_user_already_has_is_left_alone(self):
        session = self.session()
        h = self.qbt.put(DATA, "/home/someone/downloads", state="uploading")
        model = _model()
        with self.assertRaisesRegex(FetchError, "leaves it alone"):
            session.fetch(model, model.files)
        session.release(V1)  # what the runner does after a failed fetch with nothing held
        self.assertIn(h, self.qbt.rows)
        touched = {"torrents/add", "torrents/filePrio", "torrents/setForceStart", "torrents/delete", "torrents/stop"}
        self.assertFalse([p for p, _ in self.qbt.log if p in touched])

    def test_a_stall_stops_the_unfinished_files_and_reports_what_is_on_disk(self):
        session = self.session(FakeQbt(download="stall"))
        model = _model()
        with mock.patch.object(config, "STALL_TIMEOUT", 0.05), self.assertRaises(FetchError) as caught:
            session.fetch(model, model.files)
        self.assertEqual((caught.exception.torrent_name, caught.exception.placed), (NAME, ()))
        h = next(iter(self.qbt.rows))
        self.assertEqual({e["priority"] for e in self.qbt.files[h]}, {0})

    def test_a_model_without_a_torrent_is_skipped(self):
        session = self.session()
        with (
            mock.patch.object(api, "torrent_file", return_value=None),
            self.assertRaisesRegex(FetchError, "no .torrent"),
        ):
            session.fetch(_model(), _model().files)
        self.assertEqual(self.qbt.rows, {})

    def partly(self, then):
        """A session whose download writes half of a.bin, then has qBittorrent do `then` on each later call."""
        session = self.session(FakeQbt(download="stall"))
        answer = self.qbt.answer

        def partly(path, a):
            if self.qbt.calls("torrents/setForceStart") and path == "torrents/info":
                h = next(iter(self.qbt.rows))
                target = self.qbt.disk(h, self.qbt.files[h][0])
                if target.exists():
                    then()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"A" * 1500)
                self.qbt.files[h][0]["progress"] = 0.5
            return answer(path, a)

        patch = mock.patch.object(self.qbt, "answer", partly)
        patch.start()
        self.addCleanup(patch.stop)
        return session

    def test_a_qbittorrent_restart_during_a_download_records_the_partial(self):
        def gone():
            raise ConnectionResetError("restarting")

        session = self.partly(gone)
        held = Store(self.fleet)
        runner._fetch(SimpleNamespace(model=_model(), files=_model().files), held, session)
        self.assertEqual([(e.path, e.partial) for e in held.entries], [("a.bin", True)])

    @unittest.skipIf(os.name == "nt", "os.kill ends the process on Windows")
    def test_sigterm_stops_the_download_as_ctrl_c_does(self):
        before = signal.getsignal(signal.SIGTERM)
        session = self.partly(lambda: os.kill(os.getpid(), signal.SIGTERM))
        with self.assertRaises(SystemExit) as caught:
            session.fetch(_model(), _model().files)
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM)
        self.assertEqual({e["priority"] for e in self.qbt.files[V2[:40]]}, {0})
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_first_bytes_pf_cannot_see_stop_pf_and_are_removed(self):
        session = self.session()
        with tempfile.TemporaryDirectory() as container, mock.patch.object(qbittorrent, "SEE_SECONDS", 0.05):
            self.qbt.elsewhere = container
            with self.assertRaisesRegex(Unusable, "does not use the same"):
                session.fetch(_model(), _model().files)
            self.assertFalse([p for p in Path(container).rglob("*") if p.is_file()])
        self.assertEqual(self.qbt.rows, {})

    def test_first_bytes_pf_cannot_delete_stop_pf(self):
        session = self.session()
        with (
            mock.patch.object(qbittorrent, "_cannot_delete", return_value=True),
            self.assertRaisesRegex(Unusable, "may not delete"),
        ):
            session.fetch(_model(), _model().files)

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "needs file permissions")
    def test_a_file_in_a_folder_pf_may_not_write_cannot_be_deleted(self):
        folder = self.fleet / "theirs"
        folder.mkdir()
        (folder / "a.bin").write_bytes(b"a")
        self.assertFalse(qbittorrent._cannot_delete(folder / "a.bin"))
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        self.assertTrue(qbittorrent._cannot_delete(folder / "a.bin"))

    def test_the_runner_records_what_qbittorrent_placed(self):
        session = self.session()
        plan = Plan(10**6, 8000, (_model(),), ())
        held = Store(self.fleet)
        runner._apply(10**6, plan, self.fleet, held, session)
        again = Store(self.fleet)
        again.load()
        self.assertEqual(sorted(e.path for e in again.entries), ["a.bin", "b.bin"])
        self.assertTrue(all(runner.on_disk(self.fleet, e) for e in again.entries))
        h = next(iter(self.qbt.rows))
        self.qbt.rows[h].update(upspeed=9, dlspeed=4)
        next(e for e in self.qbt.files[h] if e["name"].endswith("b.bin"))["progress"] = 0.5
        rates, progress, download, pending = RateSnapshot(session.handles, {"plan": plan})(again.entries)
        self.assertEqual(rates, {(V1, "a.bin"): (5, 0), (V1, "b.bin"): (4, 4)})
        self.assertEqual(progress, {(V1, "a.bin"): 1.0, (V1, "b.bin"): 0.5})
        self.assertEqual((download, pending), (4, []))


class Trackers(Base):
    MINE = "https://tracker.test:6970/abc/announce"

    def setUp(self):
        super().setUp()
        for patch in (
            mock.patch.object(qbittorrent, "read_key", return_value="pfct_x"),
            mock.patch.object(qbittorrent, "seeding_tracker", side_effect=lambda: self.answer),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.answer = self.MINE
        self.on = {"announce_to_all_trackers": True, "announce_to_all_tiers": True}

    def tiers(self, data):
        return [[url.decode() for url in tier] for tier in lt.bdecode(data)[b"announce-list"]]

    def test_the_accounts_tracker_goes_into_the_torrent_on_its_own_tier_in_place_of_another_accounts(self):
        old = _with_trackers(DATA, "https://tracker.test:6970/old/announce")
        self.assertEqual(self.tiers(old)[-1], ["https://tracker.test:6970/old/announce"])
        new = _with_trackers(old, self.MINE)
        self.assertEqual(self.tiers(new), [["udp://tracker.test:6969/announce"], [self.MINE]])
        self.assertEqual(str(lt.torrent_info(new).info_hashes().v2), V2)

    def test_a_torrent_without_trackers_gets_the_sites(self):
        bare = {k: v for k, v in lt.bdecode(DATA).items() if k not in (b"announce", b"announce-list")}
        self.assertEqual(self.tiers(_with_trackers(lt.bencode(bare), None)), [["udp://tracker.test:6969/announce"]])

    def test_a_held_torrent_added_before_the_tracker_was_known_is_added_again_once(self):
        self.answer = None  # the site is down
        session = self.session(FakeQbt(prefs=self.on))
        (self.dir / NAME).mkdir(parents=True)
        (self.dir / NAME / "a.bin").write_bytes(FILES["a.bin"])
        held = _store([_held("a.bin")])
        session.keep_seeding(held)
        self.answer = self.MINE
        session.keep_seeding(held)
        session.keep_seeding(held)
        first, second = self.qbt.calls("torrents/add")
        self.assertEqual([[self.MINE] in self.tiers(add["torrents"]) for add in (first, second)], [False, True])
        self.assertEqual([d["deleteFiles"] for d in self.qbt.calls("torrents/delete")], ["false"])

    def test_without_a_terminal_the_global_announce_setting_is_left_alone(self):
        with mock.patch("sys.stdin.isatty", return_value=False):
            qbt = FakeQbt()
            QBittorrentSession(self.fleet, qbt=qbt)
        self.assertFalse(qbt.calls("app/setPreferences"))


class KeepSeeding(Base):
    def held_on_disk(self, *paths):
        for path in paths:
            (self.dir / NAME).mkdir(parents=True, exist_ok=True)
            (self.dir / NAME / path).write_bytes(FILES[path])
        return [_held(path) for path in paths]

    def test_a_held_model_missing_from_qbittorrent_is_added_back_wanting_only_its_held_files(self):
        session = self.session()
        session.keep_seeding(_store(self.held_on_disk("a.bin")))
        (h,) = self.qbt.rows
        self.assertIn(TAG, self.qbt.rows[h]["tags"])
        priorities = {e["name"].split("/", 1)[1]: e["priority"] for e in self.qbt.files[h]}
        self.assertEqual(priorities, {"a.bin": 1, "b.bin": 0})
        self.assertTrue(self.qbt.rows[h]["force_start"])

    def test_a_smart_seeding_torrent_nothing_is_held_of_is_removed_but_the_users_are_not(self):
        session = self.session()
        mine = self.qbt.put(DATA, str(self.dir), tags=TAG, state="forcedUP")
        other_data, *_ = _other_torrent()
        theirs = self.qbt.put(other_data, str(self.dir), state="uploading")  # same folder, but not tagged
        session.keep_seeding(_store([]))
        self.assertNotIn(mine, self.qbt.rows)
        self.assertIn(theirs, self.qbt.rows)
        (delete,) = self.qbt.calls("torrents/delete")
        self.assertEqual(delete["deleteFiles"], "false")

    def test_a_held_model_whose_check_fails_keeps_its_torrent(self):
        session = self.session()
        h = self.qbt.put(DATA, str(self.dir), tags=TAG, state="forcedUP")
        with mock.patch.object(session, "_keep", side_effect=OSError("qBittorrent hiccup")):
            session.keep_seeding(_store(self.held_on_disk("a.bin")))
        self.assertIn(h, self.qbt.rows)

    def test_a_torrent_that_lost_its_files_is_rechecked_and_started(self):
        session = self.session()
        h = self.qbt.put(DATA, str(self.dir), tags=TAG, state="missingFiles")
        session.keep_seeding(_store(self.held_on_disk("a.bin", "b.bin")))
        self.assertEqual([f["hashes"] for f in self.qbt.calls("torrents/recheck")], [h])
        self.assertTrue(self.qbt.rows[h]["force_start"])

    def test_a_tagged_torrent_outside_this_directory_is_left_alone(self):
        session = self.session()
        other_run = self.qbt.put(DATA, str(self.fleet.parent / "fleet2" / V1), tags=TAG, state="forcedUP")
        users = self.qbt.put(_other_torrent()[0], "/home/someone/downloads", tags=TAG, state="uploading")
        session.keep_seeding(_store([]))
        session.keep_seeding(_store(self.held_on_disk("a.bin")))  # held here too: it stays the other run's
        with self.assertRaisesRegex(FetchError, "leaves it alone"):
            session.fetch(_model(), _model().files)
        self.assertEqual(set(self.qbt.rows), {other_run, users})
        self.assertFalse([p for p, _ in self.qbt.log if p not in ("torrents/info", "torrents/files")])

    def test_a_held_file_the_check_finds_damaged_becomes_partial(self):
        session = self.session()
        h = self.qbt.put(DATA, str(self.dir), tags=TAG, state="forcedUP")
        held = Store(self.fleet)
        held.entries = self.held_on_disk("a.bin", "b.bin")
        for entry in self.qbt.files[h]:
            entry["progress"] = 1.0 if entry["name"].endswith("b.bin") else 0.5
        self.qbt.rows[h].update(state="checkingUP", force_start=True)
        session.keep_seeding(held)
        runner._demote_unverified(self.fleet, held, session.handles)
        self.assertFalse(any(e.partial for e in held.entries))  # still checking: not judged yet
        self.qbt.rows[h]["state"] = "forcedUP"
        runner._demote_unverified(self.fleet, held, session.handles)
        self.assertEqual({e.path: e.partial for e in held.entries}, {"a.bin": True, "b.bin": False})

    def test_the_upload_cap_is_split_across_smart_seeding_torrents(self):
        session = self.session(max_up=1000)
        self.qbt.put(DATA, str(self.dir), tags=TAG, state="forcedUP")
        self.qbt.put(_other_torrent()[0], str(self.fleet / _other_torrent()[1]), tags=TAG, state="forcedUP")
        session.keep_seeding(
            _store([*self.held_on_disk("a.bin"), HeldFile("x.bin", "", _other_torrent()[1], "o/m", "o", 1)])
        )
        (limit,) = self.qbt.calls("torrents/setUploadLimit")
        self.assertEqual((len(limit["hashes"].split("|")), limit["limit"]), (2, "500"))


class Dropping(Base):
    def test_a_file_dropped_from_a_torrent_still_seeding_stops_being_wanted_and_is_rechecked(self):
        session = self.session()
        model = _model()
        session.fetch(model, model.files)
        h = next(iter(self.qbt.rows))
        with session.dropping(_held("a.bin"), last=False):
            self.assertEqual(self.qbt.rows[h]["state"], "stoppedUP")  # nothing reads the file while it goes
            (self.dir / NAME / "a.bin").unlink()
        priorities = {e["name"].split("/", 1)[1]: (e["priority"], e["progress"]) for e in self.qbt.files[h]}
        self.assertEqual(priorities, {"a.bin": (0, 0.0), "b.bin": (1, 1.0)})
        self.assertEqual(len(self.qbt.calls("torrents/recheck")), 1)

    def test_a_file_that_could_not_be_deleted_is_not_forgotten(self):
        session = self.session()
        session.fetch(_model(), _model().files)
        held = _store([_held("a.bin")])
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("denied")), self.assertRaises(OSError):
            runner._evict(held.entries[0], self.fleet, held, session)
        self.assertEqual(held.entries, [_held("a.bin")])
        with mock.patch.object(qbittorrent, "_cannot_delete", return_value=True), self.assertRaises(Unusable):
            runner._evict(held.entries[0], self.fleet, held, session)
        self.assertEqual(held.entries, [_held("a.bin")])
        runner._evict(held.entries[0], self.fleet, held, session)
        self.assertEqual((held.entries, (self.dir / NAME / "a.bin").exists()), ([], False))

    def test_the_last_file_takes_the_torrent_out_first_keeping_files(self):
        session = self.session()
        model = _model()
        session.fetch(model, model.files)
        with session.dropping(_held("a.bin"), last=True):
            self.assertEqual(self.qbt.rows, {})
        self.assertTrue((self.dir / NAME / "b.bin").is_file())


class Relogin(unittest.TestCase):
    def test_an_expired_session_logs_in_again_once(self):
        qbt = FakeQbt()
        qbt.credentials = {"username": "u", "password": "p"}
        answers = iter([urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO()), b"Ok.", b"v5.0.2"])
        opened = []

        def _open(path, body, content_type, timeout):
            opened.append(path)
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(qbt, "_open", _open):
            self.assertEqual(qbt.call("app/version"), "v5.0.2")
        self.assertEqual(opened, ["app/version", "auth/login", "app/version"])

    def test_a_password_refused_on_the_way_is_never_sent_again(self):
        qbt = FakeQbt()
        qbt.credentials = {"username": "u", "password": "p"}
        opened = []

        def _open(path, body, content_type, timeout):
            opened.append(path)
            if path == "auth/login":
                return b"Fails."
            raise urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO())

        with mock.patch.object(qbt, "_open", _open):
            for _ in range(3):
                with self.assertRaises(LoginRefused):
                    qbt.call("app/version")
        self.assertEqual(opened.count("auth/login"), 1)

    def test_an_answer_cut_short_is_a_connection_error(self):
        qbt = FakeQbt()
        qbt.op = mock.Mock()
        qbt.op.open.side_effect = http.client.IncompleteRead(b"{")
        with self.assertRaises(ConnectionError):
            QBittorrent._open(qbt, "app/version", None, None, 1)

    def test_a_password_refused_at_the_start_is_sent_once(self):
        for code, login in ((403, b"Fails."), (401, None), (403, None)):
            opened = []

            def _open(_self, path, *_args, code=code, login=login, opened=opened):
                opened.append(path)
                if path == "auth/login" and login:
                    return login
                raise urllib.error.HTTPError("u", code, "no", {}, io.BytesIO())

            with (
                self.subTest(code=code, login=login),
                mock.patch.dict(os.environ, {"QBT_USER": "u", "QBT_PASS": "p"}),
                mock.patch.object(QBittorrent, "_open", _open),
                self.assertRaises(LoginRefused),
            ):
                QBittorrent()
            self.assertEqual(opened.count("auth/login"), 1)


@functools.cache
def _other_torrent():
    tmp = tempfile.TemporaryDirectory()
    _KEEP.append(tmp)
    root = Path(tmp.name) / "other"
    root.mkdir()
    (root / "x.bin").write_bytes(b"X" * 2000)
    (root / "y.bin").write_bytes(b"Y" * 2000)
    data, v1, _ = hybrid.build(root, ["udp://tracker.test:6969/announce"])
    return data, v1


if __name__ == "__main__":
    unittest.main()

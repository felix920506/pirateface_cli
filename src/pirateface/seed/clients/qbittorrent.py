"""qBittorrent (Web UI) torrent client."""

import contextlib
import http.client
import http.cookiejar
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from pirateface._internal.http import NoRedirects
from pirateface._internal.http import request as _http_request
from pirateface.seed import package
from pirateface.seed.clients.common import (
    KEYED,
    AlreadyPresent,
    LoginRefused,
    RecheckStatus,
    tracker_update_loop,
    warn_plain_http,
)

REFUSED = "qBittorrent refused the login: check QBT_USER and QBT_PASS"


def _field(boundary, name, *, filename=None, content_type=None):
    """A multipart field's header, ending at the blank line. A file field carries its filename and
    content type."""
    header = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
    if filename:
        header += f'; filename="{filename}"'
    if content_type:
        header += f"\r\nContent-Type: {content_type}"
    return header + "\r\n\r\n"


def _multipart_body(boundary, parts):
    """A full multipart/form-data body for the qBittorrent torrents/add call. parts: (header, value)
    pairs, value str or bytes; the final boundary is added here."""
    body = b""
    for header, value in parts:
        body += header.encode() + (value if isinstance(value, bytes) else value.encode())
    return body + f"\r\n--{boundary}--\r\n".encode()


def _already(torrent):
    """The error for a torrent the client already holds, naming where it is."""
    where = torrent.get("save_path") or "an unknown folder"
    return AlreadyPresent(f"qBittorrent already has this torrent (saving to {where}); pf will not add or remove it")


class QBittorrent:
    name = "qBittorrent"

    def __init__(self):
        self.base = (os.environ.get("QBT_URL") or "http://localhost:8080").rstrip("/")
        # NoRedirects goes in with the cookie jar, not instead of it: auth/login answers with a Set-Cookie
        # the rest of the session needs. urllib re-sends the request to whatever host a 3xx names, so a
        # redirected auth/login would hand the form body (the password) to that host.
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirects()
        )
        self.op.addheaders = [("Referer", self.base)]
        # No login needed when "Bypass authentication for clients on localhost" is on.
        self.credentials = None  # kept only once they worked, so a refused password is sent once
        self.refused = False
        credentials = None
        if os.environ.get("QBT_USER"):
            warn_plain_http(self.base, "qBittorrent")
            credentials = {"username": os.environ["QBT_USER"], "password": os.environ.get("QBT_PASS", "")}
        try:
            if credentials:
                self.call("auth/login", credentials)
            self.call("app/version")
        except urllib.error.HTTPError as e:
            # Whatever auth/login answers, a 403 on any API call means we are not authorized.
            if e.code in (401, 403):
                raise LoginRefused(REFUSED) from e
            raise
        self.credentials = credentials

    def call(self, path, form=None, body=None, content_type=None, text=True, timeout=30):
        """One Web API call. A 403 after a login is the session expiring (the Web UI's session timeout, an hour
        by default, matters to a long-running pf smart-seed): log in again and retry once. When that is refused
        (the password changed), LoginRefused, and no later call logs in: qBittorrent bans an address after a few
        failed logins, which would lock the user out too."""
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
        try:
            data = self._open(path, body, content_type, timeout)
        except urllib.error.HTTPError as e:
            if e.code != 403 or not self.credentials:
                raise
            if self.refused:
                raise LoginRefused(REFUSED) from e
            try:
                self._open("auth/login", urllib.parse.urlencode(self.credentials).encode(), None, timeout)
                data = self._open(path, body, content_type, timeout)
            except urllib.error.HTTPError as again:
                if again.code not in (401, 403):
                    raise
                self.refused = True
                raise LoginRefused(REFUSED) from again
        return data.decode() if text else data

    def _open(self, path, body, content_type, timeout):
        req = _http_request(self.base + "/api/v2/" + path, data=body)
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            with self.op.open(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as error:
            if 300 <= error.code < 400:
                where = error.headers.get("Location") or "another host"
                raise LoginRefused(
                    f"qBittorrent redirected to {where}; point QBT_URL at the Web UI itself, not at a URL "
                    "that redirects to it"
                ) from error
            raise
        except http.client.HTTPException as error:  # stopped halfway through an answer: no OSError, unlike the rest
            raise ConnectionError(f"qBittorrent broke off its answer: {error!r}") from error

    def torrents(self, timeout=30):
        return json.loads(self.call("torrents/info", timeout=timeout))

    def trackers(self, h, timeout=30):
        return [
            x["url"] for x in json.loads(self.call("torrents/trackers?hash=" + h, timeout=timeout)) if "://" in x["url"]
        ]

    def torrents_named(self, name):
        """(save folder, tracker URLs, file paths inside the torrent) of each torrent called name."""
        found = []
        for t in self.torrents():
            if t["name"] == name:
                files = json.loads(self.call("torrents/files?hash=" + t["hash"]))
                paths = [f["name"].removeprefix(name + "/") for f in files]
                found.append((t["save_path"], self.trackers(t["hash"]), paths))
        return found

    def export(self, h):
        """The .torrent file of a torrent in the client (qBittorrent 4.5 or later)."""
        return self.call("torrents/export?hash=" + h, text=False)

    def find(self, *infohashes):
        """The client's entry matching any infohash or torrent ID, or None."""
        # qBittorrent ids a hybrid or v2 torrent by its v2 hash cut to 40 digits; full hashes are in infohash_v1/_v2.
        ids = ("hash", "infohash_v1", "infohash_v2")
        wanted = {str(infohash).casefold() for infohash in infohashes}
        return next(
            (t for t in self.torrents() if wanted.intersection(str(t.get(k, "")).casefold() for k in ids)), None
        )

    def has(self, infohash):
        return self.find(infohash) is not None

    def find_by_hash(self, *ids):
        """The client's entry whose torrent hash is one of ids, or None: one server-filtered
        torrents/info call instead of the whole list. qBittorrent filters on the torrent's own hash
        (v1 for a v1-only torrent, the v2 hash cut to 40 digits otherwise), so the ids must include
        it; infohash_v1/_v2 are matched on the answer, as find() does. For the poll loops around an
        add: a mirror client holds tens of thousands of torrents, and the whole list per poll is
        megabytes every fraction of a second."""
        wanted = {str(i).casefold() for i in ids if str(i).strip("0")}
        if not wanted:
            return None
        found = json.loads(
            self.call("torrents/info?hashes=" + "|".join(urllib.parse.quote(i, safe="") for i in sorted(wanted)))
        )
        return next(
            (
                t
                for t in found
                if wanted.intersection(str(t.get(k, "")).casefold() for k in ("hash", "infohash_v1", "infohash_v2"))
            ),
            None,
        )

    def _start(self, torrent_hash):
        try:
            self.call("torrents/start", {"hashes": torrent_hash})
        except urllib.error.HTTPError as error:
            # torrents/start replaced torrents/resume in qBittorrent 5.0 (WebAPI 2.11); 404 means the older build.
            if error.code != 404:
                raise
            self.call("torrents/resume", {"hashes": torrent_hash})

    def stop(self, torrent_hash):
        try:
            self.call("torrents/stop", {"hashes": torrent_hash})
        except urllib.error.HTTPError as error:
            # torrents/stop replaced torrents/pause in qBittorrent 5.0 (WebAPI 2.11); 404 means the older build.
            if error.code != 404:
                raise
            self.call("torrents/pause", {"hashes": torrent_hash})

    def revive(self, v1):
        """Recheck and resume a torrent left in missingFiles or error, e.g. after its files were relinked
        under the same save path. True when it was stuck and is now rechecking; False otherwise."""
        torrent = self.find(v1)
        if not torrent or torrent.get("state") not in ("missingFiles", "error"):
            return False
        torrent_hash = torrent["hash"]
        # Start before the recheck: a recheck on a stopped torrent re-stops it afterwards, and this
        # start would not clear that, leaving it stoppedUP.
        self._start(torrent_hash)
        self.call("torrents/recheck", {"hashes": torrent_hash})
        return True

    def all_infohashes(self):
        """Every infohash the client holds, casefolded (v1 and v2, and each torrent's display hash).

        One torrents/info call for the whole client, so `pf index --add` can skip what is already there
        without an HTTP round-trip per magnet."""
        found = set()
        for t in self.torrents():
            for key in ("hash", "infohash_v1", "infohash_v2"):
                if value := str(t.get(key, "")):
                    found.add(value.casefold())
        return found

    def add_magnets(self, urls):
        """Add magnet links with qBittorrent's default save path. qBittorrent fetches each one's metadata from
        the swarm, then downloads and seeds it; trackers named in each magnet's `tr` are announced to."""
        b = uuid.uuid4().hex
        body = _multipart_body(b, [(_field(b, "urls"), "\r\n".join(urls))])
        answer = self.call("torrents/add", body=body, content_type=f"multipart/form-data; boundary={b}").strip()
        if answer == "Fails.":
            raise RuntimeError("qBittorrent did not take the magnets")

    def add_magnet(self, magnet, save_dir):
        """Add one magnet with the given save path. qBittorrent fetches its metadata from the swarm and
        seeds it; trackers named in the magnet's `tr` are announced to, and none are added."""
        b = uuid.uuid4().hex
        fields = [
            (_field(b, "savepath"), f"{save_dir}\r\n"),
            # Started: qBittorrent v4 reads paused, v5 reads stopped.
            (_field(b, "paused"), "false\r\n"),
            (_field(b, "stopped"), "false\r\n"),
            (_field(b, "urls"), f"{magnet}\r\n"),
        ]
        body = _multipart_body(b, fields)
        answer = self.call("torrents/add", body=body, content_type=f"multipart/form-data; boundary={b}").strip()
        if answer == "Fails.":
            raise RuntimeError("qBittorrent did not take the magnet")

    def add(self, data, save_dir, skip_checking=False, paused=None, stopped=None, options=None):
        """Add a .torrent. options: more torrents/add form fields. Returns the ids qBittorrent names (5.2+), or []."""
        b = uuid.uuid4().hex
        fields = [(_field(b, "savepath"), f"{save_dir}\r\n")]
        if paused is not None:
            fields.append((_field(b, "paused"), f"{'true' if paused else 'false'}\r\n"))
        if stopped is not None:
            fields.append((_field(b, "stopped"), f"{'true' if stopped else 'false'}\r\n"))
        if skip_checking:
            fields.append((_field(b, "skip_checking"), "true\r\n"))
        fields.extend((_field(b, key), f"{value}\r\n") for key, value in (options or {}).items())
        fields.append(
            (
                _field(b, "torrents", filename="model.torrent", content_type="application/x-bittorrent"),
                data,
            )
        )
        body = _multipart_body(b, fields)
        answer = self.call("torrents/add", body=body, content_type=f"multipart/form-data; boundary={b}").strip()
        if answer == "Fails.":
            raise RuntimeError("qBittorrent did not take the torrent")
        try:
            return json.loads(answer).get("added_torrent_ids", [])
        except ValueError:
            return []

    def _wait_for_added(self, ids, timeout=30):
        """Poll until the client reports an added torrent, or raise after `timeout` seconds."""
        deadline = time.monotonic() + timeout
        added = self.find_by_hash(*ids)
        while not added and time.monotonic() < deadline:
            time.sleep(0.5)
            added = self.find_by_hash(*ids)
        if not added:
            raise RuntimeError("qBittorrent did not report the added torrent")
        return added

    _RECHECK_START_GRACE = 10.0

    def _wait_for_recheck(self, torrent_hash, ids, timeout):
        """True when the recheck finishes at 100%; False when incomplete or timed out.

        torrents/recheck is asynchronous: qBittorrent can still report the pre-check paused/stopped
        or checkingResumeData state briefly before transitioning into checkingDL/checkingUP. Allow a
        short startup grace window before treating a non-checking incomplete state as a finished
        failed recheck.
        """
        now = time.monotonic()
        deadline = now + timeout
        start_grace = now + min(self._RECHECK_START_GRACE, timeout)
        saw_checking = False
        while now < deadline:
            current = self.find_by_hash(*ids, torrent_hash)
            if not current:
                raise RuntimeError("qBittorrent removed the torrent during its recheck")
            state = current.get("state", "").casefold()
            if state == "checkingresumedata":
                sleep_for = min(0.25, max(0.0, deadline - time.monotonic()))
            elif "check" in state:
                saw_checking = True
                sleep_for = min(2.0, max(0.0, deadline - time.monotonic()))
            else:
                if current.get("amount_left") == 0 and current.get("progress", 0) >= 1:
                    return True
                if saw_checking or now >= start_grace:
                    return False
                sleep_for = min(0.25, max(0.0, start_grace - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)
            now = time.monotonic()
        return False

    def add_paused_and_recheck(self, data, save_dir, v1, timeout=1800):
        """Add the torrent stopped for rechecking; resume only a complete verified match.

        An incomplete or timed out add is removed without deleting staged links or source files. A torrent
        the client already holds when this looks is left alone: the look finds it, nothing is added or
        removed, and the client is not asked to add it again. After a failed add nothing is removed; only a
        torrent this call added is cleaned up. A duplicate is recognised: 5.2 and later answer 409, which the
        lookup confirms, and older clients answer "Fails.", which add() raises before any recheck.
        """
        _, _, v2, _ = package.info(data)
        ids = [h for h in (v1, v2, v2[:40] if v2 else None) if h and h.strip("0")]
        if existing := self.find_by_hash(*ids):
            raise _already(existing)
        try:
            ids.extend(self.add(data, save_dir, paused=True, stopped=True))
        except urllib.error.HTTPError as error:
            if error.code == 409:
                # 5.2+: no torrent was added. A torrent found by its infohashes was added elsewhere since the
                # look; otherwise the refusal was something else (an unusable save path, say).
                if current := self.find(*ids):
                    raise _already(current) from None
                raise RuntimeError("qBittorrent did not take the torrent (HTTP 409)") from None
            raise
        try:
            torrent_hash = self._wait_for_added(ids)["hash"]
            self.call("torrents/recheck", {"hashes": torrent_hash})
            if self._wait_for_recheck(torrent_hash, ids, timeout):
                self._start(torrent_hash)
                return RecheckStatus.SEEDING
            self.remove(torrent_hash)
            return RecheckStatus.INCOMPLETE
        except BaseException:
            self._discard(ids)
            raise

    def _discard(self, ids):
        """Remove the torrent this call added, after a later step failed. Only ever called once the add returned."""
        with contextlib.suppress(Exception):
            if current := self.find(*ids):
                self.remove(current["hash"])

    def remove(self, torrent_hash):
        """Remove a torrent but keep its files on disk."""
        self.call("torrents/delete", {"hashes": torrent_hash, "deleteFiles": "false"})

    def force_start(self, v2):
        """Seed a v2 torrent even when the queue is full (qBittorrent queues past 3 active uploads by default).
        Its id here is the v2 infohash cut to 40 digits; the full one is ignored."""
        self.call("torrents/setForceStart", {"hashes": v2[:40], "value": "true"})

    def add_tracker(self, infohash, url):
        """Add one tracker URL to a torrent (enabling announce-to-all first)."""
        h = infohash[:40]  # qBittorrent ids a v2 torrent by its hash cut to 40 digits
        if url in self.trackers(h):
            return
        self.ensure_announce_all()
        self.call("torrents/addTrackers", {"hash": h, "urls": url})

    def ensure_announce_all(self):
        """Announce to every tracker in every tier. qBittorrent's default stops at the first tracker that
        answers, so a keyed tracker added after the site ones would never hear from it. This changes a
        qBittorrent setting for every torrent, so it asks first (-y answers yes). True if it changed."""
        from pirateface.seed import user  # user imports this module

        prefs = json.loads(self.call("app/preferences"))
        if not (prefs.get("announce_to_all_trackers") and prefs.get("announce_to_all_tiers")):
            print(
                "    qBittorrent announces to the first tracker that answers, so your seeding tracker would not\n"
                "    hear from it. pf can turn on Options > Advanced > Always announce to all trackers in a tier /\n"
                "    to all tiers. This applies to every torrent in qBittorrent."
            )
            if not user.YES and user.ask("    Type yes to change it: ") != "yes":
                raise user.SeedError("qBittorrent settings left unchanged")
            self.call(
                "app/setPreferences",
                {"json": json.dumps({"announce_to_all_trackers": True, "announce_to_all_tiers": True})},
            )
            return True
        return False

    def update_trackers(self, mine):
        extra = (
            " Turned on Options > Advanced > Always announce to all trackers in a tier / to all tiers."
            if self.ensure_announce_all()
            else ""
        )

        def mutate(t, urls):
            h = t["hash"]
            old = [u for u in urls if KEYED.match(u)]
            if old:
                self.call("torrents/removeTrackers", {"hash": h, "urls": "|".join(old)})
            self.call("torrents/addTrackers", {"hash": h, "urls": mine})

        added, current, skipped, changed = tracker_update_loop(
            self.torrents(), mine, lambda t: self.trackers(t["hash"]), mutate
        )
        if changed:
            self.call("torrents/reannounce", {"hashes": "|".join(t["hash"] for t in changed)})
        return added, current, skipped, extra

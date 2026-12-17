import argparse
import math
import os
import re
import sys
import time

import pirateface._internal.boot  # noqa: F401  # uv tools skip .pth files

_WORK_NAME = re.compile(r"[A-Za-z0-9._-]{1,24}")


def _work_name(value):
    if not _WORK_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("use 1 to 24 letters, digits, dots, underscores or hyphens")
    return value


def _swarm_settings(config, args):
    """Apply the download's swarm settings before the libtorrent session exists. Explicit CLI flags win;
    otherwise the environment-provided defaults from config.py stand."""
    config.SWARM_NO_UPLOAD = args.no_upload or config.SWARM_NO_UPLOAD
    config.SWARM_NO_DHT = args.no_dht or config.SWARM_NO_DHT
    if args.upload_rate is not None:
        config.SWARM_UPLOAD_RATE = args.upload_rate
    if args.download_rate is not None:
        config.SWARM_DOWNLOAD_RATE = args.download_rate


def _validate(value, cast, ok, message):
    """argparse `type` for a number: a value that is unparsable or outside `ok` is rejected with one message."""
    try:
        parsed = cast(value)
    except ValueError:
        raise argparse.ArgumentTypeError(message) from None
    if not ok(parsed):
        raise argparse.ArgumentTypeError(message)
    return parsed


def _max_size(value):
    return _validate(value, int, lambda n: n >= 0, "use a whole number of GiB (0 = no limit)")


def _dual_seed_limit(value):
    return _validate(value, int, lambda n: n >= 0, "use a whole number of torrents (0 or more)")


def _max_ram_gb(value):
    return _validate(
        value,
        float,
        lambda n: n >= 0 and math.isfinite(n),
        "use a non-negative number of GiB (0 = disable RAM budget)",
    )


def _download_rate(value):
    return _validate(value, float, lambda n: n > 0 and math.isfinite(n), "use a positive number of MB/s")


def _connections(value):
    from pirateface.work.source import MAX_CONNECTIONS

    return _validate(value, int, lambda n: 1 <= n <= MAX_CONNECTIONS, f"use a whole number from 1 to {MAX_CONNECTIONS}")


def _swarm_rate(value):
    """Decimal MB/s as libtorrent's bytes per second, refusing what libtorrent would silently clamp to unlimited."""
    try:
        bytes_per_second = int(float(value) * 1_000_000)
    except (ValueError, OverflowError):
        bytes_per_second = 0
    if not 1 <= bytes_per_second <= 2**31 - 1:
        raise argparse.ArgumentTypeError("use a rate between 1 byte/s and 2147 MB/s")
    return bytes_per_second


def _fleet_budget(value):
    """--budget as a byte count: a human binary size (200G, 1.5T) or a bare whole number of bytes."""
    from pirateface.fleet.size import parse_budget

    try:
        return parse_budget(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


_SMART_SEED_DESCRIPTION = (
    "Smart Seeding pledges a disk budget. The node downloads the individual model files the network "
    "needs most -- ranked by scarcity and demand -- into a dedicated folder, and seeds them from there. It "
    "re-checks the plan about every 45 minutes and evicts only the files the plan names, and only when "
    "higher-priority files need the space. Files are only ever placed inside the Smart Seeding directory; user "
    "download folders are never touched. Keeps running to keep seeding; Ctrl-C stops it. With --client "
    "qbittorrent the torrents run in qBittorrent instead, which keeps seeding after pf stops; pf runs to follow the plan."
)


def _add_smart_seed_options(fl, budget_required=True):
    """The --budget/--dir/--max-down/--max-up/--client options: required on pf smart-seed, optional (and activating) on pf seed."""
    budget_help = "disk space to pledge: a size like 200G or 1.5T (binary units), or a whole number of bytes"
    if not budget_required:
        budget_help += " (activates Smart Seeding)"
    fl.add_argument(
        "--budget",
        required=budget_required,
        default=None,
        type=_fleet_budget,
        metavar="SIZE",
        help=budget_help,
    )
    fl.add_argument(
        "--dir",
        metavar="PATH",
        help="the Smart Seeding directory (default: a fleet subdirectory of the CLI's cache directory)",
    )
    fl.add_argument(
        "--max-down",
        dest="max_down",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap Smart Seeding's download at this many decimal MB/s (default: unlimited)",
    )
    fl.add_argument(
        "--max-up",
        dest="max_up",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap Smart Seeding's upload at this many decimal MB/s (default: unlimited)",
    )
    fl.add_argument(
        "--client",
        choices=("internal", "qbittorrent"),
        default=None,
        help="where the torrents run: pf's own session (internal, the default; seeds while pf runs) or "
        "qBittorrent over its Web UI (QBT_URL, QBT_USER, QBT_PASS; keeps seeding after pf stops). "
        "qBittorrent must see --dir at the same path",
    )


def _hashing_threads(value):
    """Reject an invalid thread count before starting work or acquiring a lease."""
    from pirateface.seed.submit.helpers import MAX_HASHING_THREADS

    try:
        threads = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if not 1 <= threads <= MAX_HASHING_THREADS:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_HASHING_THREADS}")
    return threads


def _missing_from_repo(error):
    """True only when the file's metadata request said it is not in the repo: an offline or swarm-only GET also
    reports EntryNotFound, and its own message is the one the user needs."""
    request = getattr(error.response, "request", None)
    return request is not None and request.method == "HEAD"


def _file_path(value):
    from pirateface.listing import unsafe_path

    if why := unsafe_path(value, windows=os.name == "nt"):
        raise argparse.ArgumentTypeError(why)
    return value


def _save_torrent(torrent, target, repo_id, accept_terms=None):
    """Write the .torrent the download used, when the caller asked for it; nothing else changes."""
    if not target:
        return
    try:
        torrent.save_torrent(target, repo_id, accept_terms=accept_terms)
    except torrent.Unavailable:
        print("[pirateface] no .torrent saved: this repo has no swarm", file=sys.stderr)


def _index(module, do_sync):
    from pirateface import ui

    try:
        date = module.sync() if do_sync else module.build()
        models = module.count() if date else 0
    except Exception as e:  # no peers, no disk: say it once instead of a traceback
        print(f"could not read the index: {e}")
        return 1
    if date is None:
        print("no cached index yet: run `pf index --sync` once, while Pirate Face is reachable")
        return 1
    if module.broken():
        print("a removals list could not be read, so this copy answers nothing: run `pf index --sync`")
        return 1
    rows = [("build", date), ("models", f"{models:,}"), ("in", str(module.SHARDS))]
    if not models:
        rows.append(("next", "run `pf index --sync` if this should not be empty"))
    said = module.state()
    mirrored = module.infohash_of(said.get("magnet") or "")
    found = module.published()
    if found and mirrored and found[1] != mirrored:
        rows.append(("next", "a newer build is available: run `pf index --sync`"))
    if synced := said.get("synced"):
        rows.append(("mirrored", time.strftime("%Y-%m-%d %H:%M", time.localtime(synced))))
    # The report goes through the same writer as every other fact: one line each, labels aligned.
    ui.aligned(rows)
    return 0


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    try:
        return _main()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        sys.exit(130)  # Ctrl-C is how pf work is meant to stop: a message, not a traceback


def _main():
    p = argparse.ArgumentParser(
        prog="pf",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Get a model, seed it, then add the layers the swarm can use.\n"
            "\n"
            "  pf download <repo|magnet>    swarm, then Hugging Face -- or the DHT from a magnet\n"
            "  pf seed <repo|magnet>        seed the listing, or submit it -- a magnet or infohash, no site\n"
            "  pf seed --update-per-file    per-file swarms for what you already seed\n"
            "  pf seed --upgrade org/model  v1 only becomes hybrid v1+v2\n"
            "  pf seed --dual-seed          1.1 twin alongside 1.0, same bytes (qBittorrent/spill)\n"
            "  pf work --once               one queued model, from Hugging Face\n"
            "  pf seed --budget SIZE          pledge disk space; auto-rotate the most-needed model files (pf smart-seed)\n"
            "  pf restore PATH              put a .torrent back on a listing\n"
            "  pf index [--sync|--add]      show the cached index, mirror it, or add it to qBittorrent\n"
            "  pf keep publish|resolve      a magnet pointer on the DHT, found by repo id\n"
            "  pf find-model FILE           what listed models hold this file (sha256)\n"
            "  pf origin <path...>          where local model files came from (--index for offline)\n"
            "  pf dedupe                    find duplicate Hugging Face cache blobs (--apply to hardlink)"
        ),
    )
    from pirateface.client.api import VERSION

    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True, title="commands")
    d = sub.add_parser(
        "download",
        help="get a model into the Hugging Face cache",
        description="A magnet or infohash is fetched with no Pirate Face tracker or index: no fallback, and the files are "
        "not checked against any listing. A magnet also uses its own trackers and web seeds; a bare infohash is over "
        "the DHT only.",
    )
    d.add_argument("repo_id", help="a repo id, or a magnet:? URI or bare infohash (40-hex v1, 64-hex v2)")
    d.add_argument("--revision")
    d.add_argument("--local-dir", help="put the files in this folder instead of the Hugging Face cache")
    d.add_argument("--hf-first", action="store_true", help="Hugging Face first, the swarm only when it fails")
    d.add_argument(
        "--accept-terms",
        metavar="TERMS_ID",
        help="accept the listing's license terms before the swarm (from the site's 403 error message)",
    )
    d.add_argument(
        "--file",
        dest="files",
        action="append",
        type=_file_path,
        metavar="PATH",
        help="download only this file, repeatable (a repo id only: a magnet or infohash carries every file)",
    )
    d.add_argument(
        "--max-upload-rate",
        dest="upload_rate",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap the swarm's upload at this many decimal MB/s (default: unlimited)",
    )
    d.add_argument(
        "--no-upload",
        action="store_true",
        help="share nothing while downloading: libtorrent has no true zero, so uploads are capped at a byte a second",
    )
    d.add_argument(
        "--no-dht",
        action="store_true",
        help="no DHT: peers come from the torrent's trackers and web seeds only",
    )
    d.add_argument(
        "--save-torrent",
        metavar="PATH",
        help="also write the torrent's .torrent here (metainfo only, no trackers)",
    )
    d.add_argument(
        "--max-download-rate",
        dest="download_rate",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap the swarm's download at this many decimal MB/s (default: unlimited)",
    )
    s = sub.add_parser(
        "seed",
        help="seed it on Pirate Face, or submit it and seed it",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Seeds the model if Pirate Face lists it. Otherwise builds the torrent, checks it against "
        "Hugging Face, adds it to your torrent client and submits it. Files are only read, never changed or uploaded.\n"
        "\n"
        "--budget SIZE activates Smart Seeding instead: the swarm downloads and seeds the most-needed model files,\n"
        "into a dedicated folder (the same command as pf smart-seed --budget SIZE).\n"
        "\n"
        "A bare infohash is seeded over the DHT only; a magnet also uses its own trackers and web seeds. The Pirate "
        "Face tracker only serves listed models, so it adds no peers and this does not count toward your contribution. "
        "Its FOLDER is the folder that holds the torrent's top folder, as --local-dir is for download, and qBittorrent "
        "writes any missing pieces.",
    )
    model = s.add_argument_group("model")
    model.add_argument("repo_id", nargs="?", help="Hugging Face id, author/model, or a magnet:? URI or infohash")
    model.add_argument(
        "folder",
        nargs="?",
        help="the model's files (default: the Hugging Face cache, downloading if needed); for a magnet or infohash, "
        "the folder that holds the torrent's top folder",
    )
    model.add_argument("--revision", help="commit the files came from (default: Hugging Face's, when the hashes match)")
    model.add_argument(
        "--accept-terms",
        metavar="TERMS_ID",
        help="accept the listing's license terms (from the site's 403 error message) before the swarm for this repo",
    )
    model.add_argument(
        "--hashing-threads",
        type=_hashing_threads,
        default=None,
        metavar="N",
        help="hash up to N files at once while building the torrent (1 to 256; default: 1, or PF_HASHING_THREADS; "
        "1 reads a disk in order)",
    )
    model.add_argument(
        "--hf-cache", action="store_true", help="every complete model in the Hugging Face cache, asking per model"
    )
    model.add_argument(
        "--from-cache",
        action="store_true",
        help="seed already-listed torrents from Hugging Face/Ollama cache files (qBittorrent required)",
    )
    model.add_argument(
        "--comfyui",
        metavar="DIR",
        help="also hash weight files under a ComfyUI models folder and match them by content hash "
        "(implies --from-cache)",
    )
    per_file = s.add_argument_group("per-file layer", "a swarm per shared file, on top of the model torrent")
    per_file.add_argument(
        "--update-per-file",
        action="store_true",
        help="add per-file swarms for the models you already seed in qBittorrent (no download, no submit)",
    )
    per_file.add_argument(
        "--per-file",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="also seed each file another upload shares (1 MiB or more) in its own swarm (qBittorrent; default on)",
    )
    hybrid = s.add_argument_group("hybrid layer", "v1 only has no per-file swarms; hybrid is v1 and v2")
    hybrid.add_argument(
        "--upgrade",
        action="store_true",
        help="with a repo: relist your v1 torrent of it as hybrid (v1 + v2) so its files get per-file swarms; "
        "without: switch torrents Pirate Face replaced to their replacement (qBittorrent)",
    )
    hybrid.add_argument(
        "--mine",
        action="store_true",
        help="with --upgrade: every v1-only torrent you submitted in qBittorrent; with --dual-seed: your "
        "v1-only submissions from the site (omit --mine to scan all Packing 1.0 torrents, including hybrid 1.0)",
    )
    dual = s.add_argument_group("v1.1 dual seeding", "keep the Packing 1.0 torrent and add the v1.1 twin alongside it")
    dual.add_argument(
        "--dual-seed",
        action="store_true",
        help="with an optional repo (or --mine, or nothing for the whole client): hardlink payload files and "
        "add the v1.1 torrent (info.name = org--repo@<commit_12>) alongside Packing 1.0 (qBittorrent/spill)",
    )
    dual.add_argument(
        "--dry-run",
        action="store_true",
        help="with --dual-seed: print planned hardlinks and torrent additions without modifying disk or client",
    )
    dual.add_argument(
        "--limit",
        type=_dual_seed_limit,
        default=None,
        metavar="N",
        help="with --dual-seed: upgrade at most N torrents in this run, smallest first (re-run to resume)",
    )
    dual.add_argument(
        "--max-ram-gb",
        dest="max_ram_gb",
        type=_max_ram_gb,
        default=None,
        metavar="GIB",
        help="with --dual-seed: cap estimated added client RAM per run in GiB (0 disables the RAM guard; default: auto)",
    )
    trackers = s.add_argument_group("trackers")
    trackers.add_argument(
        "--update-trackers", action="store_true", help="add your seeding tracker to torrents already seeding"
    )
    smart_seed = s.add_argument_group("smart seeding", "pledge a disk budget; the swarm downloads and seeds")
    _add_smart_seed_options(smart_seed, budget_required=False)
    s.add_argument("-y", "--yes", action="store_true", help="skip every prompt; only on the user's explicit OK")
    u = sub.add_parser(
        "submit",
        help="package a folder and submit the listing",
        description="Builds the hybrid torrent, hashes the files, checks them against Hugging Face, adds the torrent "
        "to your torrent client, then submits it. Files are only read, never changed or uploaded.",
    )
    u.add_argument("folder", nargs="?", help="the model's files")
    u.add_argument("--repo", help="Hugging Face id, author/model")
    u.add_argument("--revision", help="commit the files came from (default: Hugging Face's, when the hashes match)")
    u.add_argument(
        "--hashing-threads",
        type=_hashing_threads,
        default=None,
        metavar="N",
        help="hash up to N files at once while building the torrent (1 to 256; default: 1, or PF_HASHING_THREADS; "
        "1 reads a disk in order)",
    )
    u.add_argument("--name", help="torrent name (default: the folder's name)")
    u.add_argument("--out", help="where the .torrent and file links go (default: ./pirateface-NAME)")
    u.add_argument("--direct", action="store_true", help="your own model, not on Hugging Face: no Hugging Face check")
    u.add_argument("--license", help="license id from pirateface.co/api/licenses (direct listings, or none on HF)")
    u.add_argument("--web-seed", help="direct listings: https base URL serving BASE/NAME/PATH (BEP 19)")
    u.add_argument(
        "--dry-run",
        action="store_true",
        help="build and print everything; writes the output folder, but adds nothing to your torrent client or submits nothing",
    )
    u.add_argument("-y", "--yes", action="store_true", help="skip every prompt; only on the user's explicit OK")
    w = sub.add_parser(
        "work",
        help="build the next queued model, streamed from Hugging Face",
        description="Leases one queued model from Pirate Face, streams its files from Hugging Face through memory, "
        "builds the hybrid torrent and submits it. No model bytes are written to disk; a private checkpoint "
        "stores hashes and progress so an interrupted run can resume. Loops until stopped (Ctrl-C).",
    )
    w.add_argument("--once", action="store_true", help="take one job and exit")
    w.add_argument(
        "--hashing-threads",
        type=_hashing_threads,
        default=1,
        metavar="N",
        help="stream and hash up to N files concurrently within one lease (1 to 256, default 1). "
        "Parallel jobs checkpoint at file boundaries and share --max-download-rate.",
    )
    w.add_argument(
        "--clear-progress",
        action="store_true",
        help="discard this worker's saved piece and file hashes; the lease is kept",
    )
    w.add_argument(
        "--name",
        type=_work_name,
        help="optional label shown next to your account name on the rescue board (1 to 24 letters, digits, . _ -)",
    )
    w.add_argument("--idle", type=int, default=300, help="seconds between checks when nothing is queued (default 300)")
    w.add_argument(
        "--max-size",
        type=_max_size,
        metavar="GiB",
        help="biggest model to take, in GiB; 0 means any size (default: the server's 500 GiB cap)",
    )
    w.add_argument(
        "--max-download-rate",
        type=_download_rate,
        metavar="MB/s",
        help="per-process Hugging Face download rate in decimal MB/s (default: unlimited)",
    )
    w.add_argument(
        "--connections",
        type=_connections,
        default=4,
        metavar="N",
        help="HTTP connections that fetch each file from Hugging Face at once, 1 to 8 (default 4)",
    )
    w.add_argument("-y", "--yes", action="store_true", help="skip the prompt; only on the user's explicit OK")
    fl = sub.add_parser(
        "smart-seed",
        help="pledge a disk budget; download and seed the most-needed model files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_SMART_SEED_DESCRIPTION,
    )
    _add_smart_seed_options(fl)
    r = sub.add_parser(
        "restore",
        help="put a missing .torrent back on a listing",
        description="Uploads one or more .torrent files (or a torrent client folder) to restore missing metadata on Pirate Face. Before anything is sent, the count and names are shown and a prompt asks for confirmation; -y skips it.",
    )
    r.add_argument(
        "paths", nargs="+", help=".torrent file(s) or folder(s) (e.g. qBittorrent BT_backup or Transmission torrents/)"
    )
    r.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    i = sub.add_parser(
        "index",
        help="the cached magnet index: show the build it holds, mirror one, or add it to qBittorrent",
        description="The index is what lets a download start while Pirate Face is down. Mirroring fetches the "
        "index torrent's shards into the cache, and replaces any cached copy the build names differently "
        "-- by size, or by a different sha256 for the same size where a digest has been recorded. Adding "
        "puts every magnet the index holds into qBittorrent with your seeding tracker on each new one.",
    )
    modes = i.add_mutually_exclusive_group()
    modes.add_argument("--sync", action="store_true", help="mirror the index torrent's shards into the cache now")
    modes.add_argument(
        "--add",
        action="store_true",
        help="add every magnet in the index to qBittorrent, your seeding tracker on each new one (qBittorrent required)",
    )
    i.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="skip the prompt (every model downloads in full, needing a lot of disk)",
    )
    f = sub.add_parser(
        "find-model",
        help="what listed model does this local file belong to (sha256)",
        description="Hash a local file and print every listed model whose sha256 it matches, via the site's "
        "/api/files/by-sha256 lookup. Only files the site lists (and that are at least 1 MiB) can match.",
    )
    f.add_argument("file", help="the local file to identify")

    from pirateface import dedupe, origin

    dedupe.register(sub)
    origin.register(sub)
    from pirateface import keep

    keep.register(sub)
    args = p.parse_args()

    if args.cmd == "seed":
        if args.budget is not None:
            if args.repo_id or args.folder:
                sys.exit("error: --budget activates Smart Seeding; do not pass a model repo or folder")
            args.cmd = "smart-seed"
        elif args.dir is not None or args.max_down is not None or args.max_up is not None or args.client is not None:
            sys.exit(
                "error: --dir, --max-down, --max-up and --client require --budget: "
                "pf seed --budget SIZE activates Smart Seeding"
            )

    if args.cmd == "index":
        from pirateface.index import mirror

        if args.add:
            from pirateface.index import add
            from pirateface.seed.user import SeedError

            try:
                return add.run(args.yes)
            except SeedError as e:
                sys.exit(f"error: {e}")
        return _index(mirror, args.sync)

    if args.cmd == "find-model":
        from pirateface.find import model

        return model.find(args.file)

    if args.cmd == "origin":
        return origin.run(args)

    if args.cmd == "work":
        from pirateface import work

        return work.run(args)

    if args.cmd == "smart-seed":
        from pirateface import fleet

        return fleet.run(args)

    if args.cmd == "restore":
        from pirateface import restore

        return restore.run(args)

    if args.cmd in ("seed", "submit"):
        from pirateface.seed import command

        return command.run(args)

    if args.cmd == "dedupe":
        return dedupe.run(args)

    if args.cmd == "keep":
        return keep.run(args)

    from pirateface import config, magnet, ui
    from pirateface._internal.regex import REPO_STRICT
    from pirateface.client import torrent
    from pirateface.client.files import Unavailable

    _swarm_settings(config, args)  # before either branch: the session is created on first use, either way
    if args.upload_rate is None and config.SWARM_UPLOAD_RATE_ERROR:
        sys.exit(f"error: {config.SWARM_UPLOAD_RATE_ERROR}")
    if config.SWARM_NO_UPLOAD and config.SWARM_UPLOAD_RATE:
        sys.exit(
            "error: no-upload can't be combined with a max upload rate "
            "(drop --no-upload/PF_NO_UPLOAD or --max-upload-rate/PF_MAX_UPLOAD_RATE)"
        )
    if not (m := magnet.target_magnet(args.repo_id)):
        if not REPO_STRICT.fullmatch(args.repo_id or ""):
            sys.exit(f"error: {magnet.NOT_A_TARGET.format(target=args.repo_id)}")
    else:
        if args.revision:
            sys.exit("error: --revision can't be used with a magnet or infohash")
        if args.hf_first:
            sys.exit("error: --hf-first can't be used with a magnet or infohash")
        if args.files:
            sys.exit("error: --file can't be used with a magnet or infohash: they carry every file")
        try:
            magnet.download(m, args.local_dir, args.save_torrent)
        except (
            TimeoutError,
            RuntimeError,
            Unavailable,
        ) as e:  # timeout, unsafe path, torrent error: a message, not a stack trace
            sys.exit(f"error: {e}")
        ui.star_hint()
        return

    from huggingface_hub import hf_hub_download, snapshot_download
    from huggingface_hub.errors import RemoteEntryNotFoundError

    if args.hf_first:
        os.environ["PF_HF_FIRST"] = "1"
    if args.accept_terms:
        os.environ["PF_ACCEPT_TERMS"] = args.accept_terms
    if args.files:
        # One file at a time: allow_patterns is a glob, so "model[1].bin" would also match other names, and a
        # pattern that matches nothing is not an error there. This names the file it cannot find instead.
        paths = []
        for name in dict.fromkeys(args.files):  # a repeated --file is one download
            try:
                paths.append(hf_hub_download(args.repo_id, name, revision=args.revision, local_dir=args.local_dir))
            except RemoteEntryNotFoundError as e:
                if not _missing_from_repo(e):
                    sys.exit(f"error: {e}")  # the swarm-only GET fallback: its own message is the useful one
                sys.exit(f"error: {args.repo_id} has no file {name}")
            except Exception as e:  # not an OSError-only path: huggingface_hub raises httpx2 errors
                sys.exit(f"error: {e}")
        _save_torrent(torrent, args.save_torrent, args.repo_id, args.accept_terms)
        ui.download_summary()
        print("\n".join(paths))
        ui.star_hint()
        return

    try:
        path = snapshot_download(args.repo_id, revision=args.revision, local_dir=args.local_dir)
    except Exception as e:  # not an OSError-only path: huggingface_hub raises httpx2 errors
        sys.exit(f"error: {e}")
    _save_torrent(torrent, args.save_torrent, args.repo_id, args.accept_terms)
    ui.download_summary()
    print(path)
    ui.star_hint()

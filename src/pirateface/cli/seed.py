import argparse
import sys

from pirateface.cli.arguments import _dual_seed_limit, _hashing_threads, _max_ram_gb
from pirateface.cli.smart_seed import _add_smart_seed_options


def register(sub):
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


def run(args):
    if args.budget is not None:
        if args.repo_id or args.folder:
            sys.exit("error: --budget activates Smart Seeding; do not pass a model repo or folder")
        args.cmd = "smart-seed"
        from pirateface.cli import smart_seed

        return smart_seed.run(args)
    if (
        args.dir is not None
        or args.build
        or args.max_size is not None
        or args.max_down is not None
        or args.max_up is not None
        or args.unrecorded is not None
        or args.stats_dir is not None
        or args.connections is not None
        or args.client is not None
    ):
        sys.exit(
            "error: --build, --client, --connections, --dir, --max-down, --max-size, --max-up, --stats-dir and "
            "--unrecorded require --budget: pf seed --budget SIZE activates Smart Seeding"
        )
    from pirateface.seed import command

    return command.run(args)

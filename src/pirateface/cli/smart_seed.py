import argparse
import sys

from pirateface.cli.arguments import _budget_or_zero, _connections, _hashing_threads, _max_size, _swarm_rate, _work_name

_SMART_SEED_DESCRIPTION = (
    "Smart Seeding pledges a disk budget. The node downloads the individual model files the network "
    "needs most -- ranked by scarcity and demand -- into a dedicated folder, and seeds them from there. It "
    "re-checks the plan about every 45 minutes and evicts only the files the plan names, and only when "
    "higher-priority files need the space. Files are only ever placed inside the Smart Seeding directory; user "
    "download folders are never touched. A saved account key is announced on its own tracker, which is what "
    "seeding points are counted from. Keeps running to keep seeding; Ctrl-C stops it. With --client "
    "qbittorrent the torrents run in qBittorrent instead, which keeps seeding after pf stops; pf runs to follow the plan."
)


def _add_smart_seed_options(fl, budget_required=True):
    """The --budget/--dir/--max-down/--max-up options: required on pf smart-seed, optional (and activating) on pf seed."""
    budget_help = "disk space to pledge: a size like 200G or 1.5T (binary units), or a whole number of bytes. "
    budget_help += "0 needs --build: models are built and submitted, and nothing is downloaded or kept"
    if not budget_required:
        budget_help += " (activates Smart Seeding)"
    fl.add_argument(
        "--budget",
        required=budget_required,
        default=None,
        type=_budget_or_zero,
        metavar="SIZE",
        help=budget_help,
    )
    fl.add_argument(
        "--build",
        action="store_true",
        help="also build queued models from Hugging Face, submit them under your account and seed them; needs your "
        "Pirate Face key. They take at most a quarter of --budget and are never removed automatically. A model that "
        "does not fit is still built and submitted, but not kept",
    )
    fl.add_argument(
        "--max-size",
        type=_max_size,
        metavar="GiB",
        help="with --build: biggest model to build, in GiB; 0 means any size (default: the server's 500 GiB cap)",
    )
    fl.add_argument(
        "--dir",
        metavar="PATH",
        help="the Smart Seeding directory (default: a fleet subdirectory of the CLI's cache directory)",
    )
    fl.add_argument(
        "--stats-dir",
        metavar="PATH",
        help="write live Smart Seeding JSON to PATH/smart-seed-PID.json every two seconds, outside --dir",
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
        "--unrecorded",
        choices=("ask", "delete", "keep"),
        help="files in the Smart Seeding directory that its manifest does not list (old-layout leftovers, "
        "interrupted fetches): ask at startup (default; no terminal, or no answer in 120 s, = keep), delete "
        "them, or keep them to repair by hand. Kept files count against the budget",
    )
    fl.add_argument(
        "--name",
        type=_work_name,
        help="optional label for this Smart Seeding node, sent with every beat and plan request "
        "(1 to 24 letters, digits, . _ -)",
    )
    fl.add_argument(
        "--connections",
        type=_connections,
        default=None,
        metavar="N",
        help="with --build: HTTP connections that fetch each file from Hugging Face at once, 1 to 8 (default 4)",
    )
    fl.add_argument(
        "--client",
        choices=("internal", "qbittorrent"),
        default=None,
        help="where the torrents run: pf's own session (internal, the default; seeds while pf runs) or "
        "qBittorrent over its Web UI (QBT_URL, QBT_USER, QBT_PASS; keeps seeding after pf stops). "
        "qBittorrent must see --dir at the same path. Not with --build",
    )


def register(sub):
    fl = sub.add_parser(
        "smart-seed",
        help="pledge a disk budget; download and seed the most-needed model files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_SMART_SEED_DESCRIPTION,
    )
    _add_smart_seed_options(fl)
    fl.add_argument(
        "--hashing-threads",
        type=_hashing_threads,
        default=None,
        metavar="N",
        help="with --build: hash up to N files at once (1 to 256; default: 1, or PF_HASHING_THREADS)",
    )


def run(args):
    if args.max_size is not None and not args.build:
        sys.exit("error: --max-size requires --build")
    if getattr(args, "connections", None) is not None and not args.build:
        sys.exit("error: --connections requires --build")
    if getattr(args, "hashing_threads", None) is not None and not args.build:
        sys.exit("error: --hashing-threads requires --build when a budget is set")
    if not args.budget and not args.build:
        sys.exit("error: --budget 0 needs --build; to download and seed, use a budget above zero bytes")
    if args.build and args.client == "qbittorrent":
        # The builder seeds from pf's own session, which would then run beside qBittorrent, outside its network settings.
        sys.exit("error: --build does not work with --client qbittorrent: built models are seeded by pf's own session")
    from pirateface import fleet

    return fleet.run(args)

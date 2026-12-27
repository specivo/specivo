"""The scale benchmark's command line: ``python -m bench <command>``.

- ``sizes``: the row counts and disk estimates of every scale (no database);
- ``generate --scale 1/100``: migrate, seed and load the bench database;
- ``run``: time the service calls per reader, warm and cold, with plans, and write a result file;
- ``concurrency``: simulated users over HTTP against the real app (added to a result file with ``--into``);
- ``mirror``: the load check of issue mirroring, on a dataset of its own;
- ``compare A.json B.json``: exit 1 when B regressed against A.

The stack and its database come from :mod:`bench.env`; see ``bench/README.md``.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from bench import compare as compare_mod
from bench.env import REPO_ROOT
from bench.scale import NAMED_SCALES, estimate_bytes, human_bytes, parse_scale, sizes_for

RESULTS_DIR = Path(__file__).resolve().parent / "results"


def _sizes(_args: argparse.Namespace) -> int:
    for name, fraction in NAMED_SCALES.items():
        sizes = sizes_for(fraction)
        disk = estimate_bytes(sizes)
        print(
            f"{name:>6}: {sizes.issues:>11,} issues  {sizes.journals:>12,} journals  "
            f"{sizes.search_chunks:>12,} chunks  {sizes.audit_rows:>13,} audit rows  "
            f"{sizes.ai_usage_entries:>11,} AI usage  disk about {human_bytes(disk['total'])}"
        )
    return 0


def _generate(args: argparse.Namespace) -> int:
    from bench import generate

    fraction = parse_scale(args.scale)
    disk = estimate_bytes(sizes_for(fraction))["total"]
    if disk > args.max_disk_gb * (1 << 30):
        print(
            f"scale {args.scale} needs about {human_bytes(disk)}, over --max-disk-gb {args.max_disk_gb}",
            file=sys.stderr,
        )
        return 2
    free = generate.free_disk_bytes()
    if free is not None and disk > free:
        print(
            f"scale {args.scale} needs about {human_bytes(disk)}, but the bench volume has {human_bytes(free)} free"
            " (on Docker Desktop: the Docker VM's disk)",
            file=sys.stderr,
        )
        return 2
    anchor = date.fromisoformat(args.anchor) if args.anchor else datetime.now(UTC).date()
    meta = generate.run(fraction, args.seed, anchor)
    print(f"generated scale {meta['scale']} (seed {meta['seed']}, anchor {meta['anchor']})")
    for table, count in meta["counts"].items():
        print(f"  {table:<22} {count:>12,}")
    return 0


def _default_output(prefix: str) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    return RESULTS_DIR / f"{prefix}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"


def _run(args: argparse.Namespace) -> int:
    from bench import runner

    out = Path(args.out).resolve() if args.out else _default_output("run")
    options = runner.Options(
        repeat=args.repeat,
        cold=args.cold,
        only=args.only or [],
        readers=args.readers or [],
        explain=not args.no_explain,
        explain_writes=args.explain_writes,
    )
    result = runner.run(options)
    runner.write(result, out)
    print(runner.summary(result))
    print(f"result: {out}")
    return 0 if args.no_fail or result["passed"] else 1


def _concurrency(args: argparse.Namespace) -> int:
    from bench import concurrency

    out = Path(args.into).resolve() if args.into else _default_output("concurrency")
    result = concurrency.run(users=args.users, duration=args.duration, think=(args.think_min, args.think_max))
    concurrency.write(result, out)
    print(concurrency.summary(result))
    print(f"result: {out}")
    return 0


def _mirror(args: argparse.Namespace) -> int:
    from bench.mirror import run as mirror_run
    from bench.stats import write_result

    out = Path(args.out).resolve() if args.out else _default_output("mirror")
    result = mirror_run.run(links=args.links, deliveries=args.deliveries, load=not args.plans_only)
    write_result(out, result)
    print(mirror_run.summary(result))
    print(f"result: {out}")
    return 1 if mirror_run.misses(result) else 0


def _compare(args: argparse.Namespace) -> int:
    result = compare_mod.compare_files(
        Path(args.before), Path(args.after), threshold=args.threshold, min_delta_ms=args.min_delta_ms, force=args.force
    )
    print(compare_mod.render(result))
    return 0 if result.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m bench", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("sizes", help="row counts and disk estimates per scale").set_defaults(func=_sizes)

    gen = sub.add_parser("generate", help="migrate, seed and load the bench database")
    gen.add_argument("--scale", default="1/100", help="1/100, 1/10, full, or a fraction (default 1/100)")
    gen.add_argument("--seed", type=int, default=42)
    gen.add_argument("--anchor", help="the day the data ends on (YYYY-MM-DD, default today, UTC)")
    gen.add_argument("--max-disk-gb", type=float, default=5.0, help="refuse a scale whose estimate is larger")
    gen.set_defaults(func=_generate)

    run = sub.add_parser("run", help="time the service calls and write a result file")
    run.add_argument("--out", help="result file (default bench/results/run-<time>.json)")
    run.add_argument("--repeat", type=int, default=10, help="warm runs per scenario and reader (default 10)")
    run.add_argument("--cold", choices=("restart", "discard", "none"), default="restart")
    run.add_argument("--only", nargs="*", help="scenario names or groups to run")
    run.add_argument("--readers", nargs="*", help="readers to run as (default: all four)")
    run.add_argument("--no-explain", action="store_true", help="skip EXPLAIN (ANALYZE, BUFFERS)")
    run.add_argument(
        "--explain-writes", action="store_true", help="also EXPLAIN ANALYZE a write's slowest statement (rolled back)"
    )
    run.add_argument("--no-fail", action="store_true", help="exit 0 even when a target is missed")
    run.set_defaults(func=_run)

    conc = sub.add_parser("concurrency", help="simulated users over HTTP against the real app")
    conc.add_argument("--users", type=int, default=30)
    conc.add_argument("--duration", type=float, default=60.0, help="seconds (default 60)")
    conc.add_argument("--think-min", type=float, default=0.5)
    conc.add_argument("--think-max", type=float, default=2.0)
    conc.add_argument("--into", help="add the numbers to this result file (default a new file)")
    conc.set_defaults(func=_concurrency)

    mirror = sub.add_parser("mirror", help="load check of issue mirroring (webhook bursts, a backlog, plans)")
    mirror.add_argument("--links", type=int, default=100_000, help="mirrored issues to load (default 100000)")
    mirror.add_argument("--deliveries", type=int, default=100_000, help="rows of the delivery log (default 100000)")
    mirror.add_argument("--plans-only", action="store_true", help="skip the runs over HTTP")
    mirror.add_argument("--out", help="result file (default bench/results/mirror-<time>.json)")
    mirror.set_defaults(func=_mirror)

    cmp_ = sub.add_parser("compare", help="exit 1 when the second result regressed against the first")
    cmp_.add_argument("before")
    cmp_.add_argument("after")
    cmp_.add_argument("--threshold", type=float, default=compare_mod.DEFAULT_THRESHOLD)
    cmp_.add_argument("--min-delta-ms", type=float, default=compare_mod.DEFAULT_MIN_DELTA_MS)
    cmp_.add_argument("--force", action="store_true", help="compare runs of different datasets or settings")
    cmp_.set_defaults(func=_compare)
    return parser


def main(argv: list[str] | None = None) -> int:
    # The commands run in a scratch directory (no .env there): keep the repository importable.
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("specivo").setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

"""The simulator CLI — `python -m reg.sim`. **Layer B**: this emits ground truth."""

from __future__ import annotations

import argparse
import os
import sys
import textwrap
from collections.abc import Sequence
from pathlib import Path

from reg import __version__
from reg.scenarios import MOBILE_SCENARIOS, SCENARIOS, Scenario, scenario
from reg.stream import FLOAT_PRECISION, read_comments, write_frames

EXIT_OK = 0
EXIT_USAGE = 2

PROVENANCE_VERSION = 2

DEFAULT_SEED = 0

PROVENANCE_BANNER = f"reg-sim provenance v{PROVENANCE_VERSION}"


def provenance(scn: Scenario, seed: int) -> list[str]:
    """The `key=value` lines recording what produced a stream."""
    return [
        PROVENANCE_BANNER,
        f"reg_version={__version__}",
        f"scenario={scn.name}",
        f"seed={seed}",
        f"dt={scn.dt}",
        f"duration={scn.duration}",
        f"frames={scn.n_frames}",
        f"float_precision={FLOAT_PRECISION}",
    ]


def parse_provenance(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read a stream's provenance block back as a mapping. `{}` if it has none."""
    fields: dict[str, str] = {}
    for line in read_comments(path):
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def simulate(name: str, seed: int, out: str | os.PathLike[str]) -> Path:
    """Write the raw stream for one scenario at one seed. Returns the path."""
    scn = scenario(name)
    frames = tuple(scn.states(seed))
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    return write_frames(frames, path, comments=provenance(scn, seed))


def _seed(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from None
    if value < 0:
        raise argparse.ArgumentTypeError(
            f"{value}: seeds must be >= 0 (numpy's SeedSequence rejects negative "
            "entropy). Refusing rather than taking the absolute value, which "
            "would make two runs labelled with different seeds identical."
        )
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m reg.sim",
        description=(
            "Write the deterministic ground-truth state stream for one named "
            "scenario. Same scenario and seed, same bytes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--scenario",
        metavar="NAME",
        help=(
            f"one of: {', '.join(SCENARIOS)}; or one of the mobile fixtures "
            f"{', '.join(MOBILE_SCENARIOS)}. Run --list for what each is for."
        ),
    )
    parser.add_argument(
        "--seed",
        type=_seed,
        default=DEFAULT_SEED,
        metavar="N",
        help=(
            f"perturbs the scenario waypoints (default: {DEFAULT_SEED}). Recorded "
            "in the output either way, so an artifact never leaves it ambiguous."
        ),
    )
    parser.add_argument(
        "--out",
        metavar="PATH",
        help="CSV to write; parent directories are created. No default.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print the scenario names and what each one is for, then exit",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    if args.list:
        for heading, registry in (
            ("the fixed-base fixtures", SCENARIOS),
            ("the mobile fixtures (docs/mobile-base.md §7)", MOBILE_SCENARIOS),
        ):
            print(f"# {heading}")
            for name, scn in registry.items():
                print(name)
                print(
                    textwrap.fill(
                        scn.description,
                        width=76,
                        initial_indent="    ",
                        subsequent_indent="    ",
                    )
                )
        return EXIT_OK

    if args.scenario is None:
        parser.error(
            "--scenario is required and has no default. Run --list for the names."
        )
    if args.out is None:
        parser.error(
            "--out is required and has no default: writing an audit artifact to a "
            "path nobody named is how runs get lost."
        )

    try:
        path = simulate(args.scenario, args.seed, args.out)
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return EXIT_USAGE

    print(
        f"wrote {path}: scenario={args.scenario} seed={args.seed} "
        f"frames={scenario(args.scenario).n_frames} bytes={path.stat().st_size}"
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

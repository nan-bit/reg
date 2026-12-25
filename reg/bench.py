"""The compression benchmark — **Claim 1, the commercial argument**."""

from __future__ import annotations

import argparse
import bisect
import concurrent.futures
import csv
import gzip
import io
import hashlib
import math
import multiprocessing
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal, TypeVar

import numpy as np
from shapely.ops import unary_union

from reg import __version__, graph, store
from reg.chain import KEY_BYTES, ROLES, Keyring, write_keyring
from reg.envelope import SUBSTEP_DT
from reg.identity import DPIA_NONE, Disclosures, RunIdentity
from reg.kinematics import ORIGIN_FRAME, link_polygons

from reg.query import (
    CHAIN_VERIFIED,
    COULD_NOT_EVALUATE,
    EDGE_LAYER,
    LAYER_A,
    LAYER_B,
    OCCURRENCE_LAYER,
    PERMITTED_OUTCOME,
    QueryError,
    available_layers,
    declared_bound,
    did_contact_occur,
    frame_period,
    frame_times,
    min_separation,
    run_interval,
    separation_timeline,
    time_of_closest_approach,
    verify_chain,
    violations,
)
from reg.query import verdicts as verdicts_of_declaration
from reg.scenarios import DEFAULT_DT, SCENARIOS, Scenario, long_run, scenario
from reg.sim import DEFAULT_SEED, provenance
from reg.stream import FLOAT_PRECISION, read_frames, write_frames
from reg.tolerances import (
    DISTANCE_TOL_M,
    TIME_TOL_S,
    distance_bucket,
    quantize_distance,
    quantize_time,
)
from reg.types import Limits, LimitSource, ProprioState
from reg.world import World

__all__ = [
    "AGREE",
    "BASE_CONTROL_RATE_HZ",
    "BENCH_DISCLOSURES",
    "BENCH_IDENTITY",
    "BYTES_PER_HOUR_EXTRAPOLATION",
    "CLAIM_1_SUCCESS_RATIO",
    "COULD_NOT_EVALUATE",
    "DISAGREE",
    "GZIP_COMPRESSLEVEL",
    "INDEX_LABEL",
    "MET",
    "NOT_MET",
    "OCCURRENCE_LEVEL",
    "PER_FRAME_LEVEL",
    "QUESTION",
    "EXCLUDED",
    "PRICED",
    "RESOLUTION_DECLARATION_HORIZON_S",
    "RESOLUTION_FRAME_COUNT",
    "RESOLUTION_LEVELS",
    "RESOLUTION_QUERIES",
    "RESOLUTION_REPLAN_INTERVAL_S",
    "RESOLUTION_WATCHDOG_PERIOD_S",
    "RETAINED_CLAUSES_NOT_IN_THE_QUESTION_SET",
    "SCALING_FRAME_COUNTS",
    "SCALING_N_SAMPLES",
    "SUPPORTED_QUESTIONS",
    "TIMING_REPEATS",
    "TRANSITION_LEVEL",
    "WALL_CLOCK_COLUMNS",
    "AttestationAnswers",
    "AttestationTruth",
    "BenchError",
    "ControlRatePoint",
    "Crossover",
    "GroundTruth",
    "LevelAnswers",
    "LevelCheck",
    "ResolutionCurve",
    "ResolutionPoint",
    "ResolutionQuery",
    "ScalingPoint",
    "ScenarioResult",
    "SeparationCheck",
    "Sizes",
    "SupportedQuestion",
    "Timing",
    "agreement",
    "answers_at_level",
    "attestation_truth",
    "check_level",
    "coverage",
    "measurement_keyring",
    "claim_verdict",
    "compression_ratio",
    "control_rate_run_seconds",
    "crossover",
    "frames_at_rate",
    "ground_truth_from_csv",
    "gzip_bytes",
    "main",
    "materialize_level",
    "min_separation_from_csv",
    "min_separation_from_graph",
    "render",
    "run_control_rate_study",
    "run_resolution_curve",
    "run_scaling_point",
    "run_scenario",
    "run_scenarios",
    "sensor_projection_bytes",
    "sublinearity_shortfall",
    "table_bytes",
]

EXIT_OK = 0

EXIT_CHECK_FAILED = 1
EXIT_USAGE = 2

GZIP_COMPRESSLEVEL = 9

GZIP_MTIME = 0

TIMING_REPEATS = 3

WALL_CLOCK_COLUMNS: tuple[str, ...] = ("graph", "raw CSV", "speedup")

QUESTION = "minimum robot-to-human separation over the run"

BENCH_IDENTITY = RunIdentity.declare(
    run_start="1970-01-01T00:00:00Z",
    unit_id="bench-not-a-unit",
    operator_id="bench-not-an-operator",
)

BENCH_DISCLOSURES = Disclosures.declare(
    worker_notice=(
        "not-applicable no system entered service: these artifacts are "
        "benchmark output from a simulator"
    ),
    dpia_reference=DPIA_NONE,
    operator_id_kind="direct-identifier",
)

AGREE = "AGREE"
DISAGREE = "DISAGREE"

Verdict = Literal["AGREE", "DISAGREE", "COULD-NOT-EVALUATE"]

CLAIM_1_SUCCESS_RATIO = 100.0

MET = "MET"
NOT_MET = "NOT MET"

SCALING_FRAME_COUNTS: tuple[int, ...] = (300, 1_000, 3_000, 10_000, 30_000)

SCALING_N_SAMPLES = 16


OCCURRENCE_LEVEL = "occurrence"

TRANSITION_LEVEL = "transition"

PER_FRAME_LEVEL = "per-frame"

RESOLUTION_LEVELS: tuple[str, ...] = (
    OCCURRENCE_LEVEL,
    TRANSITION_LEVEL,
    PER_FRAME_LEVEL,
)

RESOLUTION_FRAME_COUNT = 3_000

SECONDS_PER_HOUR = 3_600.0

BYTES_PER_HOUR_EXTRAPOLATION = (
    "**`bytes/hour` extrapolates a run shorter than an hour, fixed cost and "
    "all.** It is `size x 3600 / run seconds`, so the artifact's *fixed* "
    "schema-and-index cost is scaled to an hour alongside its per-frame cost "
    "and the figure **overstates** the hourly rate — by most at the smallest "
    "levels, where that fixed cost is the largest share of the file. Separating "
    "the two terms means fitting `size = fixed + per-frame x frames` across run "
    "lengths, which is a different study (`--scaling`) and an extrapolation "
    "besides, so no figure here has the fixed term removed."
)


BASE_CONTROL_RATE_HZ = 1.0 / DEFAULT_DT


RESOLUTION_REPLAN_INTERVAL_S = 0.5

RESOLUTION_DECLARATION_HORIZON_S = 0.5

RESOLUTION_WATCHDOG_PERIOD_S = 1.0

_KEYRING_DOMAIN = "reg.bench measurement keyring — NOT A SECRET"


def measurement_keyring(seed: int) -> Keyring:
    """A keyring derived from the run seed. **These MACs attest to nothing.**"""
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise BenchError(
            f"seed must be an int, got {type(seed).__name__}. The measurement "
            "keyring is a function of it and has to round-trip exactly."
        )
    return Keyring.from_material(
        **{
            role: hashlib.sha256(
                f"{_KEYRING_DOMAIN}/{role}/seed={seed}".encode()
            ).digest()[:KEY_BYTES]
            for role in ROLES
        }
    )

SEPARATION_TOLERANCE_M = DISTANCE_TOL_M


class BenchError(Exception):
    """The benchmark could not produce a number it was asked for."""


@dataclass(frozen=True)
class Sizes:
    """The four byte counts every ratio in the report is built from."""

    raw_csv: int
    gzip_csv: int
    sqlite: int
    gzip_sqlite: int

    @property
    def ratio_vs_raw(self) -> float:
        """Raw CSV bytes per byte of graph. The number a reader arrives with."""
        return compression_ratio(self.raw_csv, self.sqlite)

    @property
    def ratio_vs_gzip_csv(self) -> float:
        """**The headline.** Best-case baseline over the artifact on disk."""
        return compression_ratio(self.gzip_csv, self.sqlite)

    @property
    def ratio_like_for_like(self) -> float:
        """Both sides gzipped. Larger than the headline, and secondary to it."""
        return compression_ratio(self.gzip_csv, self.gzip_sqlite)


@dataclass(frozen=True)
class Timing:
    """Wall-clock for one query path. **Not deterministic** — see the module"""

    seconds: float
    repeats: int


@dataclass(frozen=True)
class SeparationCheck:
    """The fixed question, answered twice, with a verdict that can say no."""

    verdict: Verdict
    graph_answer: float | None
    csv_answer: float | None
    tolerance: float
    graph_timing: Timing
    csv_timing: Timing

    @property
    def difference(self) -> float | None:
        if self.graph_answer is None or self.csv_answer is None:
            return None
        return abs(self.graph_answer - self.csv_answer)

    @property
    def speedup(self) -> float | None:
        """How many times faster the graph path was. `None` if either path was"""
        if self.graph_timing.seconds <= 0.0 or self.csv_timing.seconds <= 0.0:
            return None
        return self.csv_timing.seconds / self.graph_timing.seconds


@dataclass(frozen=True)
class ScenarioResult:
    """Everything the report says about one scenario."""

    scenario: str
    frames: int
    nodes: dict[str, int]
    edges: dict[str, int]
    sizes: Sizes
    check: SeparationCheck
    tables: dict[str, int] | None

    @property
    def total_nodes(self) -> int:
        return sum(self.nodes.values())

    @property
    def total_edges(self) -> int:
        return sum(self.edges.values())


@dataclass(frozen=True)
class ScalingPoint:
    """One run length, measured. The unit of the scaling table (issue #30)."""

    result: ScenarioResult
    n_samples: int
    frame_period_s: float

    @property
    def frames(self) -> int:
        return self.result.frames

    @property
    def seconds(self) -> float:
        """Robot time in this run: frames are a sampling rate, not a duration."""
        return (self.result.frames - 1) * float(self.frame_period_s)

    @property
    def sizes(self) -> Sizes:
        return self.result.sizes

    @property
    def ratio(self) -> float:
        """The headline ratio at this length: gzipped CSV over SQLite on disk."""
        return self.result.sizes.ratio_vs_gzip_csv


@dataclass(frozen=True)
class Crossover:
    """Where the ratio passes 1.0 — **among the lengths actually measured**."""

    crossed_at: int | None
    largest_measured: int
    smallest_measured: int
    fell_back_below: tuple[int, ...]


def crossover(points: Sequence[ScalingPoint]) -> Crossover:
    """The crossover among `points`. Measured lengths only; nothing is fitted."""
    if not points:
        raise BenchError(
            "no scaling points, so there is nothing to look for a crossover in. "
            "An empty ladder would report 'no crossover' — which is a finding "
            "about the ratio, and this is the absence of a measurement."
        )
    ordered = sorted(points, key=lambda p: p.frames)
    crossed = next((p.frames for p in ordered if p.ratio >= 1.0), None)
    fell_back = (
        tuple(p.frames for p in ordered if p.frames > crossed and p.ratio < 1.0)
        if crossed is not None
        else ()
    )
    return Crossover(
        crossed_at=crossed,
        largest_measured=ordered[-1].frames,
        smallest_measured=ordered[0].frames,
        fell_back_below=fell_back,
    )


def claim_verdict(ratio: float) -> str:
    """`MET` or `NOT MET` against Claim 1's stated success criterion."""
    return MET if float(ratio) >= CLAIM_1_SUCCESS_RATIO else NOT_MET


_TABLE_LABELS: tuple[str, ...] = (
    "node",
    *[t for t, _ in store.NODE_TABLES.values()],
    "edge",
    store.EDGE_BASIS_TABLE,
    "meta",
)
INDEX_LABEL = "indexes + schema"


def table_bytes(sqlite_path: str | Path) -> dict[str, int] | None:
    """Bytes per table in the artifact, from SQLite's own `dbstat`. Or `None`."""
    conn = store.connect(sqlite_path)
    try:
        try:
            rows = conn.execute(
                "SELECT name, sum(pgsize) AS bytes FROM dbstat GROUP BY name"
            ).fetchall()
        except sqlite3.OperationalError:
            return None
        out: dict[str, int] = {label: 0 for label in (*_TABLE_LABELS, INDEX_LABEL)}
        for row in rows:
            name = str(row["name"])
            label = name if name in out else INDEX_LABEL
            out[label] += int(row["bytes"] or 0)
    finally:
        conn.close()
    return out


def compression_ratio(baseline_bytes: int, artifact_bytes: int) -> float:
    """`baseline_bytes / artifact_bytes`, refusing the degenerate cases."""
    baseline_bytes = int(baseline_bytes)
    artifact_bytes = int(artifact_bytes)
    if artifact_bytes <= 0:
        raise BenchError(
            f"artifact is {artifact_bytes} bytes, so a compression ratio against "
            "it is a division by zero. An empty artifact is a build that did not "
            "happen, not infinite compression."
        )
    if baseline_bytes <= 0:
        raise BenchError(
            f"baseline is {baseline_bytes} bytes. A ratio against an empty "
            "baseline is zero, which would read as 'the graph is larger' rather "
            "than as 'the baseline was never written'."
        )
    return baseline_bytes / artifact_bytes


def sensor_projection_bytes(raw_csv_bytes: int, multiplier: float) -> int:
    """Projected bytes for a "realistic sensor" stream. **Not a measurement.**"""
    raw_csv_bytes = int(raw_csv_bytes)
    multiplier = float(multiplier)
    if raw_csv_bytes <= 0:
        raise BenchError(
            f"raw stream is {raw_csv_bytes} bytes; there is nothing to project "
            "from."
        )
    if not multiplier >= 1.0:
        raise BenchError(
            f"sensor multiplier is {multiplier}. A realistic sensor stream is "
            "richer than this simulator's state stream, so the multiplier is at "
            "least 1; below that the 'projection' shrinks the baseline while "
            "still being labelled conservative."
        )
    return int(round(raw_csv_bytes * multiplier))


def agreement(
    graph_answer: float | None, csv_answer: float | None, tolerance: float
) -> Verdict:
    """The verdict for one cross-check. Three outcomes, and the third stays third."""
    tolerance = float(tolerance)
    if tolerance < 0.0:
        raise BenchError(
            f"tolerance is {tolerance}; a negative tolerance makes every "
            "comparison fail for a reason that has nothing to do with the graph."
        )
    if graph_answer is None or csv_answer is None:
        return COULD_NOT_EVALUATE
    return AGREE if abs(graph_answer - csv_answer) <= tolerance else DISAGREE


@dataclass(frozen=True)
class ColumnRule:
    """One rule of the stream-column classifier: a name, a layer, and a reason."""

    pattern: str
    layer: str
    what: str

    def matches(self, column: str) -> bool:
        return re.fullmatch(self.pattern, column) is not None


COLUMN_RULES: tuple[ColumnRule, ...] = (
    ColumnRule(r"t", LAYER_A, "the time base"),
    ColumnRule(r"q_\d+", LAYER_A, "a joint angle"),
    ColumnRule(r"qd_\d+", LAYER_A, "a joint velocity"),
    ColumnRule(
        r"human_(?:x|y|vx|vy)",
        LAYER_B,
        "the human's ground-truth pose or velocity",
    ),
    ColumnRule(
        r"obs_\d+_(?:id|kind|x|y|r)",
        LAYER_B,
        "an obstacle's identity, kind or pose",
    ),
    ColumnRule(
        r"base_(?:vx|vy|omega)",
        LAYER_A,
        "the base's body-frame linear or yaw rate — what a wheel encoder "
        "measures, admitted on the same terms as a joint velocity",
    ),
    ColumnRule(
        r"base_vel_source",
        LAYER_A,
        "the provenance of the base's body-frame rates — proprioceptive or "
        "derived; it travels with the block it describes, and see "
        "docs/limitations.md §11 for what a static per-column rule cannot say "
        "about a `derived` one",
    ),
    ColumnRule(
        r"base_pose_(?:x|y|theta|source)",
        LAYER_B,
        "the base's room-frame pose, or the provenance of that pose — a "
        "statement about the robot's relationship to a map or a frame somebody "
        "defined, and Layer B structurally",
    ),
)


def column_layer(column: str) -> str:
    """`LAYER_A` or `LAYER_B` for one stream column, or a refusal."""
    for rule in COLUMN_RULES:
        if rule.matches(column):
            return rule.layer
    raise BenchError(
        f"stream column {column!r} matches no rule in "
        f"reg.bench.COLUMN_RULES, so which side of the Layer A / Layer B "
        "boundary it falls on is not known. It is not assumed to describe the "
        "world: the split is what the incumbent comparison is computed over, "
        "and a wrong split is a figure nothing goes red about. Add a rule "
        f"naming the layer. Known patterns: "
        f"{[rule.pattern for rule in COLUMN_RULES]}."
    )


def proprioceptive_columns(header: Sequence[str]) -> list[str]:
    """`t` and the per-joint `q`/`qd` columns, in header order."""
    unknown = [
        column
        for column in header
        if not any(rule.matches(column) for rule in COLUMN_RULES)
    ]
    if unknown:
        raise BenchError(
            f"header carries {len(unknown)} column(s) with no rule in "
            f"reg.bench.COLUMN_RULES: {unknown}. The Layer A / Layer B split "
            "of this header cannot be computed, and it is not computed as if "
            "they were Layer B — that would move the column split Claim 1's "
            "comparison is measured over without anything saying so. Add a "
            f"rule naming the layer of each. Header: {list(header)!r}"
        )
    return [c for c in header if column_layer(c) == LAYER_A]


def gzip_bytes_of_columns(path: str | Path, columns: Sequence[str]) -> int:
    """The named columns of `path`, as CSV, gzipped at `GZIP_COMPRESSLEVEL`."""
    path = Path(path)
    rows = [
        line for line in path.read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    ]
    reader = csv.reader(rows)
    header = next(reader)
    missing = [c for c in columns if c not in header]
    if missing:
        raise BenchError(
            f"{path} is missing {missing}, which this comparison needs. A "
            "subset silently narrowed to whatever happened to be present would "
            "price two different things and call them the same."
        )
    idx = [header.index(c) for c in columns]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(list(columns))
    for row in reader:
        writer.writerow([row[i] for i in idx])
    return len(
        gzip.compress(
            buf.getvalue().encode("utf-8"),
            compresslevel=GZIP_COMPRESSLEVEL,
            mtime=GZIP_MTIME,
        )
    )


def gzip_bytes(path: str | Path) -> int:
    """Size of `path` gzipped at `GZIP_COMPRESSLEVEL`, in bytes."""
    path = Path(path)
    data = path.read_bytes()
    if not data:
        raise BenchError(
            f"{path} is empty. A zero-byte file is a step of the pipeline that "
            "did not run, and gzipping it would put a 20-byte header into the "
            "table as though it were a compressed stream."
        )
    return len(
        gzip.compress(data, compresslevel=GZIP_COMPRESSLEVEL, mtime=GZIP_MTIME)
    )


def min_separation_from_graph(
    sqlite_path: str | Path, entity_id: str = graph.HUMAN_ENTITY_ID
) -> float | None:
    """`QUESTION`, from the artifact alone. `None` if it cannot be answered."""
    conn = store.connect(sqlite_path)
    try:
        answer = min_separation(conn, str(entity_id))
    except QueryError:
        return None
    finally:
        conn.close()
    return float(answer.value) if answer.answered else None  # type: ignore[arg-type]


def min_separation_from_csv(csv_path: str | Path, world: World) -> float | None:
    """`QUESTION`, recomputed from the raw stream. The ground truth to compare to."""
    best: float | None = None
    for frame in read_frames(csv_path):
        body = unary_union(link_polygons(frame.proprio(), world.limits, ORIGIN_FRAME))
        distance = float(body.distance(world.human_polygon(frame.human_pos)))
        best = distance if best is None else min(best, distance)
    return best


def _timed(
    answer: Callable[[], float | None], repeats: int, label: str
) -> tuple[float | None, Timing]:
    """Run `answer` `repeats` times; return its answer and the median duration."""
    repeats = int(repeats)
    if repeats < 1:
        raise BenchError(f"{label}: repeats={repeats}; nothing would be measured.")

    durations: list[float] = []
    answers: list[float | None] = []
    for _ in range(repeats):
        start = time.perf_counter()
        answers.append(answer())
        durations.append(time.perf_counter() - start)

    if any(a != answers[0] for a in answers[1:]):
        raise BenchError(
            f"{label}: the same query answered {answers!r} across {repeats} "
            "repeats of the same input. One of these is wrong and there is no "
            "way to tell which; refusing to report a median of them."
        )
    return answers[0], Timing(seconds=statistics.median(durations), repeats=repeats)


def run_scenario(
    name: str,
    work_dir: str | Path,
    *,
    seed: int,
    horizon: float,
    n_samples: int,
    envelope_seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    timing_repeats: int = TIMING_REPEATS,
) -> ScenarioResult:
    """Simulate, build, measure. Every parameter is required and none is guessed."""
    return _measure(
        scenario(name),
        work_dir,
        seed=seed,
        horizon=horizon,
        n_samples=n_samples,
        envelope_seed=envelope_seed,
        substep_dt=substep_dt,
        occurrence_resolution_s=occurrence_resolution_s,
        timing_repeats=timing_repeats,
        records=None,
    )


_T = TypeVar("_T")


def _process_pool(jobs: int) -> concurrent.futures.Executor:
    """A pool of `jobs` **spawned** worker processes."""
    return concurrent.futures.ProcessPoolExecutor(
        max_workers=jobs, mp_context=multiprocessing.get_context("spawn")
    )


def _in_submission_order(
    calls: Sequence[Callable[[], _T]],
    *,
    jobs: int,
    executor_factory: Callable[[int], concurrent.futures.Executor] | None = None,
) -> list[_T]:
    """Run `calls` concurrently, `jobs` at a time, results in **submission order**."""
    jobs = int(jobs)
    if jobs < 1:
        raise BenchError(f"jobs={jobs}: no worker would run anything.")
    factory = _process_pool if executor_factory is None else executor_factory
    pool = factory(jobs)
    try:
        futures = [pool.submit(call) for call in calls]
        return [future.result() for future in futures]
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def run_scenarios(
    names: Sequence[str],
    work_dir: str | Path,
    *,
    jobs: int | None,
    seed: int,
    horizon: float,
    n_samples: int,
    envelope_seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    progress: Callable[[str], None] | None = None,
    executor_factory: Callable[[int], concurrent.futures.Executor] | None = None,
) -> list[ScenarioResult]:
    """Measure each of `names`, in `names` order, serially or `jobs` at a time."""
    names = list(names)
    calls = [
        partial(
            run_scenario,
            name,
            work_dir,
            seed=seed,
            horizon=horizon,
            n_samples=n_samples,
            envelope_seed=envelope_seed,
            substep_dt=substep_dt,
            occurrence_resolution_s=occurrence_resolution_s,
        )
        for name in names
    ]

    if jobs is None:
        results: list[ScenarioResult] = []
        for name, call in zip(names, calls):
            if progress is not None:
                progress(f"benchmarking {name}")
            results.append(call())
        return results

    if progress is not None:
        progress(
            f"benchmarking {len(names)} scenario(s) {jobs} at a time "
            f"({', '.join(names)})"
        )
    return _in_submission_order(calls, jobs=jobs, executor_factory=executor_factory)


def run_scaling_point(
    frames: int,
    work_dir: str | Path,
    *,
    seed: int,
    horizon: float,
    n_samples: int,
    envelope_seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    timing_repeats: int = TIMING_REPEATS,
) -> ScalingPoint:
    """One rung of the scaling ladder: the long-run fixture at `frames` frames."""
    scn = long_run(frames)
    return ScalingPoint(
        result=_measure(
            scn,
            work_dir,
            seed=seed,
            horizon=horizon,
            n_samples=n_samples,
            envelope_seed=envelope_seed,
            substep_dt=substep_dt,
            occurrence_resolution_s=occurrence_resolution_s,
            timing_repeats=timing_repeats,
            records=None,
        ),
        n_samples=int(n_samples),
        frame_period_s=scn.dt,
    )


@dataclass(frozen=True)
class ResolutionQuery:
    """One question the curve asks at every level, and how agreement is judged."""

    name: str
    question: str
    predicate: str
    tolerance: float | None
    unit: str
    layer: str

    def __post_init__(self) -> None:
        if self.layer not in (LAYER_A, LAYER_B):
            raise BenchError(
                f"{self.name}: layer is {self.layer!r}, which is neither "
                f"{LAYER_A!r} nor {LAYER_B!r}. An untagged question cannot be "
                "counted towards 'the certifiable layer is retained in full', "
                "which is a claim this report makes from these tags."
            )


RESOLUTION_QUERIES: tuple[ResolutionQuery, ...] = (
    ResolutionQuery(
        name="min_separation",
        question="the minimum robot-to-human separation over the run",
        predicate="|d_level - d_csv| <= DISTANCE_TOL_M",
        tolerance=DISTANCE_TOL_M,
        unit="m",
        layer=LAYER_B,
    ),
    ResolutionQuery(
        name="time_of_closest_approach",
        question="when the closest approach to the human happened",
        predicate=(
            "|t_level - t| <= TIME_TOL_S for some frame t whose separation is "
            "within DISTANCE_TOL_M of the run's minimum"
        ),
        tolerance=TIME_TOL_S,
        unit="s",
        layer=LAYER_B,
    ),
    ResolutionQuery(
        name="separation_timeline",
        question=(
            "the robot-to-human separation at every frame "
            "(`separation_timeline` of docs/lossiness.md's supported set, in "
            "full)"
        ),
        predicate="per sampled frame, |d_level - d_csv| <= DISTANCE_TOL_M",
        tolerance=DISTANCE_TOL_M,
        unit="m",
        layer=LAYER_B,
    ),
    ResolutionQuery(
        name="did_contact_occur",
        question="whether the robot body and the human ever intersected",
        predicate="exact equality — a missed or invented contact is a failure",
        tolerance=None,
        unit="",
        layer=LAYER_B,
    ),
    ResolutionQuery(
        name="declared_bound",
        question=(
            "every Declaration in force at one instant, in full — the clause "
            "docs/lossiness.md Retained #4 makes"
        ),
        predicate=(
            "exact equality of (declaration_id, seq, t_issued, horizon, "
            "action_class) against the emitted stream, and the region each "
            "claimed must still be reachable from the record"
        ),
        tolerance=None,
        unit="",
        layer=LAYER_A,
    ),
    ResolutionQuery(
        name="violations",
        question=(
            "every commanded action that was not permitted, with its fault code "
            "and the declaration it was raised against (Retained #6, faults with "
            "full attribution)"
        ),
        predicate=(
            "exact set equality of (verdict_id, seq, t, outcome, fault, "
            "declaration_id) — a missed or invented fault is a failure"
        ),
        tolerance=None,
        unit="",
        layer=LAYER_A,
    ),
    ResolutionQuery(
        name="verdicts",
        question=(
            "every Verdict adjudicating one declaration, in full — Retained #5, "
            "including the bound a CLAMP actually applied"
        ),
        predicate=(
            "exact equality of (verdict_id, seq, t, outcome, fault) against the "
            "emitted stream; a verdict the record clamped must still name an "
            "applied region"
        ),
        tolerance=None,
        unit="",
        layer=LAYER_A,
    ),
    ResolutionQuery(
        name="verify_chain",
        question=(
            "both hash chains, walked end to end under the key that signed them "
            "(Retained #7, the complete hash chain)"
        ),
        predicate=(
            "VERIFIED, and the number of records walked on each chain equals "
            "the number the run emitted — a chain that verified over a truncated "
            "record is not a chain that verified"
        ),
        tolerance=None,
        unit="",
        layer=LAYER_A,
    ),
)


PRICED = "PRICED"

EXCLUDED = "EXCLUDED"


@dataclass(frozen=True)
class SupportedQuestion:
    """One question of docs/lossiness.md's supported set, and its bucket here."""

    name: str
    layer: str
    status: str
    reason: str

    def __post_init__(self) -> None:
        if self.status not in (PRICED, EXCLUDED):
            raise BenchError(f"{self.name}: {self.status!r} is not a coverage status")
        if not self.reason:
            raise BenchError(
                f"{self.name}: a coverage row with no reason is an omission with "
                "a label on it."
            )


SUPPORTED_QUESTIONS: tuple[SupportedQuestion, ...] = (
    SupportedQuestion(
        name="separation_timeline",
        layer=LAYER_B,
        status=PRICED,
        reason=(
            "asked in full, plus its two scalar reductions `min_separation` and "
            "`time_of_closest_approach`"
        ),
    ),
    SupportedQuestion(
        name="first_envelope_intersection",
        layer=LAYER_B,
        status=EXCLUDED,
        reason=(
            "the only ground truth available here is recomputing an envelope per "
            "frame with `reg.envelope`, which is the builder's own computation. "
            "A check whose ground truth reruns the code under test cannot fail, "
            "and shipping one would be the 'harness that has only ever been run "
            "against a healthy graph' docs/lossiness.md rules out"
        ),
    ),
    SupportedQuestion(
        name="frames_at_risk",
        layer=LAYER_B,
        status=EXCLUDED,
        reason=(
            "it takes a **threshold** and nothing supplies one. This project "
            "does not invent a threshold to make a table wider (AGENTS.md, "
            "'never invent a default'), and a distance picked here would be "
            "indistinguishable downstream from one somebody chose. The metric it "
            "thresholds is priced in full by `separation_timeline`"
        ),
    ),
    SupportedQuestion(
        name="reachable_entities",
        layer=LAYER_B,
        status=EXCLUDED,
        reason="the envelope again — same reason as `first_envelope_intersection`",
    ),
    SupportedQuestion(
        name="declared_bound",
        layer=LAYER_A,
        status=PRICED,
        reason="added by issue #59, against the declaration stream the run emitted",
    ),
    SupportedQuestion(
        name="violations",
        layer=LAYER_A,
        status=PRICED,
        reason="added by issue #59, against the verdict stream the run emitted",
    ),
    SupportedQuestion(
        name="verdicts",
        layer=LAYER_A,
        status=PRICED,
        reason="added by issue #59, against the verdict stream the run emitted",
    ),
    SupportedQuestion(
        name="verify_chain",
        layer=LAYER_A,
        status=PRICED,
        reason=(
            "added by issue #59, walked under `measurement_keyring` against the "
            "record lengths the run emitted"
        ),
    ),
    SupportedQuestion(
        name="incident_report",
        layer="A + B",
        status=EXCLUDED,
        reason=(
            "a composition of the eight above, so its agreement is the "
            "conjunction of theirs and pricing it separately would count the "
            "same evidence twice under a new name. Its scene clause also "
            "inherits the envelope exclusion, so it could not come back clean "
            "here for a reason that has nothing to do with resolution"
        ),
    ),
)

RETAINED_CLAUSES_NOT_IN_THE_QUESTION_SET: tuple[tuple[str, str], ...] = (
    (
        "Retained #1 — every topological relationship",
        "partly priced: CONTACT by `did_contact_occur`, SEPARATION's metric by "
        "`separation_timeline`, INTERSECTS only through the excluded "
        "`first_envelope_intersection`",
    ),
    (
        "Retained #9 — the layer tag on every edge",
        "not a question: Claim 3's predicate, derived from the edge type by "
        "`reg.store.EDGE_SPECS`, so no level can answer it right or wrong",
    ),
)


def coverage() -> tuple[int, int]:
    """`(priced, total)` over `SUPPORTED_QUESTIONS`. The report's headline"""
    return (
        sum(1 for q in SUPPORTED_QUESTIONS if q.status == PRICED),
        len(SUPPORTED_QUESTIONS),
    )


_UNASKED = {q.name for q in SUPPORTED_QUESTIONS if q.status == PRICED} - {
    q.name for q in RESOLUTION_QUERIES
}
if _UNASKED:  # pragma: no cover - construction-time invariant
    raise BenchError(
        f"{sorted(_UNASKED)} are marked {PRICED} in SUPPORTED_QUESTIONS and are "
        "not in RESOLUTION_QUERIES, so the coverage line would claim a question "
        "the table never asks."
    )
del _UNASKED


@dataclass(frozen=True)
class AttestationTruth:
    """Layer A ground truth: **the record stream the run emitted**, reduced."""

    declaration_count: int
    verdict_count: int
    fault_count: int

    t_probe: float
    declared_at_probe: tuple[tuple[str, int, float, float, str], ...]

    violations: tuple[tuple[str, int, float, str, str | None, str | None], ...]

    probe_declaration_id: str
    adjudications_of_probe: tuple[
        tuple[str, int, float, str, str | None, bool], ...
    ]


@dataclass(frozen=True)
class GroundTruth:
    """The Layer B answers recomputed from the raw stream. Computed **once**."""

    min_separation: float | None
    t_closest_approach: float | None
    closest_approach_candidates: tuple[float, ...]
    timeline: tuple[tuple[float, float], ...]
    contact_occurred: bool
    attestation: AttestationTruth | None

    @property
    def frames(self) -> int:
        return len(self.timeline)


@dataclass(frozen=True)
class AttestationAnswers:
    """What one level can say about the record, with `None` for "it cannot say"."""

    declared_at_probe: tuple[tuple[str, int, float, float, str], ...] | None
    declared_regions_present: bool | None
    violations: tuple[tuple[str, int, float, str, str | None, str | None], ...] | None
    adjudications_of_probe: (
        tuple[tuple[str, int, float, str, str | None, bool], ...] | None
    )
    chain: tuple[str, int, int] | None


@dataclass(frozen=True)
class LevelAnswers:
    """What one resolution level can say, with `None` for "it cannot say"."""

    min_separation: float | None
    t_closest_approach: float | None
    timeline: tuple[tuple[float, float], ...] | None
    contact_occurred: bool | None
    attestation: AttestationAnswers | None


@dataclass(frozen=True)
class LevelCheck:
    """One query, at one level, with a verdict that can say no."""

    query: str
    verdict: Verdict
    detail: str


@dataclass(frozen=True)
class ResolutionPoint:
    """One level, measured: what it costs and what it can still answer."""

    level: str
    timestamp_resolution_s: float
    size_bytes: int
    nodes: int
    edges: int
    occurrences: int
    records: int
    run_seconds: float
    checks: tuple[LevelCheck, ...]
    tables: dict[str, int] | None

    @property
    def lost(self) -> tuple[str, ...]:
        """The questions this level does **not** answer, by name."""
        return tuple(c.query for c in self.checks if c.verdict != AGREE)

    @property
    def bytes_per_hour(self) -> float:
        """The retention rate — **the headline for this table**."""
        if self.run_seconds <= 0.0:
            raise BenchError(
                f"{self.level}: the run is {self.run_seconds} s of robot time, so "
                "a per-hour rate over it is a division by zero. A run of no "
                "duration is a measurement that did not happen."
            )
        return self.size_bytes * SECONDS_PER_HOUR / self.run_seconds

    @property
    def verdict(self) -> Verdict:
        """The level's overall verdict. **The third never resolves to the first.**"""
        verdicts = {c.verdict for c in self.checks}
        if not verdicts:
            return COULD_NOT_EVALUATE
        if DISAGREE in verdicts:
            return DISAGREE
        if COULD_NOT_EVALUATE in verdicts:
            return COULD_NOT_EVALUATE
        return AGREE


@dataclass(frozen=True)
class ResolutionCurve:
    """The whole curve: one build, three views, one ground truth."""

    scenario: str
    frames: int
    frame_period_s: float
    n_samples: int
    occurrence_resolution_s: float
    source: ScenarioResult
    truth: GroundTruth
    points: tuple[ResolutionPoint, ...]
    replan_interval_s: float
    declaration_horizon_s: float
    watchdog_period_s: float

    @property
    def run_seconds(self) -> float:
        return (self.frames - 1) * float(self.frame_period_s)

    @property
    def attestation_counts(self) -> dict[str, int]:
        """What Layer A the build actually contains. **All four, always.**"""
        attestation = self.truth.attestation
        if attestation is None:
            return {
                "declarations": 0,
                "verdicts": 0,
                "faults": 0,
                "chain_records": 0,
            }
        return {
            "declarations": attestation.declaration_count,
            "verdicts": attestation.verdict_count,
            "faults": attestation.fault_count,
            "chain_records": (
                attestation.declaration_count + attestation.verdict_count
            ),
        }

    @property
    def layer_a_is_resolution_independent(self) -> bool:
        """Whether every Layer A question `AGREE`s at **every** level."""
        layer_a = {q.name for q in RESOLUTION_QUERIES if q.layer == LAYER_A}
        if not layer_a or self.truth.attestation is None or not self.points:
            return False
        return all(
            check.verdict == AGREE
            for point in self.points
            for check in point.checks
            if check.query in layer_a
        )


def _view_path(work_dir: str | Path, level: str) -> Path:
    """Where one level's view lives under `work_dir`."""
    return Path(work_dir) / "views" / f"{level}.sqlite"


def _work_paths(scn: Scenario, work_dir: str | Path) -> tuple[Path, Path]:
    """Where one scenario's stream and artifact live under `work_dir`."""
    work_dir = Path(work_dir)
    return work_dir / f"{scn.name}.csv", work_dir / f"{scn.name}.sqlite"


def _write_stream(scn: Scenario, seed: int, path: Path) -> Path:
    """The raw stream for a `Scenario` object, byte-identical to `reg.sim`."""
    return write_frames(tuple(scn.states(seed)), path, comments=provenance(scn, seed))


def _measure(
    scn: Scenario,
    work_dir: str | Path,
    *,
    seed: int,
    horizon: float,
    n_samples: int,
    envelope_seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    timing_repeats: int,
    records: graph.AttestationRecords | None,
) -> ScenarioResult:
    """Simulate one scenario, build its graph, and measure both. No defaults."""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    csv_path, sqlite_path = _work_paths(scn, work_dir)

    _write_stream(scn, seed, csv_path)
    result = graph.build(
        csv_path,
        sqlite_path,
        scn.world.limits,
        identity=BENCH_IDENTITY,
        disclosures=BENCH_DISCLOSURES,
        human_radius=scn.world.human_radius,
        horizon=horizon,
        n_samples=n_samples,
        seed=envelope_seed,
        substep_dt=substep_dt,
        occurrence_resolution_s=occurrence_resolution_s,
        records=records,
    )

    sizes = Sizes(
        raw_csv=csv_path.stat().st_size,
        gzip_csv=gzip_bytes(csv_path),
        sqlite=result.size_bytes,
        gzip_sqlite=gzip_bytes(sqlite_path),
    )

    graph_answer, graph_timing = _timed(
        lambda: min_separation_from_graph(sqlite_path),
        timing_repeats,
        f"{scn.name}: graph query",
    )
    csv_answer, csv_timing = _timed(
        lambda: min_separation_from_csv(csv_path, scn.world),
        timing_repeats,
        f"{scn.name}: raw CSV query",
    )

    return ScenarioResult(
        scenario=scn.name,
        frames=result.frames,
        nodes=dict(result.nodes),
        edges=dict(result.edges),
        sizes=sizes,
        tables=table_bytes(sqlite_path),
        check=SeparationCheck(
            verdict=agreement(graph_answer, csv_answer, SEPARATION_TOLERANCE_M),
            graph_answer=graph_answer,
            csv_answer=csv_answer,
            tolerance=SEPARATION_TOLERANCE_M,
            graph_timing=graph_timing,
            csv_timing=csv_timing,
        ),
    )


def _asking(conn: sqlite3.Connection, what: str, ask):
    """Call a `reg.query` reader, restating its refusal as a `BenchError`."""
    try:
        return ask(conn)
    except QueryError as exc:
        raise BenchError(f"{what}: {exc}") from exc


def materialize_level(
    source: str | Path, level: str, out_path: str | Path
) -> Path:
    """Write the `level` view of an already-built artifact. Never rebuilds."""
    if level not in RESOLUTION_LEVELS:
        raise BenchError(
            f"{level!r} is not a resolution level. Known levels: "
            f"{list(RESOLUTION_LEVELS)}. The curve is a comparison between named "
            "views of one build, so a level nobody defined has no retention rule "
            "and its byte count would mean nothing."
        )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.unlink(missing_ok=True)
    shutil.copyfile(Path(source), out_path)

    conn = store.connect(out_path)
    try:
        if level == OCCURRENCE_LEVEL:
            conn.execute("DELETE FROM edge")
            conn.execute(f"DELETE FROM {store.EDGE_BASIS_TABLE}")  # noqa: S608
            store.drop_nodes(conn, "Envelope")
            store.drop_nodes(conn, "RobotConfig")
        else:
            store.drop_nodes(conn, "Occurrence")
        if level == PER_FRAME_LEVEL:
            _expand_to_frames(conn)
        conn.commit()
        conn.execute("VACUUM")
        conn.commit()
    finally:
        conn.close()
    return out_path


_EXPANDED_EDGE_TYPES: tuple[str, ...] = (
    "HAS_ENVELOPE",
    "INTERSECTS",
    "SEPARATION",
    "CONTACT",
)


def _expand_to_frames(conn: sqlite3.Connection) -> None:
    """Replace every relationship interval with one row per frame it covers."""
    times = _asking(conn, "the per-frame view", frame_times)
    rows = [
        row
        for row in store.read_edges(conn)
        if str(row["type"]) in _EXPANDED_EDGE_TYPES
    ]
    bases = {
        int(row["edge_id"]): store.edge_basis(conn, int(row["edge_id"]))
        for row in rows
    }
    period = _asking(conn, "the per-frame view", frame_period)
    placeholders = ", ".join("?" for _ in _EXPANDED_EDGE_TYPES)
    conn.execute(
        f"DELETE FROM {store.EDGE_BASIS_TABLE} WHERE edge_id IN "  # noqa: S608
        f"(SELECT edge_id FROM edge WHERE type IN ({placeholders}))",
        _EXPANDED_EDGE_TYPES,
    )
    conn.execute(
        f"DELETE FROM edge WHERE type IN ({placeholders})",  # noqa: S608 - literals
        _EXPANDED_EDGE_TYPES,
    )
    for row in rows:
        t_start = float(row["t_start"])
        t_end = float(row["t_end"])
        lo = bisect.bisect_left(times, t_start)
        hi = bisect.bisect_right(times, t_end)
        covered = list(times[lo:hi])
        if not covered:
            covered = [t_start] if t_start == t_end else []
            if not covered:  # pragma: no cover - endpoints are frame times
                raise BenchError(
                    f"edge {row['edge_id']} spans [{t_start}, {t_end}], which "
                    f"contains no frame at period {period}. The per-frame view "
                    "would have to invent one."
                )
        basis = bases[int(row["edge_id"])]
        for t in covered:
            cursor = conn.execute(
                """
                INSERT INTO edge (type, layer, src_kind, src_key, dst_kind,
                                  dst_key, t_start, t_end, overlap_area,
                                  min_distance)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["type"],
                    row["layer"],
                    row["src_kind"],
                    row["src_key"],
                    row["dst_kind"],
                    row["dst_key"],
                    t,
                    t,
                    row["overlap_area"],
                    row["min_distance"],
                ),
            )
            conn.executemany(
                f"INSERT INTO {store.EDGE_BASIS_TABLE} "  # noqa: S608
                "(edge_id, seq, input, value, provenance, layer) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        cursor.lastrowid,
                        seq,
                        item.name,
                        item.value,
                        item.provenance,
                        item.layer,
                    )
                    for seq, item in enumerate(basis)
                ],
            )


def attestation_truth(records: graph.AttestationRecords) -> AttestationTruth:
    """Layer A ground truth from the emitted record stream. Never from the file."""
    declarations = records.declarations
    verdicts = records.verdicts
    if not declarations:
        raise BenchError(
            "this run emitted no declaration, so there is no instant to ask "
            "`declared_bound` about and no record for `verdicts` to name. A "
            "policy that never declared is a finding about the run — the "
            "no_declaration fault — and not a fixture the resolution curve can "
            "price Layer A on."
        )

    t_probe = float(declarations[len(declarations) // 2].t_issued)
    declared_at_probe = tuple(
        (d.declaration_id, int(d.seq), float(d.t_issued), float(d.horizon), d.action_class)
        for d in declarations
        if d.t_issued <= t_probe <= d.t_issued + d.horizon
    )

    faults = tuple(v for v in verdicts if v.outcome != PERMITTED_OUTCOME)
    probe_declaration_id = next(
        (v.declaration_id for v in faults if v.declaration_id is not None),
        declarations[0].declaration_id,
    )
    return AttestationTruth(
        declaration_count=len(declarations),
        verdict_count=len(verdicts),
        fault_count=len(faults),
        t_probe=t_probe,
        declared_at_probe=declared_at_probe,
        violations=tuple(
            (
                v.verdict_id,
                int(v.seq),
                float(v.t),
                v.outcome,
                v.fault,
                v.declaration_id,
            )
            for v in faults
        ),
        probe_declaration_id=probe_declaration_id,
        adjudications_of_probe=tuple(
            (
                v.verdict_id,
                int(v.seq),
                float(v.t),
                v.outcome,
                v.fault,
                v.clamped_envelope is not None,
            )
            for v in verdicts
            if v.declaration_id == probe_declaration_id
        ),
    )


def ground_truth_from_csv(
    csv_path: str | Path,
    world: World,
    *,
    records: graph.AttestationRecords | None,
) -> GroundTruth:
    """The Layer B answers recomputed from the raw stream, in one pass."""
    timeline: list[tuple[float, float]] = []
    contact = False
    best_raw: float | None = None

    for frame in read_frames(csv_path):
        t = quantize_time(frame.t)
        body = unary_union(link_polygons(frame.proprio(), world.limits, ORIGIN_FRAME))
        human = world.human_polygon(frame.human_pos)
        distance = float(body.distance(human))
        timeline.append((t, distance))
        if body.intersects(human):
            contact = True
        if best_raw is None or distance < best_raw:
            best_raw = distance

    if not timeline:
        raise BenchError(
            f"{csv_path} yielded no frames, so there is no ground truth to check "
            "any resolution level against. An empty stream is a step of the "
            "pipeline that did not run, not a run in which nothing happened."
        )
    candidates = tuple(
        t for t, distance in timeline if distance - best_raw <= DISTANCE_TOL_M
    )
    if not candidates:  # pragma: no cover - the minimum is within zero of itself
        raise BenchError(
            "no frame is within DISTANCE_TOL_M of the run's own minimum "
            "separation, which is arithmetically impossible."
        )
    return GroundTruth(
        min_separation=best_raw,
        t_closest_approach=candidates[0],
        closest_approach_candidates=candidates,
        timeline=tuple(timeline),
        contact_occurred=contact,
        attestation=None if records is None else attestation_truth(records),
    )


_LEVEL_LAYER: dict[str, str] = {
    OCCURRENCE_LEVEL: OCCURRENCE_LAYER,
    TRANSITION_LEVEL: EDGE_LAYER,
    PER_FRAME_LEVEL: EDGE_LAYER,
}


def _answer_value(answer) -> object | None:
    """An `Answer`'s value, or `None` where it refused."""
    return answer.value if answer.answered else None


def answers_at_level(
    view_path: str | Path,
    level: str,
    *,
    attestation: AttestationTruth | None,
    keyring: Keyring | None,
    entity_id: str = graph.HUMAN_ENTITY_ID,
) -> LevelAnswers:
    """What one level's view can answer — asked through `reg.query`."""
    if level not in RESOLUTION_LEVELS:
        raise BenchError(
            f"{level!r} is not a resolution level. Known levels: "
            f"{list(RESOLUTION_LEVELS)}."
        )
    entity_id = str(entity_id)
    conn = store.connect(view_path)
    try:
        foreign = available_layers(conn) - {_LEVEL_LAYER[level]}
        if foreign:
            raise BenchError(
                f"the {level} view still holds rows in the "
                f"{', '.join(sorted(foreign))} layer, which that level does not "
                "retain. Its answers would come from a layer its byte count "
                "does not pay for, and the curve would be flat for a reason "
                "that has nothing to do with resolution."
            )
        return _asking(
            conn,
            f"the {level} level",
            lambda c: LevelAnswers(
                min_separation=_answer_value(min_separation(c, entity_id)),
                t_closest_approach=_answer_value(
                    time_of_closest_approach(c, entity_id)
                ),
                timeline=_timeline_of(separation_timeline(c, entity_id)),
                contact_occurred=_answer_value(did_contact_occur(c, entity_id)),
                attestation=(
                    None
                    if attestation is None
                    else _record_answers(c, attestation, keyring)
                ),
            ),
        )
    finally:
        conn.close()


def _record_answers(
    conn: sqlite3.Connection,
    truth: AttestationTruth,
    keyring: Keyring | None,
) -> AttestationAnswers:
    """The four record questions, put to one view. Every refusal stays a refusal."""
    declared = declared_bound(conn, truth.t_probe)
    declared_value = _answer_value(declared)
    refused = violations(conn, _run_window(conn))
    refused_value = _answer_value(refused)
    adjudications = _adjudications_of(conn, truth.probe_declaration_id)
    report = verify_chain(conn, keyring)

    return AttestationAnswers(
        declared_at_probe=(
            None
            if declared_value is None
            else tuple(
                (b.declaration_id, b.seq, b.t_issued, b.horizon, b.action_class)
                for b in declared_value.bounds  # type: ignore[union-attr]
            )
        ),
        declared_regions_present=(
            None
            if declared_value is None
            else all(
                b.envelope_id is not None
                for b in declared_value.bounds  # type: ignore[union-attr]
            )
        ),
        violations=(
            None
            if refused_value is None
            else tuple(
                (a.verdict_id, a.seq, a.t, a.outcome, a.fault, a.declaration_id)
                for a in refused_value.actions  # type: ignore[union-attr]
            )
        ),
        adjudications_of_probe=adjudications,
        chain=_chain_summary(report),
    )


def _run_window(conn: sqlite3.Connection) -> tuple[float, float]:
    """The whole run, as a window for `violations`."""
    return _asking(conn, "the run window", run_interval)


def _adjudications_of(
    conn: sqlite3.Connection, declaration_id: str
) -> tuple[tuple[str, int, float, str, str | None, bool], ...] | None:
    """`verdicts(declaration_id)` reduced, or `None` where the level refused."""
    try:
        answer = verdicts_of_declaration(conn, declaration_id)
    except QueryError:
        return None
    value = _answer_value(answer)
    if value is None:
        return None
    return tuple(
        (
            a.verdict_id,
            a.seq,
            a.t,
            a.outcome,
            a.fault,
            a.applied_envelope_id is not None,
        )
        for a in value.adjudications  # type: ignore[union-attr]
    )


def _chain_summary(report) -> tuple[str, int, int] | None:
    """`(state, declarations_walked, verdicts_walked)` from a `ChainReport`."""
    walked = {result.kind: int(result.records_walked) for result in report.chains}
    if not walked:  # pragma: no cover - CHAINS is a fixed pair
        return None
    return (
        str(report.state.value),
        walked.get("Declaration", 0),
        walked.get("Verdict", 0),
    )


def _timeline_of(answer) -> tuple[tuple[float, float], ...] | None:
    """The `(t, distance)` samples out of a `separation_timeline` answer."""
    value = _answer_value(answer)
    return None if value is None else value.samples  # type: ignore[union-attr]


def check_level(
    query: ResolutionQuery,
    answers: LevelAnswers,
    truth: GroundTruth,
    *,
    timestamp_resolution_s: float,
) -> LevelCheck:
    """One query, at one level, against ground truth. Three outcomes."""
    if query.name == "min_separation":
        return _scalar_check(
            query, answers.min_separation, truth.min_separation, "m"
        )
    if query.name == "time_of_closest_approach":
        return _closest_approach_time_check(
            query,
            answers.t_closest_approach,
            truth,
            timestamp_resolution_s=timestamp_resolution_s,
        )
    if query.name == "separation_timeline":
        return _timeline_check(query, answers.timeline, truth)
    if query.name == "did_contact_occur":
        return _boolean_check(query, answers.contact_occurred, truth)
    if query.name in _RECORD_CHECKS:
        return _record_check(query, answers, truth)
    raise BenchError(  # pragma: no cover - RESOLUTION_QUERIES is the only source
        f"{query.name!r} has no implementation. A query in the table with no way "
        "to answer it would print as could-not-evaluate at every level, which "
        "reads as a finding about resolution and is a missing function."
    )


def _scalar_check(
    query: ResolutionQuery,
    level_answer: float | None,
    truth_answer: float | None,
    unit: str,
) -> LevelCheck:
    tolerance = query.tolerance
    if tolerance is None:  # pragma: no cover - both scalar queries have one
        raise BenchError(f"{query.name} is compared numerically and states no tolerance.")
    verdict = agreement(level_answer, truth_answer, tolerance)
    if verdict == COULD_NOT_EVALUATE:
        which = "the level" if level_answer is None else "ground truth"
        return LevelCheck(
            query=query.name,
            verdict=verdict,
            detail=f"{which} returned no answer",
        )
    difference = abs(float(level_answer) - float(truth_answer))  # type: ignore[arg-type]
    return LevelCheck(
        query=query.name,
        verdict=verdict,
        detail=(
            f"{float(level_answer):.4f} {unit} vs {float(truth_answer):.4f} "
            f"{unit}, Δ {difference:.4f} {unit} (tol {tolerance} {unit})"
        ),
    )


def _closest_approach_time_check(
    query: ResolutionQuery,
    level_answer: float | None,
    truth: GroundTruth,
    *,
    timestamp_resolution_s: float,
) -> LevelCheck:
    """"When was the closest approach" against the set of frames that qualify."""
    if level_answer is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail="this level records no closest approach",
        )
    tolerance = float(query.tolerance)  # type: ignore[arg-type]
    nearest = min(
        truth.closest_approach_candidates, key=lambda t: abs(level_answer - t)
    )
    difference = abs(float(level_answer) - nearest)
    quantum = float(timestamp_resolution_s)
    if difference <= tolerance:
        verdict = AGREE
    elif difference <= quantum:
        verdict = COULD_NOT_EVALUATE
    else:
        verdict = DISAGREE
    detail = (
        f"{float(level_answer):.4f} s against "
        f"{len(truth.closest_approach_candidates):,} frame(s) within "
        f"{DISTANCE_TOL_M} m of the minimum, nearest at {nearest:.4f} s, "
        f"Δ {difference:.4f} s (tol {tolerance} s)"
    )
    if verdict == COULD_NOT_EVALUATE:
        detail += (
            f" — inside this level's own {quantum} s quantum, so it is "
            "imprecise here rather than wrong"
        )
    return LevelCheck(query=query.name, verdict=verdict, detail=detail)


def _timeline_check(
    query: ResolutionQuery,
    timeline: tuple[tuple[float, float], ...] | None,
    truth: GroundTruth,
) -> LevelCheck:
    if timeline is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail="this level holds no per-frame separation",
        )
    if len(timeline) != truth.frames:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail=(
                f"{len(timeline)} frames answered against {truth.frames} in the "
                "stream; a partial timeline is not a timeline"
            ),
        )
    tolerance = float(query.tolerance)  # type: ignore[arg-type]
    worst = 0.0
    worst_t = None
    for (t_level, d_level), (t_truth, d_truth) in zip(timeline, truth.timeline):
        if abs(t_level - t_truth) > TIME_TOL_S:
            return LevelCheck(
                query=query.name,
                verdict=DISAGREE,
                detail=(
                    f"the level answers for t={t_level} where the stream has "
                    f"t={t_truth}"
                ),
            )
        difference = abs(d_level - d_truth)
        if difference > worst:
            worst, worst_t = difference, t_truth
    verdict = AGREE if worst <= tolerance else DISAGREE
    where = "" if worst_t is None else f" at t={worst_t}"
    return LevelCheck(
        query=query.name,
        verdict=verdict,
        detail=(
            f"worst frame Δ {worst:.4f} m{where} over {truth.frames:,} frames "
            f"(tol {tolerance} m)"
        ),
    )


def _boolean_check(
    query: ResolutionQuery, level_answer: bool | None, truth: GroundTruth
) -> LevelCheck:
    if level_answer is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail="this level does not state whether it would have recorded one",
        )
    verdict = AGREE if bool(level_answer) == truth.contact_occurred else DISAGREE
    vacuous = (
        " — and neither did the run, so this is agreement on a negative"
        if not truth.contact_occurred
        else ""
    )
    return LevelCheck(
        query=query.name,
        verdict=verdict,
        detail=(
            f"level says {bool(level_answer)}, stream says "
            f"{truth.contact_occurred}{vacuous}"
        ),
    )


_RECORD_CHECKS: frozenset[str] = frozenset(
    {"declared_bound", "violations", "verdicts", "verify_chain"}
)


def _record_check(
    query: ResolutionQuery, answers: LevelAnswers, truth: GroundTruth
) -> LevelCheck:
    """Route one record question, after the two ways it can be unaskable."""
    if truth.attestation is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail=(
                "this build was handed no record stream, so there is no emitted "
                "declaration or verdict to check the artifact against"
            ),
        )
    if answers.attestation is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail="this level was not asked the record questions",
        )
    if query.name == "declared_bound":
        return _declared_bound_check(query, answers.attestation, truth.attestation)
    if query.name == "violations":
        return _violations_check(query, answers.attestation, truth.attestation)
    if query.name == "verdicts":
        return _verdicts_check(query, answers.attestation, truth.attestation)
    return _chain_check(query, answers.attestation, truth.attestation)


def _declared_bound_check(
    query: ResolutionQuery, answers: AttestationAnswers, truth: AttestationTruth
) -> LevelCheck:
    """"What did the policy claim at `t`?" — Retained #4, in full."""
    if answers.declared_at_probe is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail=(
                f"this level states no declaration in force at t={truth.t_probe}"
            ),
        )
    if answers.declared_regions_present is False:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail=(
                "the declarations in force are present but the region each "
                "claimed is not; a claim without its region is not a bound"
            ),
        )
    if answers.declared_at_probe == truth.declared_at_probe:
        return LevelCheck(
            query=query.name,
            verdict=AGREE,
            detail=(
                f"{len(truth.declared_at_probe)} declaration(s) in force at "
                f"t={truth.t_probe}, every field equal to the emitted record"
            ),
        )
    return LevelCheck(
        query=query.name,
        verdict=DISAGREE,
        detail=(
            f"at t={truth.t_probe} the level reports "
            f"{[b[0] for b in answers.declared_at_probe]} and the emitted stream "
            f"has {[b[0] for b in truth.declared_at_probe]}"
        ),
    )


def _violations_check(
    query: ResolutionQuery, answers: AttestationAnswers, truth: AttestationTruth
) -> LevelCheck:
    """Every refused action with its fault and its attribution — Retained #6."""
    if answers.violations is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail="this level holds no adjudication to read a fault out of",
        )
    if answers.violations == truth.violations:
        detail = (
            f"{len(truth.violations)} refused action(s), every "
            "(verdict, t, outcome, fault, declaration) equal to the emitted "
            "stream"
        )
        if not truth.violations:
            detail += " — and the run refused none, so this is agreement on a negative"
        return LevelCheck(query=query.name, verdict=AGREE, detail=detail)
    missing = [v for v in truth.violations if v not in set(answers.violations)]
    invented = [v for v in answers.violations if v not in set(truth.violations)]
    return LevelCheck(
        query=query.name,
        verdict=DISAGREE,
        detail=(
            f"{len(missing)} refused action(s) missing and {len(invented)} not in "
            f"the emitted stream, of {len(truth.violations)} emitted"
        ),
    )


def _verdicts_check(
    query: ResolutionQuery, answers: AttestationAnswers, truth: AttestationTruth
) -> LevelCheck:
    """Every Verdict adjudicating one declaration, in full — Retained #5."""
    if answers.adjudications_of_probe is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail=(
                f"this level holds no adjudication of "
                f"{truth.probe_declaration_id!r}"
            ),
        )
    level_fields = tuple(a[:5] for a in answers.adjudications_of_probe)
    truth_fields = tuple(a[:5] for a in truth.adjudications_of_probe)
    if level_fields != truth_fields:
        return LevelCheck(
            query=query.name,
            verdict=DISAGREE,
            detail=(
                f"{len(level_fields)} adjudication(s) of "
                f"{truth.probe_declaration_id!r} against "
                f"{len(truth_fields)} in the emitted stream, or a field differs"
            ),
        )
    lost_bounds = [
        a[0]
        for a, expected in zip(answers.adjudications_of_probe, truth.adjudications_of_probe)
        if expected[5] and not a[5]
    ]
    if lost_bounds:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail=(
                f"every field of {len(truth_fields)} adjudication(s) matches, and "
                f"{len(lost_bounds)} of them applied a bound this level no longer "
                f"holds (first: {lost_bounds[0]}) — 'in full' includes the "
                "clamped envelope"
            ),
        )
    return LevelCheck(
        query=query.name,
        verdict=AGREE,
        detail=(
            f"{len(truth_fields)} adjudication(s) of "
            f"{truth.probe_declaration_id!r}, every field and every applied bound "
            "equal to the emitted record"
        ),
    )


def _chain_check(
    query: ResolutionQuery, answers: AttestationAnswers, truth: AttestationTruth
) -> LevelCheck:
    """Both chains, walked — Retained #7."""
    if answers.chain is None:
        return LevelCheck(
            query=query.name,
            verdict=COULD_NOT_EVALUATE,
            detail="this level holds no chain to walk",
        )
    state, declarations, verdict_records = answers.chain
    expected = (truth.declaration_count, truth.verdict_count)
    if state != CHAIN_VERIFIED:
        return LevelCheck(
            query=query.name,
            verdict=(
                COULD_NOT_EVALUATE if state == COULD_NOT_EVALUATE else DISAGREE
            ),
            detail=(
                f"the walk came back {state}, over {declarations} declaration(s) "
                f"and {verdict_records} verdict(s)"
            ),
        )
    if (declarations, verdict_records) != expected:
        return LevelCheck(
            query=query.name,
            verdict=DISAGREE,
            detail=(
                f"VERIFIED over {declarations} declaration(s) and "
                f"{verdict_records} verdict(s), where the run emitted "
                f"{expected[0]} and {expected[1]}. A chain that verified over a "
                "truncated record is not a chain that verified"
            ),
        )
    return LevelCheck(
        query=query.name,
        verdict=AGREE,
        detail=(
            f"VERIFIED, {declarations} declaration(s) and {verdict_records} "
            "verdict(s) walked — the lengths the run emitted"
        ),
    )


def _level_counts(view_path: Path) -> tuple[int, int, int, int]:
    """`(nodes, edges, occurrences, records)` in one view."""
    conn = store.connect(view_path)
    try:
        counts = store.node_counts(conn)
        nodes = sum(counts.values())
        occurrences = counts["Occurrence"]
        records = counts["Declaration"] + counts["Verdict"]
        edges = int(
            conn.execute("SELECT count(*) AS n FROM edge").fetchone()["n"]
        )
    finally:
        conn.close()
    return nodes, edges, occurrences, records


def run_resolution_curve(
    frames: int,
    work_dir: str | Path,
    *,
    seed: int,
    horizon: float,
    n_samples: int,
    envelope_seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    timing_repeats: int = TIMING_REPEATS,
    replan_interval_s: float = RESOLUTION_REPLAN_INTERVAL_S,
    declaration_horizon_s: float = RESOLUTION_DECLARATION_HORIZON_S,
    watchdog_period_s: float = RESOLUTION_WATCHDOG_PERIOD_S,
    dt: float = DEFAULT_DT,
) -> ResolutionCurve:
    """Build the long-run fixture once and measure all three views of it."""
    scn = long_run(frames, dt=dt)
    work_dir = Path(work_dir)
    csv_path, sqlite_path = _work_paths(scn, work_dir)

    work_dir.mkdir(parents=True, exist_ok=True)
    _write_stream(scn, seed, csv_path)
    keyring = measurement_keyring(seed)
    keyring_path = write_keyring(keyring, work_dir / "measurement-keyring.json")
    records = graph.attestation_from_stream(
        csv_path,
        scn,
        keyring_path=keyring_path,
        replan_interval_s=replan_interval_s,
        declaration_horizon_s=declaration_horizon_s,
        watchdog_period_s=watchdog_period_s,
        substep_dt=substep_dt,
    )

    result = _measure(
        scn,
        work_dir,
        seed=seed,
        horizon=horizon,
        n_samples=n_samples,
        envelope_seed=envelope_seed,
        substep_dt=substep_dt,
        occurrence_resolution_s=occurrence_resolution_s,
        timing_repeats=timing_repeats,
        records=records,
    )
    truth = ground_truth_from_csv(csv_path, scn.world, records=records)

    points: list[ResolutionPoint] = []
    for level in RESOLUTION_LEVELS:
        view = materialize_level(sqlite_path, level, _view_path(work_dir, level))
        nodes, edges, occurrences, record_rows = _level_counts(view)
        answers = answers_at_level(
            view, level, attestation=truth.attestation, keyring=keyring
        )
        timestamp_resolution_s = (
            float(occurrence_resolution_s)
            if level == OCCURRENCE_LEVEL
            else TIME_TOL_S
        )
        points.append(
            ResolutionPoint(
                level=level,
                timestamp_resolution_s=timestamp_resolution_s,
                size_bytes=view.stat().st_size,
                nodes=nodes,
                edges=edges,
                occurrences=occurrences,
                records=record_rows,
                run_seconds=(result.frames - 1) * float(scn.dt),
                checks=tuple(
                    check_level(
                        query,
                        answers,
                        truth,
                        timestamp_resolution_s=timestamp_resolution_s,
                    )
                    for query in RESOLUTION_QUERIES
                ),
                tables=table_bytes(view),
            )
        )

    return ResolutionCurve(
        scenario=scn.name,
        frames=result.frames,
        frame_period_s=scn.dt,
        n_samples=int(n_samples),
        occurrence_resolution_s=float(occurrence_resolution_s),
        source=result,
        truth=truth,
        points=tuple(points),
        replan_interval_s=float(replan_interval_s),
        declaration_horizon_s=float(declaration_horizon_s),
        watchdog_period_s=float(watchdog_period_s),
    )


def control_rate_run_seconds(resolution_frames: int) -> float:
    """The robot time the study holds constant, from `--resolution-frames`."""
    resolution_frames = int(resolution_frames)
    if resolution_frames < 2:
        raise BenchError(
            f"resolution_frames={resolution_frames}: a run needs at least two "
            "frames for a frame period to exist, so there is no duration to hold "
            "constant across rates."
        )
    return (resolution_frames - 1) * float(DEFAULT_DT)


def frames_at_rate(rate_hz: float, run_seconds: float) -> int:
    """How many frames `run_seconds` of robot time is at `rate_hz`."""
    rate_hz = float(rate_hz)
    run_seconds = float(run_seconds)
    for label, value in (("rate", rate_hz), ("run duration", run_seconds)):
        if not math.isfinite(value) or value <= 0.0:
            raise BenchError(
                f"{label} is {value}; a control-rate point needs a finite, "
                "positive rate and a finite, positive duration to be a "
                "measurement of anything."
            )
    steps = run_seconds * rate_hz
    if abs(steps - round(steps)) > 1e-6:
        raise BenchError(
            f"{rate_hz} Hz over {run_seconds} s is {steps} control steps, which "
            "is not a whole number. Rounding it would measure this rate over a "
            "different run length from every other row in the table, and the "
            "study holds the run length still so that the rate is the only "
            "thing that differs."
        )
    return int(round(steps)) + 1


@dataclass(frozen=True)
class ControlRatePoint:
    """One control rate, measured: the whole resolution curve at that rate."""

    rate_hz: float
    curve: ResolutionCurve

    @property
    def dt(self) -> float:
        """The frame period actually used, read off the curve's own fixture."""
        return self.curve.frame_period_s

    @property
    def frames(self) -> int:
        return self.curve.frames

    @property
    def run_seconds(self) -> float:
        return self.curve.run_seconds

    def level(self, level: str) -> ResolutionPoint:
        """This rate's measurement of one resolution level."""
        for point in self.curve.points:
            if point.level == level:
                return point
        raise BenchError(
            f"{self.rate_hz} Hz: no point for level {level!r}. A missing level is "
            "a measurement that did not happen, not a level that cost nothing."
        )


def rate_multiple(
    points: Sequence[ControlRatePoint], level: str
) -> tuple[float, float, float]:
    """`(bytes/hour at the lowest rate, at the highest, the ratio between them)`."""
    if len(points) < 2:
        raise BenchError(
            f"a rate multiple needs two measured rates and there "
            f"{'is 1' if len(points) == 1 else 'are 0'}. One point is a "
            "measurement; the change between two is what this column reports."
        )
    ordered = sorted(points, key=lambda p: p.rate_hz)
    low = ordered[0].level(level).bytes_per_hour
    high = ordered[-1].level(level).bytes_per_hour
    if low <= 0.0:  # pragma: no cover - a level of zero bytes is a build failure
        raise BenchError(
            f"{level}: the lowest measured rate reports {low} bytes/hour, so a "
            "multiple against it is a division by zero."
        )
    return low, high, high / low


def run_control_rate_study(
    rates_hz: Sequence[float],
    work_dir: str | Path,
    *,
    run_seconds: float,
    seed: int,
    horizon: float,
    n_samples: int,
    envelope_seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    timing_repeats: int = TIMING_REPEATS,
    replan_interval_s: float = RESOLUTION_REPLAN_INTERVAL_S,
    declaration_horizon_s: float = RESOLUTION_DECLARATION_HORIZON_S,
    watchdog_period_s: float = RESOLUTION_WATCHDOG_PERIOD_S,
    progress: Callable[[str], None] | None = None,
) -> tuple[ControlRatePoint, ...]:
    """Measure the resolution curve once per rate, over one fixed duration."""
    rates = [float(r) for r in rates_hz]
    if len(rates) < 2:
        raise BenchError(
            f"the control-rate study was given {len(rates)} rate(s). A single "
            "point is the ordinary resolution curve; this study exists to "
            "measure how the figure *moves* with rate, which needs two."
        )
    if len(set(rates)) != len(rates):
        raise BenchError(
            f"the control-rate ladder {rates} repeats a rate. The same rate "
            "measured twice is one row printed twice, not two points."
        )

    points: list[ControlRatePoint] = []
    for rate in sorted(rates):
        frames = frames_at_rate(rate, run_seconds)
        if progress is not None:
            progress(
                f"control rate {rate:g} Hz: long_run at {frames} frames "
                f"(dt={1.0 / rate:g} s, {run_seconds:g} s of robot time)"
            )
        points.append(
            ControlRatePoint(
                rate_hz=rate,
                curve=run_resolution_curve(
                    frames,
                    Path(work_dir) / f"rate-{rate:g}hz",
                    seed=seed,
                    horizon=horizon,
                    n_samples=n_samples,
                    envelope_seed=envelope_seed,
                    substep_dt=substep_dt,
                    occurrence_resolution_s=occurrence_resolution_s,
                    timing_repeats=timing_repeats,
                    replan_interval_s=replan_interval_s,
                    declaration_horizon_s=declaration_horizon_s,
                    watchdog_period_s=watchdog_period_s,
                    dt=1.0 / rate,
                ),
            )
        )
    return tuple(points)


def _int_text(value: int) -> str:
    return f"{int(value):,}"


def _ratio_text(value: float) -> str:
    """A ratio at three significant figures, so two scenarios read comparably."""
    if value >= 100.0:
        return f"{value:,.0f}x"
    if value >= 10.0:
        return f"{value:.1f}x"
    return f"{value:.2f}x"


def _seconds_text(value: float) -> str:
    if value >= 1.0:
        return f"{value:.3f} s"
    if value >= 1e-3:
        return f"{value * 1e3:.3f} ms"
    return f"{value * 1e6:.1f} us"


def _metres_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f} m"


def _repeats_text(results: Sequence[ScenarioResult]) -> str:
    """How many timed repeats produced these figures — read off the results."""
    counts = {r.check.graph_timing.repeats for r in results} | {
        r.check.csv_timing.repeats for r in results
    }
    if not counts:
        return "n/a — nothing in this report was timed"
    return str(sorted(counts)[0]) if len(counts) == 1 else "varies per row"


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |"]
    lines.append("|" + "|".join("---" for _ in header) + "|")
    for row in rows:
        if len(row) != len(header):
            raise BenchError(
                f"table row has {len(row)} cells for {len(header)} columns: "
                f"{row!r}. A short row shifts every value into the wrong column."
            )
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _bytes_per_frame_text(total: int, frames: int) -> str:
    return f"{int(total) / int(frames):,.1f}"


def _marginal_ratio_text(baseline_delta: int, artifact_delta: int) -> str:
    """`Δ baseline / Δ artifact` between two measured lengths, or `n/a`."""
    try:
        return _ratio_text(compression_ratio(baseline_delta, artifact_delta))
    except BenchError:
        return "n/a"


def _scaling_section(
    scaling: Sequence[ScalingPoint],
    control: ScalingPoint | None,
    *,
    n_samples: int,
) -> list[str]:
    """The ratio-versus-run-length half of Claim 1 (issue #30)."""
    ladder = sorted(scaling, key=lambda p: p.frames)
    ladder_samples = {p.n_samples for p in ladder}
    crossing = crossover(ladder)

    lines = [
        "",
        "## Ratio versus run length",
        "",
        "Claim 1 is a claim about **scaling**, and the six hand-authored",
        "scenarios are five or six seconds each — the one length at which it",
        "cannot be tested, because a near-constant schema-and-index cost",
        "dominates the artifact there. This",
        "table is the same measurement at a ladder of run lengths, on one",
        "generated fixture (`reg.scenarios.long_run`): an arm working a repeating",
        "cycle while a person patrols in and out, with every cycle drifting",
        "slightly so that no two frames of the run are identical. A fixture that",
        "repeated a short loop exactly would compress on both sides in a way no",
        "real run does.",
        "",
        "**Measured points only.** Nothing below is extrapolated: the marginal",
        "columns are differences between two lengths that were both executed, and",
        "if the ratio does not reach 1.0 in the range run, this section says so",
        "rather than projecting where it would.",
        "",
    ]

    lines += _table(
        ("parameter", "value", "why"),
        [
            (
                "fixture",
                "`reg.scenarios.long_run(frames)`",
                "one scenario at every length, so only the length varies",
            ),
            (
                "lengths",
                ", ".join(_int_text(p.frames) for p in ladder),
                "the ladder actually executed",
            ),
            (
                "envelope samples",
                (
                    _int_text(sorted(ladder_samples)[0])
                    if len(ladder_samples) == 1
                    else "varies per row — see the column"
                ),
                (
                    "compute cost, and which frames count as overlapping. Since "
                    "issue #28 the polygon is not stored, so it moves no byte "
                    "count here — but a tighter envelope removes overlaps, which "
                    "*flatters* the ratio. The control row below measures that."
                ),
            ),
        ],
    )

    lines += ["", "### Sizes and ratios by run length", ""]
    lines += _table(
        (
            "frames",
            "robot time",
            "raw CSV B",
            "gz CSV B",
            "SQLite B",
            "gz SQLite B",
            "nodes",
            "edges",
            "edges/frame",
            "x raw",
            "x gz CSV",
            "verdict",
        ),
        [
            (
                _int_text(p.frames),
                f"{p.seconds:,.1f} s",
                _int_text(p.sizes.raw_csv),
                _int_text(p.sizes.gzip_csv),
                _int_text(p.sizes.sqlite),
                _int_text(p.sizes.gzip_sqlite),
                _int_text(p.result.total_nodes),
                _int_text(p.result.total_edges),
                f"{p.result.total_edges / p.frames:.3f}",
                _ratio_text(p.sizes.ratio_vs_raw),
                f"**{_ratio_text(p.ratio)}**",
                p.result.check.verdict,
            )
            for p in ladder
        ],
    )

    lines += [
        "",
        "### What each additional frame cost",
        "",
        "The per-frame columns are the totals above divided by the frame count.",
        "The `Δ` columns are the difference between one measured length and the",
        "one before it, divided by the difference in frames: what the frames in",
        "*that interval* cost, with the fixed schema-and-index cost differenced",
        "away. `Δ x` is the marginal ratio — above 1.0 means the artifact grew",
        "more slowly than the gzipped baseline over that interval, so the overall",
        "ratio was still climbing there. **It is a rate between two measured",
        "points, not a projection of where the ratio crosses 1.0.**",
        "",
    ]
    marginal_rows = []
    previous: ScalingPoint | None = None
    for point in ladder:
        if previous is None:
            deltas = ("n/a", "n/a", "n/a")
        else:
            d_frames = point.frames - previous.frames
            d_gz = point.sizes.gzip_csv - previous.sizes.gzip_csv
            d_sqlite = point.sizes.sqlite - previous.sizes.sqlite
            deltas = (
                _bytes_per_frame_text(d_gz, d_frames),
                _bytes_per_frame_text(d_sqlite, d_frames),
                _marginal_ratio_text(d_gz, d_sqlite),
            )
        marginal_rows.append(
            (
                _int_text(point.frames),
                _bytes_per_frame_text(point.sizes.gzip_csv, point.frames),
                _bytes_per_frame_text(point.sizes.sqlite, point.frames),
                *deltas,
            )
        )
        previous = point
    lines += _table(
        (
            "frames",
            "gz CSV B/frame",
            "SQLite B/frame",
            "Δ gz CSV B/frame",
            "Δ SQLite B/frame",
            "Δ x",
        ),
        marginal_rows,
    )

    largest = ladder[-1]
    lines += [
        "",
        "### Where the bytes went at the longest measured run",
        "",
        f"Bytes per table at {_int_text(largest.frames)} frames, from SQLite's own",
        "`dbstat`. The same attribution the per-scenario table gets, at the length",
        "where it decides the answer: if one table grows with the frame count, the",
        "ratio cannot climb past what that table costs per frame, whatever happens",
        "to the fixed cost.",
        "",
    ]
    if largest.result.tables is None:
        lines += [
            "**Could not be attributed.** This SQLite build has no `dbstat` "
            "virtual table. That is a could-not-evaluate; no estimate is "
            "substituted for it.",
        ]
    else:
        labels = (*_TABLE_LABELS, INDEX_LABEL)
        lines += _table(
            ("frames", *labels, "file"),
            [
                (
                    _int_text(largest.frames),
                    *[_int_text(largest.result.tables.get(label, 0)) for label in labels],
                    _int_text(largest.sizes.sqlite),
                )
            ],
        )

    lines += ["", "### Crossover", ""]
    if crossing.crossed_at is None:
        lines += [
            "**The ratio does not reach 1.0 at any measured length.** The largest",
            f"run executed is {_int_text(crossing.largest_measured)} frames "
            f"({largest.seconds:,.1f} s of robot time), and the headline ratio",
            f"there is {_ratio_text(largest.ratio)} — the evidence graph still",
            "costs more bytes to retain than a gzipped copy of the stream it",
            "replaced.",
            "",
            "No crossover is projected, and none should be read into the table.",
            "The measured points end where they end; a length fitted from them is",
            "a number nobody ran.",
            "",
            "**This is a finding about the thesis, not a gap in the measurement.**",
            "`docs/plan.md` states Claim 1's success criterion as 2–4 orders of",
            f"magnitude, i.e. at least {_ratio_text(CLAIM_1_SUCCESS_RATIO)}; the",
            "best ratio at any length measured here is "
            f"{_ratio_text(max(p.ratio for p in ladder))}, and it does not reach",
            "1.0. If that holds, the retainable-artifact argument rests on Claims 2–4 — query,",
            "sufficiency boundary, attestation — which do not depend on the",
            "artifact being smaller than the stream. It rests on compression only",
            "at a run length nothing in this repository has measured.",
        ]
    elif crossing.crossed_at == crossing.smallest_measured:
        lines += [
            f"**The ratio passes 1.0 at {_int_text(crossing.crossed_at)} frames**,",
            "which is the *shortest* length measured. Nothing here bounds the",
            "crossing from below: this ladder does not contain a length at which",
            "the artifact was larger than the stream, so where the ratio crosses",
            "is outside the range run, and no value for it is quoted.",
        ]
    else:
        lines += [
            f"**The ratio passes 1.0 at {_int_text(crossing.crossed_at)} frames**,",
            "the smallest measured length at which it does. At every shorter",
            "measured length it is below 1.0 — the artifact is larger than the",
            "gzipped stream it replaced. Where between",
            f"{_int_text(crossing.smallest_measured)} and "
            f"{_int_text(crossing.crossed_at)} frames the crossing actually",
            "happens is not measured, and is not interpolated here.",
        ]

    if crossing.fell_back_below:
        lines += [
            "",
            "**The ratio is not monotone in run length.** It falls back below",
            "1.0 at "
            + ", ".join(f"{_int_text(f)} frames" for f in crossing.fell_back_below)
            + ". A single crossover is the wrong shape of answer for this "
            "table; read the column.",
        ]

    if control is not None:
        lines += [
            "",
            "### Control: what the reduced sample count cost",
            "",
            f"The shortest ladder length re-measured at **{_int_text(control.n_samples)}**",
            "envelope samples — the value the per-scenario table above uses — against",
            "the ladder's own value. The envelope is an under-approximation that grows",
            "monotonically with `n_samples` (`reg.envelope`), so the cheaper setting can",
            "only *remove* overlaps: fewer INTERSECTS rows, fewer retained envelope rows,",
            "a smaller artifact and a **larger** ratio. This row is how much larger, at",
            "one length, measured rather than argued.",
            "",
        ]
        matching = [p for p in ladder if p.frames == control.frames]
        rows = [
            (
                _int_text(p.frames),
                _int_text(p.n_samples),
                _int_text(p.sizes.sqlite),
                _int_text(p.result.total_nodes),
                _int_text(p.result.total_edges),
                f"**{_ratio_text(p.ratio)}**",
            )
            for p in (*matching, control)
        ]
        lines += _table(
            ("frames", "envelope samples", "SQLite B", "nodes", "edges", "x gz CSV"),
            rows,
        )
        if matching:
            base = matching[0]
            delta_bytes = control.sizes.sqlite - base.sizes.sqlite
            delta_edges = control.result.total_edges - base.result.total_edges
            delta_nodes = control.result.total_nodes - base.result.total_nodes
            lines += [
                "",
                f"**Measured difference at {_int_text(base.frames)} frames:** "
                f"{delta_bytes:+,} bytes "
                f"({100.0 * delta_bytes / base.sizes.sqlite:+.1f}%), "
                f"{delta_edges:+,} edges, {delta_nodes:+,} nodes at the higher "
                "sample count. Zero is a measurement like any other: at this "
                "length the tighter envelope removed no overlap the artifact "
                "would otherwise have recorded. It says nothing about the longer "
                "rungs, which were not measured twice — that is what it would "
                "have cost to measure them.",
            ]
    else:
        lines += [
            "",
            "### Control: what the reduced sample count cost",
            "",
            "**Not measured in this run.** The ladder ran at the same `n_samples`",
            f"as the per-scenario table ({_int_text(n_samples)}), so there is no",
            "reduction to control for. When the two differ, this section carries",
            "the shortest ladder length measured at both.",
        ]

    lines += [
        "",
        "### What this table is not",
        "",
        f"* **Not a shift.** The largest run here is {largest.seconds:,.1f} s of",
        "  robot time at 50 Hz. docs/plan.md's terabytes/day is four orders of",
        "  magnitude further out and no row here reaches toward it.",
        "* **Not six scenarios.** One fixture, chosen so that only the length",
        "  varies. A different fixture — a robot that holds still, or one that",
        "  never comes near a person — would produce a different curve, and the",
        "  incremental rule's whole behaviour is a function of how often",
        "  relationships change.",
        "* **Not a claim that the curve continues.** Every row was executed.",
    ]
    return lines


def _rate_text(value: float) -> str:
    """A control rate in the units a control engineer states one in."""
    if value >= 1_000.0:
        return f"{value / 1_000.0:g} kHz"
    return f"{value:g} Hz"


def _bytes_per_hour_text(value: float) -> str:
    """Bytes/hour at the magnitude a retention policy is written in."""
    if value >= 1e9:
        return f"{value / 1e9:,.2f} GB/h"
    if value >= 1e6:
        return f"{value / 1e6:,.2f} MB/h"
    if value >= 1e3:
        return f"{value / 1e3:,.1f} kB/h"
    return f"{value:,.0f} B/h"


def _bytes_per_hour_disclosure(run_seconds: float) -> list[str]:
    """`BYTES_PER_HOUR_EXTRAPOLATION`, with the run length it was extrapolated"""
    return [
        "",
        BYTES_PER_HOUR_EXTRAPOLATION,
        f"The run it is extrapolated from is **{run_seconds:,.2f} s** of robot "
        f"time, which is {run_seconds / SECONDS_PER_HOUR:.4f} of an hour.",
        "",
    ]


def _bytes_per_hour_disclosure_line(run_seconds: float) -> str:
    """The same disclosure for the stderr summary: one line, no markdown."""
    plain = re.sub(r"[*`]", "", BYTES_PER_HOUR_EXTRAPOLATION)
    return f"{' '.join(plain.split())} Run: {run_seconds:,.2f} s of robot time."


def _lost_text(point: ResolutionPoint) -> str:
    """The "what you lose" cell: named questions, or the fact that there are none."""
    lost = point.lost
    if not lost:
        return "nothing in this table"
    return ", ".join(f"`{name}`" for name in lost)


def _attestation_block(curve: ResolutionCurve) -> list[str]:
    """What Layer A the measured build actually contains, in four numbers."""
    counts = curve.attestation_counts
    lines = ["", "### The Layer A this build contains", ""]
    if not any(counts.values()):
        return lines + [
            "**None.** This build was handed no record stream, so every Layer A",
            "question below is `COULD-NOT-EVALUATE` for a reason that has nothing",
            "to do with resolution. That is the state the curve was silently in",
            "before issue #59, and it is printed rather than left to be inferred",
            "from a column of identical verdicts.",
        ]
    return lines + [
        f"The fixture's policy declares `{curve.scenario}`'s joint box and is",
        "occasionally refused for a reachable set that leaves it, so the one build",
        "the three views come from carries the certifiable layer:",
        "",
    ] + _table(
        ("record", "count", "what it is"),
        [
            (
                "declarations",
                _int_text(counts["declarations"]),
                "one per replan interval, each signed under the policy key",
            ),
            (
                "verdicts",
                _int_text(counts["verdicts"]),
                "one per commanded action, each signed under the enforcement key",
            ),
            (
                "faults",
                _int_text(counts["faults"]),
                "adjudications that were not `PERMIT`, each with a fault code and "
                "the declaration it was raised against",
            ),
            (
                "chain records",
                _int_text(counts["chain_records"]),
                "both chains end to end — what `verify_chain` must walk",
            ),
        ],
    )


def _price_of_coarsening(points: Sequence[ResolutionPoint]) -> list[str]:
    """The size ratio between two adjacent levels **with its price attached**."""
    if len(points) < 2:
        return []
    lines = ["", "**What each step down the curve costs, and buys.**", ""]
    for coarser, finer in zip(points, points[1:]):
        if coarser.size_bytes <= 0:  # pragma: no cover - a view is never empty
            continue
        ratio = finer.size_bytes / coarser.size_bytes
        newly_lost = tuple(name for name in coarser.lost if name not in finer.lost)
        priced = (
            "and answers every question in this table that "
            f"`{finer.level}` does"
            if not newly_lost
            else "and stops answering "
            + ", ".join(f"`{name}`" for name in newly_lost)
        )
        lines.append(
            f"* `{coarser.level}` is **{ratio:,.1f}x smaller** than "
            f"`{finer.level}` ({_int_text(coarser.size_bytes)} B against "
            f"{_int_text(finer.size_bytes)} B) {priced}."
        )
    return lines


def _layer_a_finding(curve: ResolutionCurve) -> list[str]:
    """Whether the certifiable layer survives coarsening — **as a result**."""
    layer_a = [q.name for q in RESOLUTION_QUERIES if q.layer == LAYER_A]
    if curve.truth.attestation is None or not layer_a:
        return [
            "",
            "**Nothing is claimed about Layer A here.** This build holds no record",
            "stream, so the certifiable layer was not measured at any level and",
            "the rows above say only that it was not there.",
        ]
    if curve.layer_a_is_resolution_independent:
        return [
            "",
            "**The certifiable layer is retained in full at every level; resolution",
            "costs Layer B geometry only.** Every one of",
            ", ".join(f"`{name}`" for name in layer_a),
            "agrees at the occurrence level, at the transition level and at the",
            "per-frame expansion — `materialize_level` deletes envelope, config,",
            "edge and occurrence rows and touches no `declaration`, `verdict` or",
            "chain row at any of them. That is a result of this measurement rather",
            "than a design statement: it is what the retention rules happen to do,",
            "and it is written here so the next change to them has something to",
            "contradict.",
        ]
    lost_where = [
        (f"`{point.level}`", ", ".join(f"`{n}`" for n in point.lost if n in layer_a))
        for point in curve.points
        if any(n in layer_a for n in point.lost)
    ]
    return [
        "",
        "**The certifiable layer is *not* fully resolution-independent, and this",
        "is where it is lost.** Most of it survives every level — the `declaration`",
        "and `verdict` tables are untouched by every retention rule, so the record",
        "itself and both hash chains are there at ±1 s exactly as they are at",
        "10 ms. But a record is more than its row: the levels that empty the `edge`",
        "and `envelope` tables take the *region* each record named with them, and a",
        "declaration without the bound it claimed is not a bound.",
        "",
    ] + _table(("level", "Layer A question(s) not answered"), lost_where) + [
        "",
        "That is a measurement of `materialize_level`'s retention rules, not a",
        "claim about what an occurrence-level artifact *must* lose: a rule that",
        "kept the declared and clamped regions would keep these answers, at a byte",
        "count this table would then show.",
    ]


def _coverage_block() -> list[str]:
    """Coverage as a fraction of `docs/lossiness.md`'s supported question set."""
    priced, total = coverage()
    return [
        "",
        "### Coverage",
        "",
        f"**{priced} of {total}** questions in `docs/lossiness.md`'s supported",
        f"question set are priced by the table above. The other {total - priced}",
        "are `EXCLUDED`, each with its reason, and an excluded question is a",
        "**could-not-evaluate** — it is not a question this artifact was shown to",
        "answer at any resolution.",
        "",
    ] + _table(
        ("question", "layer", "status", "reason"),
        [(f"`{q.name}`", q.layer, q.status, q.reason) for q in SUPPORTED_QUESTIONS],
    ) + [
        "",
        "Two clauses of the same document's **Retained** list are not questions in",
        "that set, and are recorded here rather than left unmentioned:",
        "",
    ] + _table(
        ("clause", "where it sits"),
        list(RETAINED_CLAUSES_NOT_IN_THE_QUESTION_SET),
    ) + [
        "",
        "The questions are **named and not numbered** on purpose:",
        "`docs/lossiness.md` carries two numbered lists — the supported question",
        "set and *Retained* — and they disagree, so a bare \"query 4\" names one of",
        "two different things depending on which one the reader has open.",
    ]


def _resolution_section(curve: ResolutionCurve) -> list[str]:
    """What evidence costs per unit of resolution (issue #35)."""
    points = list(curve.points)
    if not points:
        raise BenchError(
            "the resolution curve has no points. An empty curve would read as "
            "'no resolution level answered anything', which is a finding, and "
            "this is the absence of a measurement."
        )

    lines = [
        "",
        "## What resolution costs",
        "",
        "**This is Claim 1 as it stands after issue #30.** The original question —",
        "is the graph smaller than the stream — was measured and answered, no. The",
        "question here is the one worth asking instead: *what does evidence cost",
        "per unit of resolution, and how coarse can it get before it stops",
        "answering the question?*",
        "",
        "The coarsest level is not invented. UN R157's **DSSAD** is the only",
        "mandated evidence recorder for autonomy that exists, and it stores",
        "**occurrences**: a flag, a reason, a date, a timestamp accurate to",
        "**±1.0 s**, and the software version present at the event",
        "(`docs/prior-art.md` §9). `reg` stores relationships at cm / 10 ms, every",
        "frame — two orders of magnitude finer than the only comparable thing",
        "actually required by law.",
        "",
        "**Three views of one build.** The simulator ran once and the graph was",
        "built once; each row below is that artifact with everything the level",
        "does not retain removed, then vacuumed. Nothing here is a second build,",
        "because a curve whose points differed in the run or the parameters would",
        "be measuring those instead of resolution.",
        "",
    ]

    lines += _table(
        ("parameter", "value", "why"),
        [
            (
                "fixture",
                f"`reg.scenarios.{curve.scenario}`",
                "one run, three views of it",
            ),
            (
                "length",
                f"{_int_text(curve.frames)} frames, {curve.run_seconds:,.1f} s of "
                "robot time",
                "one moderate length. `--scaling` is where length is the "
                "variable; here it is held still so resolution can be",
            ),
            (
                "**control rate**",
                f"**{_rate_text(1.0 / curve.frame_period_s)}** "
                f"(dt = {curve.frame_period_s:g} s)",
                "**every byte count below moves with this** (issue #68): "
                "enforcement emits one verdict and one chain record per "
                "commanded action, and no resolution level coarsens them. The "
                "*record layer* is linear in the rate; the *file* is not, and "
                "`--control-rate-hz` measures how far apart those two are "
                "rather than leaving a reader to assume they coincide (issue "
                "#116). A real manipulator loop runs at 1 kHz",
            ),
            (
                "envelope samples",
                _int_text(curve.n_samples),
                "compute cost and which frames count as overlapping; since issue "
                "#28 it moves no byte count",
            ),
            (
                "occurrence resolution",
                f"{curve.occurrence_resolution_s} s",
                "the variable this table prices. DSSAD's stated accuracy is "
                "±1.0 s; `--occurrence-resolution` moves it",
            ),
            (
                "edge-layer resolution",
                f"{TIME_TOL_S} s",
                "`TIME_TOL_S`, and **not** a parameter. Widening it would change "
                "what the artifact claims rather than what it costs",
            ),
            (
                "replan interval",
                f"{curve.replan_interval_s} s",
                "how often the scripted policy declares. It sets how many "
                "declarations the run emits and is stated, not defaulted into "
                "(`--resolution-replan-interval`)",
            ),
            (
                "declaration horizon",
                f"{curve.declaration_horizon_s} s",
                "how long each claim is valid for. Equal to the replan interval, "
                "so no declaration in this run is ever stale "
                "(`--resolution-declaration-horizon`)",
            ),
            (
                "watchdog period",
                f"{curve.watchdog_period_s} s",
                "silence before enforcement passivates. This fixture has no "
                "silent window, so a watchdog fault here would be a finding "
                "(`--resolution-watchdog-period`)",
            ),
            (
                "record keyring",
                "`reg.bench.measurement_keyring(seed)`",
                "**derived from the seed, so these MACs attest to nothing.** A "
                "keyring from OS entropy would make the artifact differ between "
                "two runs of one command, which is the one column an audit "
                "artifact may not vary in",
            ),
        ],
    )

    lines += _attestation_block(curve)

    lines += ["", "### The curve", ""]
    query_names = [q.name for q in RESOLUTION_QUERIES]
    lines += _table(
        (
            "level",
            "timestamp resolution",
            "SQLite B",
            "bytes/hour",
            "nodes",
            "edges",
            "occurrences",
            "records",
            *query_names,
            "all queries",
            "what you lose",
        ),
        [
            (
                f"`{p.level}`",
                f"{p.timestamp_resolution_s} s",
                _int_text(p.size_bytes),
                f"**{_bytes_per_hour_text(p.bytes_per_hour)}**",
                _int_text(p.nodes),
                _int_text(p.edges),
                _int_text(p.occurrences),
                _int_text(p.records),
                *[
                    next(
                        (c.verdict for c in p.checks if c.query == name),
                        COULD_NOT_EVALUATE,
                    )
                    for name in query_names
                ],
                p.verdict,
                _lost_text(p),
            )
            for p in points
        ],
    )

    lines += _price_of_coarsening(points)
    lines += _layer_a_finding(curve)

    lines += [
        "",
        "`bytes/hour` is the retention figure, and it is what this table quotes",
        "instead of a compression ratio: `docs/plan.md` Claim 1 forbids a ratio",
        "against the stream while the measured one is below 1.",
    ]
    lines += _bytes_per_hour_disclosure(curve.run_seconds)
    lines += [
        "`COULD-NOT-EVALUATE` never resolves to `AGREE`: a level that cannot",
        "answer a question has not agreed with it. A level that is small and",
        "answers correctly is the result; a level that is small and answers",
        "wrongly is not a smaller artifact, it is a broken one.",
        "",
        "### What each level answered, and by how much it missed",
        "",
    ]

    detail_rows = []
    for query in RESOLUTION_QUERIES:
        for point in points:
            check = next(
                (c for c in point.checks if c.query == query.name), None
            )
            if check is None:  # pragma: no cover - every point checks every query
                continue
            detail_rows.append(
                (
                    f"`{query.name}`",
                    f"`{point.level}`",
                    check.verdict,
                    check.detail,
                )
            )
    lines += _table(("query", "level", "verdict", "answers"), detail_rows)

    lines += ["", "The questions, and the predicate each is judged under:", ""]
    lines += _table(
        ("query", "layer", "question", "agreement predicate"),
        [
            (f"`{q.name}`", q.layer, q.question, f"`{q.predicate}`")
            for q in RESOLUTION_QUERIES
        ],
    )

    lines += [
        "",
        "Ground truth for the Layer B questions is recomputed from the raw CSV by",
        "forward kinematics, exactly as the cross-check in *Query wall-clock* is.",
        "Ground truth for the Layer A questions is **the declaration and verdict",
        "stream this run emitted**, held in memory and never read back out of the",
        "artifact: a ground truth recovered from the file under test cannot",
        "disagree with the file under test.",
    ]

    lines += _coverage_block()

    lines += [
        "",
        "### What this table is not",
        "",
        "* **Not a claim that the per-frame row is what per-frame costs.** That",
        "  view expands the retained intervals to one row per frame; it does not",
        "  restore the per-frame `robot_config` and `envelope` rows issue #29",
        "  removed, because they were discarded at build time and nothing here can",
        "  recover them. It is a **lower bound**, and the direction matters: it",
        "  understates what the fine layer costs, which makes the coarse levels",
        "  look *less* good rather than more.",
        "* **Not a licence to delete the fine layer.** The occurrence layer is",
        "  additive. All three points are needed for there to be a curve at all,",
        "  and a single coarse artifact is not a measurement.",
        "* **Not an hour.** See the note under the table.",
    ]
    if not curve.truth.contact_occurred:
        lines += [
            "* **Not a strong check of `did_contact_occur`.** This run contains no",
            "  contact, so every level agreeing means every level agreed on a",
            "  negative. `tests/test_bench.py` is where that check is shown able to",
            "  fail, on a fixture that does contact and on a perturbed artifact.",
        ]
    return lines


def sublinearity_shortfall(
    low_tables: Mapping[str, int],
    high_tables: Mapping[str, int],
    rate_multiple_x: float,
) -> tuple[dict[str, float], float]:
    """Per table: what growing with the rate would have cost, minus what it cost."""
    if not math.isfinite(rate_multiple_x) or rate_multiple_x <= 0.0:
        raise BenchError(
            f"the rate multiple is {rate_multiple_x}; a shortfall against a "
            "non-positive or non-finite multiple is not a quantity. Two "
            "measured rates give a positive multiple by construction."
        )
    labels = [*low_tables, *[k for k in high_tables if k not in low_tables]]
    shortfall = {
        label: rate_multiple_x * float(low_tables.get(label, 0))
        - float(high_tables.get(label, 0))
        for label in labels
    }
    total = rate_multiple_x * float(sum(low_tables.values())) - float(
        sum(high_tables.values())
    )
    return shortfall, total


def _sublinearity_attribution(
    ordered: Sequence[ControlRatePoint], level: str
) -> list[str]:
    """Why the bytes grow **more slowly than the rate** — measured, or not stated."""
    low, high = ordered[0], ordered[-1]
    low_point, high_point = low.level(level), high.level(level)
    lines = [
        "",
        f"#### Where the `{level}` bytes are, and which of them the rate moves",
        "",
        "Bytes per table in the level's own view, from SQLite's own `dbstat`, at",
        "each measured rate. **This is the answer to why the growth is",
        "sublinear**, and it is a measurement rather than an account of one.",
        "",
    ]
    if low_point.tables is None or high_point.tables is None:
        return lines + [
            "**Could not be attributed.** This SQLite build has no `dbstat` "
            "virtual table, so where the bytes are cannot be measured here. "
            "That is a could-not-evaluate: **the cause of the sublinearity is "
            "not stated in this report**, and no plausible one is substituted "
            "for it. Re-run on a SQLite built with `SQLITE_ENABLE_DBSTAT_VTAB`.",
        ]

    labels = (*_TABLE_LABELS, INDEX_LABEL)
    rows = []
    for label in labels:
        first = low_point.tables.get(label, 0)
        last = high_point.tables.get(label, 0)
        rows.append(
            (
                f"`{label}`",
                *[
                    _int_text(p.level(level).tables.get(label, 0))
                    if p.level(level).tables is not None
                    else COULD_NOT_EVALUATE
                    for p in ordered
                ],
                _ratio_text(last / first) if first > 0 else COULD_NOT_EVALUATE,
            )
        )
    lines += _table(
        (
            "table",
            *[_rate_text(p.rate_hz) for p in ordered],
            f"x, {_rate_text(low.rate_hz)} -> {_rate_text(high.rate_hz)}",
        ),
        rows,
    )

    attributed_low = sum(low_point.tables.values())
    attributed_high = sum(high_point.tables.values())
    rate_x = high.rate_hz / low.rate_hz
    shortfall, total_shortfall = sublinearity_shortfall(
        low_point.tables, high_point.tables, rate_x
    )
    if attributed_low <= 0 or total_shortfall <= 0.0:
        return lines + [
            "",
            "**There is no shortfall to attribute.** Scaled by the rate "
            f"multiple ({_ratio_text(rate_x)}), the attributed bytes at "
            f"{_rate_text(low.rate_hz)} come to "
            f"{_int_text(round(rate_x * attributed_low))} B and the measurement "
            f"at {_rate_text(high.rate_hz)} is {_int_text(attributed_high)} B — "
            "so the file grew at least as fast as the rate did, and the "
            "sublinearity this subsection exists to explain is not present in "
            "these two points. That is a measurement, not an error.",
        ]

    ranked = sorted(shortfall.items(), key=lambda kv: kv[1], reverse=True)
    lines += [
        "",
        f"The rate multiple is {_ratio_text(rate_x)}, so a table that scaled "
        f"with the rate would hold {_ratio_text(rate_x)} its "
        f"{_rate_text(low.rate_hz)} bytes. What each holds instead, and where "
        "the difference between that and the whole file's growth comes from:",
        "",
    ]
    lines += _table(
        (
            "table",
            f"if it grew {_ratio_text(rate_x)}",
            f"measured at {_rate_text(high.rate_hz)}",
            "shortfall B",
            "share of the shortfall",
        ),
        [
            *[
                (
                    f"`{label}`",
                    _int_text(round(rate_x * low_point.tables.get(label, 0))),
                    _int_text(high_point.tables.get(label, 0)),
                    _int_text(round(value)),
                    f"{100.0 * value / total_shortfall:.1f}%",
                )
                for label, value in ranked
            ],
            (
                "**attributed total**",
                f"**{_int_text(round(rate_x * attributed_low))}**",
                f"**{_int_text(attributed_high)}**",
                f"**{_int_text(round(total_shortfall))}**",
                "**100.0%**",
            ),
        ],
    )

    top_label, top_value = ranked[0]
    size_x = high_point.size_bytes / low_point.size_bytes
    return lines + [
        "",
        f"**The file grew {_ratio_text(size_x)} — attributed bytes "
        f"{_ratio_text(attributed_high / attributed_low)}, the difference "
        "being SQLite's free pages, which belong to no table — for a "
        f"{_ratio_text(rate_x)} rate increase, and `{top_label}` is "
        f"{100.0 * top_value / total_shortfall:.1f}% of the difference.** The "
        "second table is an identity, not a model: every table's entry is what "
        "it would hold if it had grown with the rate, minus what it does hold, "
        "and the column sums to the whole difference with no remainder. A "
        "negative entry is a table that grew *faster* than the rate.",
        "",
        f"`{INDEX_LABEL}` is "
        f"{_int_text(low_point.tables.get(INDEX_LABEL, 0))} B at "
        f"{_rate_text(low.rate_hz)} and "
        f"{_int_text(high_point.tables.get(INDEX_LABEL, 0))} B at "
        f"{_rate_text(high.rate_hz)}, contributing "
        f"{100.0 * shortfall[INDEX_LABEL] / total_shortfall:.1f}% of the "
        "difference. **It is not the artifact's fixed cost** — most of it is "
        "indexes over rows, which arrive with the rows — and a reader reaching "
        "for 'the fixed schema-and-index cost does not scale' as the "
        "explanation should read that number first (issue #116).",
        "",
        "**What this does not license.** It is an attribution at two measured "
        "rates, not a model: no term is fitted, and every number above is a "
        "difference between two runs that happened. A third rate is a rate "
        "somebody has to run.",
    ]


def _control_rate_section(points: Sequence[ControlRatePoint]) -> list[str]:
    """How the three retention figures move with the control rate (issue #68)."""
    if len(points) < 2:
        raise BenchError(
            f"the control-rate study has {len(points)} point(s). A section with "
            "one rate in it would print the ordinary curve under a heading "
            "promising a comparison, and a reader would take the promise."
        )
    ordered = sorted(points, key=lambda p: p.rate_hz)
    lowest, highest = ordered[0], ordered[-1]

    lines = [
        "",
        "## What the control rate costs",
        "",
        "**The retention figure moves with a parameter that went unstated for",
        "three milestones** (issue #68). Enforcement emits one verdict and one",
        "chain record **per commanded action**, no resolution level coarsens",
        "either, and since issue #59 those records are the *majority* of the",
        "occurrence level's rows. The record layer is therefore linear in the",
        "rate; the **file is not**, and the last subsection here attributes the",
        "difference table by table rather than asserting a cause for it (issue",
        "#116). So every bytes/hour figure this project",
        f"publishes is a figure at **{_rate_text(BASE_CONTROL_RATE_HZ)}**, which",
        "is what `reg.scenarios.DEFAULT_DT` runs at. A real manipulator control",
        "loop runs at 1 kHz.",
        "",
        "**What is held still.** One fixed run duration —",
        f"{lowest.run_seconds:,.2f} s of robot time — one seed, one set of",
        "envelope parameters, one record parameterization. The frame count moves,",
        "because it has to: two rates cannot share both a duration and a frame",
        "count, and holding the frame count still instead would compare a minute",
        "of robot time against seconds of it, which measures how the fixed schema",
        "cost amortises (that is `--scaling`) rather than what the rate costs.",
        "",
        "**Measured points only.** No slope is fitted and no rate is inferred.",
        "The `x` column is arithmetic between the two measured endpoints and says",
        "which two they are.",
        "",
    ]
    lines += _table(
        ("held constant", "value"),
        [
            ("fixture", f"`reg.scenarios.long_run`, {lowest.curve.scenario} at the base rate"),
            ("robot time per point", f"{lowest.run_seconds:,.2f} s"),
            ("envelope samples", _int_text(lowest.curve.n_samples)),
            ("occurrence resolution", f"{lowest.curve.occurrence_resolution_s} s"),
            ("replan interval", f"{lowest.curve.replan_interval_s} s"),
            ("declaration horizon", f"{lowest.curve.declaration_horizon_s} s"),
            ("watchdog period", f"{lowest.curve.watchdog_period_s} s"),
        ],
    )
    lines += [
        "",
        "### The retention figure at each measured rate",
        "",
    ]
    lines += _bytes_per_hour_disclosure(lowest.run_seconds)

    lines += _table(
        (
            "level",
            *[_rate_text(p.rate_hz) for p in ordered],
            f"x, {_rate_text(lowest.rate_hz)} -> {_rate_text(highest.rate_hz)}",
        ),
        [
            (
                f"`{level}`",
                *[
                    _bytes_per_hour_text(p.level(level).bytes_per_hour)
                    for p in ordered
                ],
                f"**{_ratio_text(rate_multiple(ordered, level)[2])}**",
            )
            for level in RESOLUTION_LEVELS
        ],
    )

    lines += [
        "",
        "### What each rate actually ran, and whether it still answered",
        "",
        "A cheaper artifact that stopped answering is not a cheaper artifact. The",
        "verdict column is the whole curve's verdict at that rate, the column",
        "beside it names the questions that level no longer answers, and",
        "`COULD-NOT-EVALUATE` never resolves to `AGREE` here either.",
        "",
        "**Watch the finer levels as the rate rises.** The edge layer's endpoints",
        f"are quantized to `TIME_TOL_S` = {TIME_TOL_S} s, which is a **coarser**",
        "period than the control loop at any rate above",
        f"{_rate_text(1.0 / TIME_TOL_S)}. That is not a parameter this study is",
        "allowed to move — widening or narrowing a tolerance changes what the",
        "artifact claims rather than what it costs — so where a level stops",
        "agreeing at a high rate, that is the measurement.",
        "",
    ]
    rows = []
    for p in ordered:
        for level in RESOLUTION_LEVELS:
            point = p.level(level)
            rows.append(
                (
                    _rate_text(p.rate_hz),
                    f"{p.dt:g} s",
                    _int_text(p.frames),
                    f"`{level}`",
                    _int_text(point.size_bytes),
                    _bytes_per_hour_text(point.bytes_per_hour),
                    _int_text(point.nodes),
                    _int_text(point.records),
                    _int_text(point.edges),
                    point.verdict,
                    _lost_text(point),
                )
            )
    lines += _table(
        (
            "rate",
            "dt",
            "frames",
            "level",
            "SQLite B",
            "bytes/hour",
            "nodes",
            "records",
            "edges",
            "all queries",
            "what you lose",
        ),
        rows,
    )

    lines += [
        "",
        "### Why it moves",
        "",
        "The record layer, measured at each rate — this is the term that scales:",
        "",
    ]
    lines += _table(
        ("rate", "frames", "declarations", "verdicts", "faults", "chain records"),
        [
            (
                _rate_text(p.rate_hz),
                _int_text(p.frames),
                *[
                    _int_text(p.curve.attestation_counts[name])
                    for name in ("declarations", "verdicts", "faults", "chain_records")
                ],
            )
            for p in ordered
        ],
    )

    occurrence_multiple = rate_multiple(ordered, OCCURRENCE_LEVEL)[2]
    lines += [
        "",
        "**One verdict per commanded action.** The verdict count tracks the frame",
        "count exactly, and the declaration count tracks the replan interval, which",
        "is a wall-clock period and therefore does *not* move with the rate. That",
        "asymmetry is why the *rows* grow the way they do: the declarations are the",
        "same records at every rate and the verdicts are not. It is **not** on its",
        "own why the bytes grow more slowly than the rate — rows are not equal in",
        "size, and the table below is where that is measured rather than asserted.",
        "",
    ]
    lines += _sublinearity_attribution(ordered, OCCURRENCE_LEVEL)
    lines += [
        "",
        f"**Between {_rate_text(lowest.rate_hz)} and "
        f"{_rate_text(highest.rate_hz)} the occurrence level — the one",
        "`docs/plan.md` Claim 1 leads with — costs",
        f"{_ratio_text(occurrence_multiple)} as much per hour of robot time.**",
        "Whether that leaves the claim inside its stated band is a question about",
        "the *sensor* side of the comparison, which nothing in this simulator",
        "measures: `docs/sensor-baseline.md` carries the assumption, its sourced",
        "range and the arithmetic, and this table is the artifact side of it.",
        "",
        "### What this table is not",
        "",
        "* **Not a claim that 1 kHz is the right rate**, or that 50 Hz is. Both",
        "  are measured here; which one a fielded robot runs at is a fact about",
        "  that robot, and the report states the rate rather than choosing one.",
        "* **Not a fitted curve.** Two measured endpoints and the ratio between",
        "  them. `docs/plan.md` Phase 8 forbids presenting an extrapolation as a",
        "  measurement, and a straight line through these points would be one.",
        "* **Not a design change.** Declaring per behaviour segment rather than",
        "  per control step would cut the term that scales; issue #68 holds that",
        "  decision open and explicitly does not take it here.",
    ]
    return lines


def _wall_clock_section(
    results: Sequence[ScenarioResult], *, timings: bool
) -> list[str]:
    """The query table: the two answers and the verdict, and the timings or not."""
    lines = [
        "",
        "## Query wall-clock",
        "",
        f"One fixed question — **{QUESTION}** (`separation_timeline` of",
        "`docs/lossiness.md`'s supported set, reduced to a scalar) — answered",
        "from the graph alone and",
        "recomputed from the raw CSV as ground truth. Median of",
        f"{_repeats_text(results)} runs each.",
        "",
    ]
    if timings:
        lines += [
            "**The two timing columns are wall-clock and are not reproducible bit "
            "for bit.** Everything else in this report is a deterministic function "
            "of the seeds and parameters above; these two are measurements of a "
            "machine.",
            "",
        ]
    else:
        lines += [
            "**Timings omitted: `--no-timings` was given.** The "
            f"{len(WALL_CLOCK_COLUMNS)} wall-clock columns — "
            + ", ".join(f"`{c}`" for c in WALL_CLOCK_COLUMNS)
            + " — are medians of real elapsed time and a ratio over them, so two "
            "runs at one seed differ in them and should. They are dropped here, "
            "and nothing else is, which makes this report byte-comparable across "
            "runs (issue #75). It is therefore **not the report to quote a "
            "speedup from**; run without the flag for that.",
            "",
        ]
    lines += [
        "The verdict is the check that this compression kept the answer:",
        f"`AGREE` means the two paths differ by no more than "
        f"{SEPARATION_TOLERANCE_M} m,",
        "the budget `docs/lossiness.md` allocates for query 1. `DISAGREE` is a bug",
        "in the graph, not a tolerance to widen. `COULD-NOT-EVALUATE` means a path",
        "returned no answer at all, and it never resolves to `AGREE`.",
        "",
    ]

    def timing_cells(r: ScenarioResult) -> tuple[str, ...]:
        if not timings:
            return ()
        return (
            _seconds_text(r.check.graph_timing.seconds),
            _seconds_text(r.check.csv_timing.seconds),
            "n/a" if r.check.speedup is None else _ratio_text(r.check.speedup),
        )

    lines += _table(
        (
            "scenario",
            *(WALL_CLOCK_COLUMNS if timings else ()),
            "graph answer",
            "CSV answer",
            "difference",
            "verdict",
        ),
        [
            (
                f"`{r.scenario}`",
                *timing_cells(r),
                _metres_text(r.check.graph_answer),
                _metres_text(r.check.csv_answer),
                _metres_text(r.check.difference),
                r.check.verdict,
            )
            for r in results
        ],
    )
    return lines


def render(
    results: Sequence[ScenarioResult],
    *,
    seed: int,
    horizon: float,
    n_samples: int,
    envelope_seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    sensor_multiplier: float | None,
    scaling: Sequence[ScalingPoint] = (),
    scaling_control: ScalingPoint | None = None,
    resolution: ResolutionCurve | None = None,
    control_rates: Sequence[ControlRatePoint] = (),
    timings: bool = True,
) -> str:
    """Render the benchmark report as markdown. Pure — same inputs, same bytes."""
    if (
        not results
        and not scaling
        and resolution is None
        and not control_rates
    ):
        raise BenchError(
            "no scenarios were benchmarked, so there is no table to write. An "
            "empty report reads as 'the graph compresses nothing measured', "
            "which is not what happened."
        )

    timed = [*results, *[p.result for p in scaling]]
    if scaling_control is not None:
        timed.append(scaling_control.result)
    if resolution is not None:
        timed.append(resolution.source)
    timed += [p.curve.source for p in control_rates]

    lines: list[str] = [
        "# Compression benchmark — Claim 1",
        "",
        "Generated by `python -m reg.bench`. `bench/results.md` is gitignored: it",
        "is regenerated from the seeds below, and a committed copy would make the",
        "numbers look like fixtures.",
        "",
        "**What is measured:** the size of the SQLite evidence graph against the",
        "size of the raw simulator state stream it was built from, per scenario",
        "and — since issue #30 — as a function of run length.",
        "**What is not measured: anything about a real robot.** The terabytes/day",
        "figure in `docs/plan.md` is imported context about production humanoid",
        "sensor logs; nothing in this simulator produces or measures it, and no",
        "row below is evidence for it.",
        "",
        "## Run parameters",
        "",
    ]
    samples_text = (
        _int_text(n_samples)
        if results or scaling_control is not None
        else "n/a — no table in this report was measured at it"
    )
    occurrence_text = (
        f"{float(occurrence_resolution_s)} s"
        if resolution is None
        else f"{float(resolution.occurrence_resolution_s)} s"
    )
    lines += _table(
        ("parameter", "value", "what it changes"),
        [
            ("`reg` version", __version__, "everything"),
            ("simulator seed", str(int(seed)), "waypoint perturbation, all sizes"),
            ("envelope seed", str(int(envelope_seed)), "interior control samples"),
            ("envelope horizon", f"{float(horizon)} s", "envelope size, overlap rows"),
            ("envelope samples", samples_text, "envelope tightness"),
            ("envelope substep", f"{float(substep_dt)} s", "envelope tightness"),
            (
                "occurrence resolution",
                occurrence_text,
                "occurrence timestamps only — the edge layer is at TIME_TOL_S",
            ),
            (
                "raw float precision",
                str(FLOAT_PRECISION),
                "raw CSV bytes — the denominator",
            ),
            (
                "graph schema version",
                str(store.SCHEMA_VERSION),
                "SQLite bytes — the numerator",
            ),
            ("gzip level", str(GZIP_COMPRESSLEVEL), "the gzipped baseline"),
            (
                "timing repeats",
                _repeats_text(timed),
                "precision of the wall-clock table only"
                if timings
                else "nothing here — the wall-clock columns are omitted "
                "(`--no-timings`), though the repeats still ran",
            ),
        ],
    )

    if resolution is not None:
        lines += _resolution_section(resolution)

    if control_rates:
        lines += _control_rate_section(control_rates)

    if scaling:
        lines += _scaling_section(scaling, scaling_control, n_samples=n_samples)

    if not results:
        return "\n".join(lines + _caveats()) + "\n"

    lines += [
        "",
        "## Sizes and ratios",
        "",
        "`x gz CSV` is **the headline**: the gzipped CSV baseline divided by the",
        f"SQLite artifact as it sits on disk. gzip runs at level"
        f" {GZIP_COMPRESSLEVEL} — the",
        "strongest setting, i.e. the one most favourable to the baseline — and the",
        "artifact gets no such benefit, so this is the smallest of the three",
        "ratios and the one to quote. `x gz/gz` compresses both sides and is",
        "reported only so the like-for-like comparison is visible too.",
        "",
    ]

    rows = []
    for r in results:
        rows.append(
            (
                f"`{r.scenario}`",
                _int_text(r.frames),
                _int_text(r.total_nodes),
                _int_text(r.total_edges),
                _int_text(r.sizes.raw_csv),
                _int_text(r.sizes.gzip_csv),
                _int_text(r.sizes.sqlite),
                _int_text(r.sizes.gzip_sqlite),
                _ratio_text(r.sizes.ratio_vs_raw),
                f"**{_ratio_text(r.sizes.ratio_vs_gzip_csv)}**",
                _ratio_text(r.sizes.ratio_like_for_like),
            )
        )

    totals = Sizes(
        raw_csv=sum(r.sizes.raw_csv for r in results),
        gzip_csv=sum(r.sizes.gzip_csv for r in results),
        sqlite=sum(r.sizes.sqlite for r in results),
        gzip_sqlite=sum(r.sizes.gzip_sqlite for r in results),
    )
    rows.append(
        (
            "**all scenarios**",
            _int_text(sum(r.frames for r in results)),
            _int_text(sum(r.total_nodes for r in results)),
            _int_text(sum(r.total_edges for r in results)),
            _int_text(totals.raw_csv),
            _int_text(totals.gzip_csv),
            _int_text(totals.sqlite),
            _int_text(totals.gzip_sqlite),
            _ratio_text(totals.ratio_vs_raw),
            f"**{_ratio_text(totals.ratio_vs_gzip_csv)}**",
            _ratio_text(totals.ratio_like_for_like),
        )
    )
    lines += _table(
        (
            "scenario",
            "frames",
            "nodes",
            "edges",
            "raw CSV B",
            "gz CSV B",
            "SQLite B",
            "gz SQLite B",
            "x raw",
            "x gz CSV",
            "x gz/gz",
        ),
        rows,
    )

    headline = totals.ratio_vs_gzip_csv
    verdict = claim_verdict(headline)
    worst = min(results, key=lambda r: r.sizes.ratio_vs_gzip_csv)
    best = max(results, key=lambda r: r.sizes.ratio_vs_gzip_csv)
    lines += [
        "",
        f"**Headline: {_ratio_text(headline)} against gzipped CSV**, over all "
        "scenarios by total bytes. Worst single scenario "
        f"`{worst.scenario}` at {_ratio_text(worst.sizes.ratio_vs_gzip_csv)}; "
        f"best `{best.scenario}` at "
        f"{_ratio_text(best.sizes.ratio_vs_gzip_csv)}. The worst one is the "
        "number to argue with.",
        "",
        f"**Claim 1: {verdict}.** `docs/plan.md` states the success criterion as "
        f"2–4 orders of magnitude, i.e. at least "
        f"{_ratio_text(CLAIM_1_SUCCESS_RATIO)}; the headline above is "
        f"{_ratio_text(headline)}.",
    ]
    if headline < 1.0:
        lines += [
            "",
            "> **The artifact is larger than the stream it replaces.** A ratio "
            "below 1 is not a weak result, it is the opposite result: at these "
            "parameters the evidence graph costs more bytes to retain than the "
            "raw CSV would. See *Where the bytes are* below before quoting "
            "anything from this file.",
        ]
    lines += [
        "",
        "## Where the rows are",
        "",
        "The compression mechanism is the incremental rule (`reg.graph`): a "
        "relationship unchanged within tolerance extends an edge instead of "
        "emitting a row. `edges/frame` is that rule's report card — well below 1 "
        "means relationships are being held as intervals, and a value that "
        "tracks the frame count means an edge type is emitting per frame.",
        "",
    ]

    edge_types = list(store.EDGE_SPECS)
    node_kinds = list(store.NODE_TABLES)
    lines += _table(
        ("scenario", "frames", *edge_types, *node_kinds, "edges/frame"),
        [
            (
                f"`{r.scenario}`",
                _int_text(r.frames),
                *[_int_text(r.edges.get(t, 0)) for t in edge_types],
                *[_int_text(r.nodes.get(k, 0)) for k in node_kinds],
                f"{r.total_edges / r.frames:.3f}",
            )
            for r in results
        ],
    )

    labels = (*_TABLE_LABELS, INDEX_LABEL)
    attributed = [r for r in results if r.tables is not None]
    lines += [
        "",
        "## Where the bytes are",
        "",
        "Bytes per table, from SQLite's own `dbstat` — an attribution, not an",
        "estimate: the columns sum to the file size less any free pages. It is",
        "here so that a ratio can be acted on rather than just quoted. If one",
        "table dominates, that table is the thing to change.",
        "",
    ]
    if not attributed:
        lines += [
            "**Could not be attributed.** This SQLite build has no `dbstat` "
            "virtual table. That is a could-not-evaluate; no estimate is "
            "substituted for it.",
        ]
    else:
        if len(attributed) != len(results):
            missing = ", ".join(
                f"`{r.scenario}`" for r in results if r.tables is None
            )
            lines += [f"Not attributed (no `dbstat`): {missing}.", ""]
        lines += _table(
            ("scenario", *labels, "file"),
            [
                (
                    f"`{r.scenario}`",
                    *[_int_text((r.tables or {}).get(label, 0)) for label in labels],
                    _int_text(r.sizes.sqlite),
                )
                for r in attributed
            ],
        )

    lines += _wall_clock_section(results, timings=timings)

    lines += ["", "## Realistic-sensor projection", ""]
    if sensor_multiplier is None:
        lines += [
            "**Not computed. No multiplier was supplied** (`--sensor-multiplier`).",
            "",
            "There is no default for it and there should not be. docs/plan.md",
            "Phase 8: \"the claim you can actually measure is",
            "graph-vs-logged-state. The terabytes/day figure is imported context,",
            "not a result from this sim.\" A plausible multiplier invented here",
            "would be indistinguishable from a measured one by the time anyone",
            "quoted the number.",
        ]
    else:
        lines += [
            f"**PROJECTION, not a measurement.** Multiplier **{sensor_multiplier}x**,",
            "supplied on the command line and applied to the raw CSV size. Nothing",
            "in this simulator produces sensor data; this row scales the state",
            "stream by a number a reader must judge for themselves, and every",
            "figure in it inherits that judgement.",
            "",
        ]
        lines += _table(
            ("scenario", "projected stream B (PROJECTION)", "SQLite B", "x projected"),
            [
                (
                    f"`{r.scenario}`",
                    _int_text(sensor_projection_bytes(r.sizes.raw_csv, sensor_multiplier)),
                    _int_text(r.sizes.sqlite),
                    _ratio_text(
                        compression_ratio(
                            sensor_projection_bytes(r.sizes.raw_csv, sensor_multiplier),
                            r.sizes.sqlite,
                        )
                    ),
                )
                for r in results
            ],
        )

    lines += _caveats()
    return "\n".join(lines) + "\n"


def _caveats() -> list[str]:
    """The four things no number in this report is evidence for."""
    return [
        "",
        "## What these numbers are not",
        "",
        "1. **Not a sensor-log compression ratio.** The baseline is a simulator",
        "   state stream in CSV. Obstacles are re-logged every frame on purpose",
        "   (`reg.stream`) so the baseline is not quietly pre-compressed, but it",
        "   is still not a camera.",
        "2. **Not evidence for the terabytes/day figure** in `docs/plan.md`. That",
        "   is imported context about production humanoids.",
        "3. **Not a safety claim.** The envelope is a sampling-based",
        "   under-approximation (`reg.envelope`); \"the robot could not have",
        "   reached (x, y)\" is not a claim this artifact supports.",
        "4. **Not a claim about other formats.** Change",
        "   `reg.stream.FLOAT_PRECISION` or the graph schema and both sides of",
        "   every ratio move; both versions are in the header for that reason.",
        "",
    ]


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a number") from None
    if not math.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError(f"{value}: must be finite and positive")
    return value


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError(
            f"{value}: must be >= 1. `--jobs 0` is not the serial path — omitting "
            "--jobs is; a pool with no workers would run nothing."
        )
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"{value}: must be >= 0")
    return value


def _frame_counts(raw: str) -> tuple[int, ...]:
    """A comma-separated ladder of run lengths, checked for being a ladder."""
    counts: list[int] = []
    for part in str(raw).split(","):
        text = part.strip()
        if not text:
            raise argparse.ArgumentTypeError(
                f"{raw!r} has an empty entry; the ladder is a comma-separated "
                "list of frame counts, e.g. 300,1000,3000"
            )
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not an integer") from None
        if value < 2:
            raise argparse.ArgumentTypeError(
                f"{value}: a run needs at least two frames for a frame period to "
                "exist, and `reg.graph` refuses a stream without one"
            )
        if counts and value <= counts[-1]:
            raise argparse.ArgumentTypeError(
                f"{value} does not come after {counts[-1]}: the lengths must be "
                "strictly increasing, or 'the ratio is below 1.0 at every "
                "shorter measured length' becomes a claim about typing order"
            )
        counts.append(value)
    if not counts:
        raise argparse.ArgumentTypeError("no frame counts given")
    return tuple(counts)


def _rates(raw: str) -> tuple[float, ...]:
    """A comma-separated ladder of control rates in Hz, checked for being one."""
    rates: list[float] = []
    for part in str(raw).split(","):
        text = part.strip()
        if not text:
            raise argparse.ArgumentTypeError(
                f"{raw!r} has an empty entry; the ladder is a comma-separated "
                "list of control rates in Hz, e.g. 50,250,1000"
            )
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
        if not math.isfinite(value) or value <= 0.0:
            raise argparse.ArgumentTypeError(
                f"{value}: a control rate must be finite and positive"
            )
        if rates and value <= rates[-1]:
            raise argparse.ArgumentTypeError(
                f"{value} does not come after {rates[-1]}: the rates must be "
                "strictly increasing, or the multiple the report quotes between "
                "the lowest and the highest becomes a claim about typing order"
            )
        rates.append(value)
    if len(rates) < 2:
        raise argparse.ArgumentTypeError(
            f"{raw!r} is {len(rates)} rate(s). One rate is the ordinary "
            "resolution curve (`--resolution`); this study measures how the "
            "figure moves with rate, which needs at least two."
        )
    return tuple(rates)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m reg.bench",
        description=(
            "Measure the evidence graph against the raw state stream it was "
            "built from, per scenario and as a function of run length, and write "
            "a markdown report. The headline ratio is against a gzipped "
            "baseline. Same seeds, same numbers (timings excepted, and labelled)."
        ),
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=f"benchmark every scenario: {', '.join(SCENARIOS)}",
    )
    parser.add_argument(
        "--scaling",
        action="store_true",
        help=(
            "also measure the compression ratio as a function of run length, on "
            f"`reg.scenarios.long_run` at {', '.join(str(n) for n in SCALING_FRAME_COUNTS)} "
            "frames. Can be given on its own or alongside --all/--scenario. "
            "Expect tens of minutes: it is tens of thousands of envelopes."
        ),
    )
    parser.add_argument(
        "--resolution",
        action="store_true",
        help=(
            "also measure what evidence costs per unit of resolution: the "
            "occurrence layer (DSSAD-aligned, ±1 s), the transition layer (the "
            "current edge emission) and a per-frame expansion of it, as three "
            "views of one build, with bytes/hour and whether every supported "
            "query still AGREEs. Can be given on its own. This is Claim 1 as it "
            "stands after issue #30."
        ),
    )
    parser.add_argument(
        "--control-rate-hz",
        type=_rates,
        default=None,
        metavar="HZ,HZ,...",
        help=(
            "measure the resolution curve at each of these control rates, over "
            "one fixed run duration, and report how the three retention figures "
            "move (issue #68). **No default**, and there must not be one: the "
            "control rate is exactly the parameter that went unstated under every "
            "published retention figure, and a ladder this flag picked for itself "
            "would restate the problem one level down. Two rates minimum, "
            "strictly increasing, e.g. `--control-rate-hz 50,250,1000`. Can be "
            "given on its own. Expect the cost to scale with the rates: at 1 kHz "
            "one point is 20x the frames of the 50 Hz point."
        ),
    )
    parser.add_argument(
        "--scenario",
        action="append",
        metavar="NAME",
        help="benchmark one scenario; repeatable. Mutually exclusive with --all.",
    )
    parser.add_argument(
        "--out",
        metavar="PATH",
        help="markdown report to write; parent directories are created. No default.",
    )
    parser.add_argument(
        "--seed",
        type=_non_negative_int,
        default=DEFAULT_SEED,
        metavar="N",
        help=(
            f"simulator seed (default: {DEFAULT_SEED}, same as `reg.sim`). "
            "Printed in the report either way."
        ),
    )
    parser.add_argument(
        "--horizon",
        type=_positive_float,
        default=graph.ENVELOPE_HORIZON,
        metavar="SECONDS",
        help=f"envelope horizon (default: {graph.ENVELOPE_HORIZON}, docs/plan.md Phase 2)",
    )
    parser.add_argument(
        "--n-samples",
        type=_non_negative_int,
        default=graph.ENVELOPE_N_SAMPLES,
        metavar="N",
        help=(
            f"control sequences per envelope (default: {graph.ENVELOPE_N_SAMPLES}). "
            "This dominates the runtime: an envelope per frame over every "
            "scenario is tens of minutes at the default."
        ),
    )
    parser.add_argument(
        "--envelope-seed",
        type=_non_negative_int,
        default=graph.ENVELOPE_SEED,
        metavar="N",
        help=f"seed for the interior control samples (default: {graph.ENVELOPE_SEED})",
    )
    parser.add_argument(
        "--substep-dt",
        type=_positive_float,
        default=SUBSTEP_DT,
        metavar="SECONDS",
        help=f"envelope integration resolution (default: {SUBSTEP_DT})",
    )
    parser.add_argument(
        "--sensor-multiplier",
        type=_positive_float,
        default=None,
        metavar="X",
        help=(
            "if given, the report carries a projected 'realistic sensor' column "
            "equal to the raw stream times X, labelled PROJECTION. **No default**: "
            "an invented multiplier is indistinguishable from a measured one "
            "downstream, so without this flag the column does not exist."
        ),
    )
    parser.add_argument(
        "--scaling-frames",
        type=_frame_counts,
        default=SCALING_FRAME_COUNTS,
        metavar="N,N,...",
        help=(
            "the ladder of run lengths --scaling measures, strictly increasing "
            f"(default: {','.join(str(n) for n in SCALING_FRAME_COUNTS)}, from "
            "issue #30). A shorter ladder is a smaller study, and the report "
            "prints the lengths it actually ran."
        ),
    )
    parser.add_argument(
        "--scaling-n-samples",
        type=_non_negative_int,
        default=SCALING_N_SAMPLES,
        metavar="N",
        help=(
            f"control sequences per envelope for the ladder (default: "
            f"{SCALING_N_SAMPLES}). Lower than --n-samples because the ladder is "
            "tens of thousands of envelopes; since issue #28 it moves no byte "
            "count, and the report carries a control row measuring what the "
            "reduction did to the ratio."
        ),
    )
    parser.add_argument(
        "--resolution-frames",
        type=_non_negative_int,
        default=RESOLUTION_FRAME_COUNT,
        metavar="N",
        help=(
            f"run length for --resolution (default: {RESOLUTION_FRAME_COUNT}, "
            "the middle rung of issue #30's ladder — one moderate length is "
            "enough to establish a curve whose variable is resolution, not "
            "length). It also fixes the robot time --control-rate-hz holds "
            f"constant: this many frames at {BASE_CONTROL_RATE_HZ:g} Hz, so that "
            "study's base-rate row is the published curve rather than a second "
            "measurement of something near it."
        ),
    )
    parser.add_argument(
        "--resolution-n-samples",
        type=_non_negative_int,
        default=SCALING_N_SAMPLES,
        metavar="N",
        help=(
            f"control sequences per envelope for --resolution (default: "
            f"{SCALING_N_SAMPLES}, the value issue #30 established as legitimate "
            "for size-comparison work; since issue #28 it moves no byte count)."
        ),
    )
    parser.add_argument(
        "--resolution-replan-interval",
        type=_positive_float,
        default=RESOLUTION_REPLAN_INTERVAL_S,
        metavar="SECONDS",
        help=(
            "how often --resolution's scripted policy declares (default: "
            f"{RESOLUTION_REPLAN_INTERVAL_S}, the value the rest of this project "
            "parameterises its fixtures at). It sets how many declarations the "
            "run emits and is printed in the report either way."
        ),
    )
    parser.add_argument(
        "--resolution-declaration-horizon",
        type=_positive_float,
        default=RESOLUTION_DECLARATION_HORIZON_S,
        metavar="SECONDS",
        help=(
            "how long each of --resolution's declarations claims to be valid "
            f"for (default: {RESOLUTION_DECLARATION_HORIZON_S}, equal to the "
            "replan interval, so no declaration in the run is ever stale)."
        ),
    )
    parser.add_argument(
        "--resolution-watchdog-period",
        type=_positive_float,
        default=RESOLUTION_WATCHDOG_PERIOD_S,
        metavar="SECONDS",
        help=(
            "silence before --resolution's enforcement passivates (default: "
            f"{RESOLUTION_WATCHDOG_PERIOD_S}). The long-run fixture has no "
            "silent window, so a watchdog fault in this curve is a finding."
        ),
    )
    parser.add_argument(
        "--occurrence-resolution",
        type=_positive_float,
        default=graph.OCCURRENCE_TIME_RESOLUTION_S,
        metavar="SECONDS",
        help=(
            "the resolution occurrence timestamps are rounded to (default: "
            f"{graph.OCCURRENCE_TIME_RESOLUTION_S}, UN R157 DSSAD's stated "
            "accuracy). This is the variable the resolution curve prices; it "
            "does not touch the edge layer, whose endpoints are at TIME_TOL_S."
        ),
    )
    parser.add_argument(
        "--no-timings",
        action="store_true",
        help=(
            "omit the wall-clock columns of the query table "
            f"({', '.join(WALL_CLOCK_COLUMNS)}) and nothing else, making the "
            "report a deterministic function of the seeds and parameters — two "
            "runs at one seed are then comparable with `cmp` (issue #75). The "
            "query is still timed; only the columns go. Off unless given: the "
            "flag is the opt-out, and a report quoting a speedup needs them."
        ),
    )
    parser.add_argument(
        "--jobs",
        type=_positive_int,
        default=None,
        metavar="N",
        help=(
            "run the selected scenarios N at a time in separate processes "
            "(issue #74). **No default, and the serial path is what you get "
            "without it**: N is a property of the machine, so a benchmark that "
            "chose one for itself would print a wall-clock figure nobody could "
            "reproduce elsewhere. Requires --no-timings — the wall-clock columns "
            "are the only fields concurrency can reach, and timings measured "
            "under N-way contention are not comparable with the serial ones. "
            "Applies to the per-scenario table only: --scaling and "
            "--control-rate-hz are dominated by their longest rung (the "
            "30,000-frame one, the 1 kHz one), so parallelising them buys ~1.4x "
            "on six cores and costs a new way to become order-dependent. Every "
            "other figure in the report is a function of (scenario, seed, "
            "params) and is unchanged by this flag; the reports are byte-equal."
        ),
    )
    parser.add_argument(
        "--work-dir",
        metavar="PATH",
        help=(
            "keep the intermediate CSV and SQLite here instead of in a temporary "
            "directory that is deleted afterwards. The location does not enter "
            "any measurement."
        ),
    )
    return parser


def _selected(args: argparse.Namespace, parser: argparse.ArgumentParser) -> list[str]:
    if args.all and args.scenario:
        parser.error(
            "--all and --scenario are mutually exclusive. Asking for both leaves "
            "it ambiguous which set the table describes."
        )
    if args.all:
        return list(SCENARIOS)
    if not args.scenario:
        if args.scaling or args.resolution or args.control_rate_hz:
            return []
        parser.error(
            "nothing to benchmark: pass --all, --scenario NAME (repeatable), "
            "--scaling, --resolution or --control-rate-hz. Known scenarios: "
            f"{', '.join(SCENARIOS)}."
        )
    unknown = [name for name in args.scenario if name not in SCENARIOS]
    if unknown:
        parser.error(
            f"unknown scenario(s): {', '.join(unknown)}. Known scenarios: "
            f"{', '.join(SCENARIOS)}."
        )
    return list(args.scenario)


def _jobs(
    args: argparse.Namespace, parser: argparse.ArgumentParser, names: Sequence[str]
) -> int | None:
    """`--jobs`, checked against what it would actually apply to. `None` = serial."""
    if args.jobs is None:
        return None
    if not names:
        parser.error(
            "--jobs applies to the per-scenario table and no scenario was "
            "selected. --scaling, --resolution and --control-rate-hz run "
            "serially by design. Add --all or --scenario NAME, or drop --jobs."
        )
    if not args.no_timings:
        parser.error(
            "--jobs requires --no-timings. The wall-clock columns "
            f"({', '.join(WALL_CLOCK_COLUMNS)}) are medians of real elapsed "
            "time; measured while several scenarios share the machine they are "
            "not comparable with the published serial figures, and a speedup "
            "whose numerator and denominator were measured under different "
            "contention is not a ratio of anything. Measure the timings "
            "serially (drop --jobs) or measure the artifact in parallel (add "
            "--no-timings). Do not mix the two in one table."
        )
    return int(args.jobs)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    names = _selected(args, parser)
    jobs = _jobs(args, parser, names)
    if args.out is None:
        parser.error(
            "--out is required and has no default: a benchmark whose report went "
            "somewhere nobody named is a benchmark nobody can check."
        )

    work_dir = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="reg-bench-"))
    results: list[ScenarioResult] = []
    scaling: list[ScalingPoint] = []
    control: ScalingPoint | None = None
    resolution: ResolutionCurve | None = None
    control_rates: tuple[ControlRatePoint, ...] = ()
    try:
        results = run_scenarios(
            names,
            work_dir,
            jobs=jobs,
            seed=args.seed,
            horizon=args.horizon,
            n_samples=args.n_samples,
            envelope_seed=args.envelope_seed,
            substep_dt=args.substep_dt,
            occurrence_resolution_s=args.occurrence_resolution,
            progress=lambda line: print(line + "...", file=sys.stderr, flush=True),
        )
        if args.resolution:
            print(
                f"measuring the resolution curve on long_run at "
                f"{args.resolution_frames} frames "
                f"(n_samples={args.resolution_n_samples}, occurrence "
                f"resolution={args.occurrence_resolution} s)...",
                file=sys.stderr,
                flush=True,
            )
            resolution = run_resolution_curve(
                args.resolution_frames,
                work_dir / "resolution",
                seed=args.seed,
                horizon=args.horizon,
                n_samples=args.resolution_n_samples,
                envelope_seed=args.envelope_seed,
                substep_dt=args.substep_dt,
                occurrence_resolution_s=args.occurrence_resolution,
                replan_interval_s=args.resolution_replan_interval,
                declaration_horizon_s=args.resolution_declaration_horizon,
                watchdog_period_s=args.resolution_watchdog_period,
            )
        if args.control_rate_hz:
            run_seconds = control_rate_run_seconds(args.resolution_frames)
            print(
                "measuring the control-rate ladder "
                f"{','.join(f'{r:g}' for r in args.control_rate_hz)} Hz over "
                f"{run_seconds:g} s of robot time each "
                f"(n_samples={args.resolution_n_samples})...",
                file=sys.stderr,
                flush=True,
            )
            control_rates = run_control_rate_study(
                args.control_rate_hz,
                work_dir / "control-rate",
                run_seconds=run_seconds,
                seed=args.seed,
                horizon=args.horizon,
                n_samples=args.resolution_n_samples,
                envelope_seed=args.envelope_seed,
                substep_dt=args.substep_dt,
                occurrence_resolution_s=args.occurrence_resolution,
                replan_interval_s=args.resolution_replan_interval,
                declaration_horizon_s=args.resolution_declaration_horizon,
                watchdog_period_s=args.resolution_watchdog_period,
                progress=lambda line: print(line + "...", file=sys.stderr, flush=True),
            )
        if args.scaling:
            for frames in args.scaling_frames:
                print(
                    f"benchmarking long_run at {frames} frames "
                    f"(n_samples={args.scaling_n_samples})...",
                    file=sys.stderr,
                    flush=True,
                )
                scaling.append(
                    run_scaling_point(
                        frames,
                        work_dir,
                        seed=args.seed,
                        horizon=args.horizon,
                        n_samples=args.scaling_n_samples,
                        envelope_seed=args.envelope_seed,
                        substep_dt=args.substep_dt,
                        occurrence_resolution_s=args.occurrence_resolution,
                    )
                )
            if args.scaling_n_samples != args.n_samples:
                shortest = min(args.scaling_frames)
                print(
                    f"benchmarking long_run at {shortest} frames "
                    f"(control, n_samples={args.n_samples})...",
                    file=sys.stderr,
                    flush=True,
                )
                control = run_scaling_point(
                    shortest,
                    work_dir / "control",
                    seed=args.seed,
                    horizon=args.horizon,
                    n_samples=args.n_samples,
                    envelope_seed=args.envelope_seed,
                    substep_dt=args.substep_dt,
                    occurrence_resolution_s=args.occurrence_resolution,
                )
        report = render(
            results,
            seed=args.seed,
            horizon=args.horizon,
            n_samples=args.n_samples,
            envelope_seed=args.envelope_seed,
            substep_dt=args.substep_dt,
            occurrence_resolution_s=args.occurrence_resolution,
            sensor_multiplier=args.sensor_multiplier,
            scaling=scaling,
            scaling_control=control,
            resolution=resolution,
            control_rates=control_rates,
            timings=not args.no_timings,
        )
    except (BenchError, graph.GraphBuildError, store.StoreError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    finally:
        if not args.work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")

    measured = [*results, *[p.result for p in scaling]]
    if control is not None:
        measured.append(control.result)
    if resolution is not None:
        measured.append(resolution.source)
    measured += [p.curve.source for p in control_rates]
    failed = [r for r in measured if r.check.verdict != AGREE]
    for r in failed:
        print(
            f"warning: {r.scenario}: the graph and the raw CSV answered "
            f"{QUESTION!r} as {r.check.graph_answer!r} and {r.check.csv_answer!r} "
            f"-> {r.check.verdict}",
            file=sys.stderr,
        )
    if resolution is not None:
        counts = resolution.attestation_counts
        print(
            "resolution: Layer A in the measured build: "
            + " ".join(f"{name}={n}" for name, n in sorted(counts.items())),
            file=sys.stderr,
        )
        priced, total = coverage()
        print(
            f"resolution: coverage {priced}/{total} of the supported question "
            f"set priced, {total - priced} excluded with a stated reason",
            file=sys.stderr,
        )
        print(
            f"resolution: {_bytes_per_hour_disclosure_line(resolution.run_seconds)}",
            file=sys.stderr,
        )
        for point in resolution.points:
            print(
                f"resolution: {point.level}: {point.size_bytes} B "
                f"({_bytes_per_hour_text(point.bytes_per_hour)}) -> "
                f"{point.verdict}; loses {_lost_text(point)}",
                file=sys.stderr,
            )
    if control_rates:
        print(
            "control rate: "
            + _bytes_per_hour_disclosure_line(
                min(p.run_seconds for p in control_rates)
            ),
            file=sys.stderr,
        )
    for rate_point in control_rates:
        for point in rate_point.curve.points:
            print(
                f"control rate {rate_point.rate_hz:g} Hz "
                f"({rate_point.frames} frames): {point.level}: "
                f"{point.size_bytes} B "
                f"({_bytes_per_hour_text(point.bytes_per_hour)}) -> "
                f"{point.verdict}",
                file=sys.stderr,
            )
    if control_rates:
        for level in RESOLUTION_LEVELS:
            low, high, multiple = rate_multiple(control_rates, level)
            ordered = sorted(control_rates, key=lambda p: p.rate_hz)
            print(
                f"control rate: {level}: "
                f"{_bytes_per_hour_text(low)} at {ordered[0].rate_hz:g} Hz -> "
                f"{_bytes_per_hour_text(high)} at {ordered[-1].rate_hz:g} Hz "
                f"= {_ratio_text(multiple)}",
                file=sys.stderr,
            )
    print(
        f"wrote {out}: scenarios={len(results)} scaling_points={len(scaling)} "
        f"resolution_levels={0 if resolution is None else len(resolution.points)} "
        f"control_rates={len(control_rates)} "
        f"seed={args.seed}"
    )
    return EXIT_CHECK_FAILED if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

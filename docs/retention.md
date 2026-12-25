# Retention — what it costs to keep the artifact

All artifact figures are **measured** on the fixed-base planar arm (`ORIGIN_FRAME`,
`long_run`, 3,000 frames / 60 s, 16 envelope samples, 200 ms horizon, 1.0 s
occurrence resolution, 0.5 s replan/horizon, 1.0 s watchdog). Six-month totals
multiply measured `bytes/hour` by 4,380 hours (182.5 days). The sensor-log side
is a **sourced assumption (projection)**, never measured here.

Reproduce: `python -m reg.bench --resolution --seed 0` and
`python -m reg.bench --control-rate-hz 50,100,250,1000 --seed 0`.

## 50 Hz resolution curve (6 months per robot)

| Retained at (50 Hz) | `bytes/hour` | 6 months (1 robot) | 6 months (100 robots) | vs. 1 TB/day log (PROJECTION) |
|---|---:|---:|---:|---:|
| **occurrence (±1 s) — 98.5% attestation records** | **61.15 MB/h** | **267 GB** | 26.7 TB | **~684x** |
| transition (10 ms) | 191.70 MB/h | 838 GB | 83.8 TB | ~218x |
| per-frame (10 ms) | 295.44 MB/h | 1,293 GB | 129.3 TB | ~141x |
| *raw sensor log @ 1 TB/day (assumed)* | — | *182.5 TB* | *18.2 PB* | — |

The coarsest level is dominated by attestation, not scene events: of 3,166 node
rows, **3,000 (94.8%)** are verdicts, **120 (3.8%)** are declarations (**98.5%**
combined), **42 (1.3%)** are DSSAD-aligned occurrences, and **4 (0.1%)** are
entities.

## Control-rate ladder (50 Hz to 1 kHz)

Enforcement emits one verdict and chain record per commanded action, so every
level scales with control rate (sublinearly — 17.7x for a 20x rate jump — because
`declaration` rows depend on the replan interval, not the control rate).

| Control rate | occurrence | transition | per-frame |
|---|---|---|---|
| **50 Hz** (simulator default) | **61.15 MB/h → 267 GB → ~684x** | 191.70 MB/h → 838 GB → ~218x | 295.44 MB/h → 1,293 GB → ~141x |
| 100 Hz | 107.00 MB/h → 469 GB → ~389x | 314.74 MB/h → 1.38 TB → ~132x | 563.22 MB/h → 2.47 TB → ~74x |
| 250 Hz* | 247.75 MB/h → 1.09 TB → ~167x | 676.31 MB/h → 2.96 TB → ~62x | 1.47 GB/h → 6.42 TB → ~28x |
| **1 kHz*** (real manipulator) | **1.08 GB/h → 4.72 TB → ~39x** | 2.64 GB/h → 11.57 TB → ~16x | 6.51 GB/h → 28.53 TB → ~6x |

*\*250 Hz and 1 kHz exceed `TIME_BASE_MAX_RATE_HZ` (100 Hz); see
[`limitations.md`](limitations.md) §5.*

**Claim 1 as established:** at occurrence resolution, **two orders of magnitude
smaller at 50 Hz (~684x), one order at 1 kHz (~39x)** against an assumed
1 TB/day continuous sensor log.

## Sensor-log baseline (sourced range & sensitivity)

Published embodied-AI data traffic spans roughly **800 B/s** (motion-only,
~0.07 GB/day) to **246 MB/s** (~21.3 TB/day), with RGB-D teleoperation around
**185 MB/s** (~16.0 TB/day) (arXiv:2606.19769). Curated/compressed episodic
datasets like HIW-500 average ~0.5 TB/day. The **1 TB/day** assumption sits at
the low end of continuous raw logging. Ratio is linear in the assumed rate:

| Assumed sensor rate | 6-month log | vs. occurrence (267 GB) | vs. transition (838 GB) | vs. per-frame (1,293 GB) |
|---|---:|---:|---:|---:|
| 0.1 TB/day | 18.2 TB | 68x | 22x | 14x |
| 0.5 TB/day | 91.2 TB | 342x | 109x | 71x |
| **1.0 TB/day (published)** | **182.5 TB** | **684x** | **218x** | **141x** |
| 5.0 TB/day | 912.5 TB | 3,418x | 1,089x | 706x |
| 21.3 TB/day (cited max) | 3,887 TB | 14,559x | 4,639x | 3,006x |

At 50 Hz, occurrence resolution clears two orders of magnitude above
**0.146 TB/day** (and three orders only above **1.463 TB/day**). `--sensor-multiplier`
on `reg.bench` has no default, so projections are always explicit.

## Comparison against measured `ros2 bag record` MCAP bags

The original question — *is the evidence graph smaller than the state stream it
replaces?* — is answered **no**. Against 24-column `ros2 bag record` MCAP bags
(`ros:jazzy`, Docker 29.4.0, `/joint_states` + `/tf`, measured 2026-09-06):

| Fixture | Frames | Profile | Bag size (B) |
|---|---:|---|---:|
| `declared_violation` | 251 | `unset` / `none` | 147,827 / 147,831 |
| `declared_violation` | 251 | `fastwrite` | 139,621 |
| `declared_violation` | 251 | `zstd_fast` / `zstd_small` | 39,227 / 28,295 |
| `long_run_3000` | 3,000 | `unset` / `none` | 1,637,963 / 1,637,967 |
| `long_run_3000` | 3,000 | `fastwrite` | 1,541,617 |
| `long_run_3000` | 3,000 | `zstd_fast` / `zstd_small` | 360,798 / 252,034 |

At `long_run_3000`, the SQLite artifact (`3,291,136 B` at transition/schema 14+
prior to epic #313's ~3 KB `epoch_heads` overhead) is **2.01x** the uncompressed
default bag, **9.12x** `zstd_fast`, and **13.06x** `zstd_small`. The SQLite
artifact trades raw compactness for signed attestation records, random-access
queries, and zero-runtime readability.

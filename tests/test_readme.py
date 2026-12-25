"""End-to-end CLI smoke test for the incident, tamper, and witness workflow."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _run(*args: str, cwd: Path, check_exit: int = 0) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == check_exit, (
        f"cmd={args!r} expected exit {check_exit}, got {proc.returncode}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return proc


def test_cli_incident_tamper_and_witness_workflow(tmp_path: Path) -> None:
    _run(
        "-c",
        "from reg.chain import generate_keyring, write_keyring; "
        "write_keyring(generate_keyring(), 'keyring.json')",
        cwd=tmp_path,
    )
    _run(
        "-m", "reg.sim",
        "--scenario", "declared_violation",
        "--seed", "0",
        "--out", "dv.csv",
        cwd=tmp_path,
    )
    _run(
        "-m", "reg.graph", "build", "dv.csv",
        "--out", "dv.sqlite",
        "--keyring", "keyring.json",
        "--replan-interval", "0.5",
        "--declaration-horizon", "0.5",
        "--watchdog-period", "1.0",
        "--run-start", "2026-08-21T09:00:00Z",
        "--unit-id", "arm-07",
        "--operator-id", "op-day-shift",
        "--worker-notice", "not-given",
        "--dpia-reference", "none",
        "--operator-id-kind", "pseudonym",
        cwd=tmp_path,
    )

    incident = _run(
        "-m", "reg.query", "dv.sqlite",
        "--incident", "3.5",
        "--keyring", "keyring.json",
        cwd=tmp_path,
    )
    assert "verdict:    ANSWERED" in incident.stdout
    assert "integrity:  VERIFIED" in incident.stdout
    assert "DECLARATION_ACTION_MISMATCH" in incident.stdout

    _run(
        "-m", "reg.query", "dv.sqlite",
        "--verify-chain",
        "--keyring", "keyring.json",
        "--tamper", "declaration:first:horizon=9.5",
        "--tamper-out", "tampered.sqlite",
        cwd=tmp_path,
        check_exit=3,
    )
    _run(
        "-m", "reg.query", "tampered.sqlite",
        "--incident", "3.5",
        "--keyring", "keyring.json",
        cwd=tmp_path,
        check_exit=3,
    )

    _run(
        "-c",
        "from reg.commit import generate_witness, write_witness; "
        "write_witness(generate_witness('witness-safety-officer'), 'witness.json')",
        cwd=tmp_path,
    )
    _run(
        "-m", "reg.graph", "build", "dv.csv",
        "--out", "dv_witness.sqlite",
        "--keyring", "keyring.json",
        "--witness", "witness.json",
        "--replan-interval", "0.5",
        "--declaration-horizon", "0.5",
        "--watchdog-period", "1.0",
        "--run-start", "2026-08-21T09:00:00Z",
        "--unit-id", "arm-07",
        "--operator-id", "op-day-shift",
        "--worker-notice", "not-given",
        "--dpia-reference", "none",
        "--operator-id-kind", "pseudonym",
        cwd=tmp_path,
    )
    verified = _run(
        "-m", "reg.query", "dv_witness.sqlite",
        "--verify-chain",
        "--keyring", "keyring.json",
        "--witness", "witness.json",
        cwd=tmp_path,
    )
    assert "commitment: VALID" in verified.stdout

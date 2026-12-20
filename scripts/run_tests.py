"""Run plugin test suites in isolated per-plugin subprocesses from the repository root."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, slots=True)
class PluginSpec:
    name: str
    path: Path
    cov_target: str
    zone_floors: tuple[tuple[str, float], ...]


PLUGINS: tuple[PluginSpec, ...] = (
    PluginSpec(
        name="autosmm",
        path=REPO_ROOT / "plugins" / "autosmm",
        cov_target="src",
        zone_floors=(
            ("core", 85.0),
            ("services", 85.0),
            ("storage", 85.0),
            ("root", 85.0),
            ("tg", 70.0),
        ),
    ),
    PluginSpec(
        name="w1bbex-hub",
        path=REPO_ROOT / "plugins" / "w1bbex-hub",
        cov_target="hub",
        zone_floors=(
            ("root", 85.0),
            ("ui", 70.0),
        ),
    ),
)

OVERALL_COV_FLOOR = 85.0


def _scope_basetemp_args(args: list[str], plugin_name: str) -> list[str]:
    """Scope --basetemp per plugin so sequential runs do not share one temp root."""
    scoped: list[str] = []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg.startswith("--basetemp="):
            base = arg.split("=", 1)[1]
            target = Path(base) / plugin_name
            target.parent.mkdir(parents=True, exist_ok=True)
            scoped.append(f"--basetemp={target}")
            idx += 1
        elif arg == "--basetemp" and idx + 1 < len(args):
            target = Path(args[idx + 1]) / plugin_name
            target.parent.mkdir(parents=True, exist_ok=True)
            scoped.extend(["--basetemp", str(target)])
            idx += 2
        else:
            scoped.append(arg)
            idx += 1
    return scoped


def _zone_name_for_file(file_path: str) -> str:
    parts = file_path.replace("\\", "/").split("/")
    return parts[1] if len(parts) >= 3 else "root"


def _check_zone_coverage(cov_json_path: Path, spec: PluginSpec) -> list[str]:
    data = json.loads(cov_json_path.read_text(encoding="utf-8"))
    zones: dict[str, list[int]] = {}
    for file_path, info in data.get("files", {}).items():
        summary = info.get("summary", {})
        zone = _zone_name_for_file(file_path)
        bucket = zones.setdefault(zone, [0, 0])
        bucket[0] += int(summary.get("covered_lines", 0))
        bucket[1] += int(summary.get("num_statements", 0))

    floors = dict(spec.zone_floors)
    failures: list[str] = []
    total = float(data.get("totals", {}).get("percent_covered", 0.0))
    print(f"Coverage {spec.name}: total={total:.2f}% (floor={OVERALL_COV_FLOOR:.0f}%)", flush=True)
    for zone in sorted(zones):
        covered, statements = zones[zone]
        pct = 100.0 * covered / statements if statements else 100.0
        floor = floors.get(zone)
        if floor is None:
            print(f"  {zone}: {covered}/{statements} = {pct:.2f}%", flush=True)
            continue
        status = "OK" if pct >= floor else "FAIL"
        print(f"  {zone}: {covered}/{statements} = {pct:.2f}% (floor={floor:.0f}%) [{status}]", flush=True)
        if pct < floor:
            failures.append(f"{spec.name}/{zone}: {pct:.2f}% < {floor:.0f}%")
    for zone, floor in floors.items():
        if zone not in zones:
            print(f"  {zone}: MISSING (floor={floor:.0f}%) [FAIL]", flush=True)
            failures.append(f"{spec.name}/{zone}: missing from coverage report")
    return failures


def _run_plugin(spec: PluginSpec, pytest_args: list[str], *, check_coverage: bool) -> int:
    print(f"=== Running tests: {spec.name} ===", flush=True)
    plugin_args = _scope_basetemp_args(pytest_args, spec.name)
    if not check_coverage:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", *plugin_args],
            cwd=str(spec.path),
            check=False,
        )
        return proc.returncode

    with tempfile.TemporaryDirectory(prefix=f"fpc-cov-{spec.name}-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        cov_json = tmp_path / "coverage.json"
        env = os.environ.copy()
        env.setdefault("COVERAGE_FILE", str(tmp_path / ".coverage"))
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            *plugin_args,
            f"--cov={spec.cov_target}",
            f"--cov-report=json:{cov_json}",
            f"--cov-fail-under={int(OVERALL_COV_FLOOR)}",
        ]
        proc = subprocess.run(cmd, cwd=str(spec.path), env=env, check=False)
        if proc.returncode != 0:
            return proc.returncode
        if not cov_json.is_file():
            print(f"Missing coverage report: {cov_json}", file=sys.stderr, flush=True)
            return 1
        zone_failures = _check_zone_coverage(cov_json, spec)
        if zone_failures:
            print(f"Per-zone coverage below floor: {', '.join(zone_failures)}", file=sys.stderr, flush=True)
            return 1
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run fpc-plugins pytest suites in isolated per-plugin processes."
    )
    parser.add_argument(
        "--plugin",
        choices=("all", "autosmm", "w1bbex-hub"),
        default="all",
        help="Select which plugin suite to run (default: all).",
    )
    parser.add_argument(
        "--check-coverage",
        action="store_true",
        help="Enforce overall (>=85%%) and per-zone coverage floors using a temporary coverage file.",
    )
    parsed, pytest_args = parser.parse_known_args(argv)

    selected = [spec for spec in PLUGINS if parsed.plugin in ("all", spec.name)]
    first_failure = 0
    for spec in selected:
        rc = _run_plugin(spec, pytest_args, check_coverage=parsed.check_coverage)
        if rc != 0 and first_failure == 0:
            first_failure = rc
    return first_failure


if __name__ == "__main__":
    raise SystemExit(main())

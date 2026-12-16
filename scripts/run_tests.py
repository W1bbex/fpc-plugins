"""Run plugin test suites in isolated per-plugin subprocesses from the repository root."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS: tuple[tuple[str, Path], ...] = (
    ("autosmm", REPO_ROOT / "plugins" / "autosmm"),
    ("w1bbex-hub", REPO_ROOT / "plugins" / "w1bbex-hub"),
)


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
    parsed, pytest_args = parser.parse_known_args(argv)

    selected = [item for item in PLUGINS if parsed.plugin in ("all", item[0])]
    first_failure = 0
    for name, plugin_dir in selected:
        print(f"=== Running tests: {name} ===", flush=True)
        plugin_args = _scope_basetemp_args(pytest_args, name)
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", *plugin_args],
            cwd=str(plugin_dir),
            check=False,
        )
        if proc.returncode != 0 and first_failure == 0:
            first_failure = proc.returncode
    return first_failure


if __name__ == "__main__":
    raise SystemExit(main())

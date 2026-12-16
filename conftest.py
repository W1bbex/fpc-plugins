"""Root pytest guard preventing accidental multi-plugin collection in one process."""

from __future__ import annotations

from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Fail fast when a single pytest process targets both plugins sharing `src`."""
    if getattr(config.option, "help", False) or getattr(config.option, "version", False):
        return

    repo_root = Path(__file__).resolve().parent
    plugin_roots = {
        "autosmm": (repo_root / "plugins" / "autosmm").resolve(),
        "w1bbex-hub": (repo_root / "plugins" / "w1bbex-hub").resolve(),
    }
    invocation_dir = Path(config.invocation_params.dir).resolve()

    if config.args:
        targets = []
        for arg in config.args:
            raw = str(arg).split("::", 1)[0]
            if not raw or raw.startswith("-"):
                continue
            targets.append((invocation_dir / raw).resolve())
        if not targets:
            targets = [invocation_dir]
    else:
        targets = [invocation_dir]

    touched_plugins: set[str] = set()
    for name, p_root in plugin_roots.items():
        for target in targets:
            if target == p_root or p_root in target.parents or target in p_root.parents:
                touched_plugins.add(name)

    if len(touched_plugins) > 1:
        raise pytest.UsageError(
            "Cannot collect multiple plugins in one pytest process because both plugins define top-level package 'src'.\n"
            "Run all plugin suites in isolated processes from the repository root:\n"
            "  python scripts/run_tests.py\n"
            "Or run one plugin at a time:\n"
            "  python -m pytest plugins/autosmm/tests\n"
            "  python -m pytest plugins/w1bbex-hub/tests"
        )

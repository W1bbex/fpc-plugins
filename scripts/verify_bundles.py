"""Verify deterministic builds and source parity for generated plugin bundles."""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
TARGETS: tuple[tuple[str, Path], ...] = (
    ("W1bbexHub", ROOT / "plugins" / "w1bbex-hub" / "build.py"),
    ("AutoSMM", ROOT / "plugins" / "autosmm" / "build.py"),
)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _load_build_module(name: str, build_path: Path) -> ModuleType:
    if not build_path.is_file():
        raise FileNotFoundError(f"Missing build script: {build_path}")
    spec = importlib.util.spec_from_file_location(f"verify_bundle_{name}", build_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load build script spec: {build_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _render_once(mod: ModuleType) -> str:
    sources = mod._collect_sources(mod.SRC_DIR)
    meta = mod._read_runtime_metadata(mod.SRC_DIR)
    return _normalize_newlines(mod._render_bundle(sources, meta))


def verify_target(name: str, build_path: Path) -> bool:
    """Return True if target bundle builds deterministically and matches committed output."""
    mod = _load_build_module(name, build_path)
    first_render = _render_once(mod)
    second_render = _render_once(mod)
    if first_render != second_render:
        print(f"FAIL {name}: non-deterministic bundle build in {build_path}", file=sys.stderr)
        return False

    out_file = Path(mod.OUT_FILE)
    ast.parse(first_render, filename=str(out_file))

    if not out_file.is_file():
        rel_build = build_path.relative_to(ROOT).as_posix()
        print(f"FAIL {name}: missing generated bundle {out_file}; run: python {rel_build}", file=sys.stderr)
        return False

    current_content = _normalize_newlines(out_file.read_text(encoding="utf-8"))
    if current_content != first_render:
        rel_build = build_path.relative_to(ROOT).as_posix()
        rel_out = out_file.relative_to(ROOT).as_posix()
        print(f"FAIL {name}: {rel_out} is out of date with {mod.SRC_DIR.name}/; run: python {rel_build}", file=sys.stderr)
        return False

    rel_out = out_file.relative_to(ROOT).as_posix()
    print(f"OK {name}: {rel_out} is deterministic and matches {mod.SRC_DIR.name}/")
    return True


def main() -> int:
    ok = True
    for name, build_path in TARGETS:
        if not verify_target(name, build_path):
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

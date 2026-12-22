"""Mechanical AST guardrails for W1bbex Hub layer boundaries and invariants."""

from __future__ import annotations

import ast
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = PLUGIN_ROOT.parent.parent
PROD_TARGETS: tuple[Path, ...] = (PLUGIN_ROOT / "hub", PLUGIN_ROOT / "build.py", REPO_ROOT / "scripts")
INTERNAL_PACKAGES: frozenset[str] = frozenset({"hub", "ui"})
TESTS_ROOT = PLUGIN_ROOT / "tests"
MAX_MODULE_LOC = 500
MAX_FUNCTION_LOC = 80
MAX_TEST_FILE_LOC = 800
_SKIP_PARTS = {".venv", "venv", "__pycache__", ".git", ".cache", "build", "dist"}

CLI_PRINT_ALLOWLIST: frozenset[str] = frozenset({"scripts/run_tests.py", "scripts/verify_bundles.py"})
ENV_READ_ALLOWLIST: frozenset[str] = frozenset({"scripts/run_tests.py"})

FORBIDDEN_LAYER_IMPORTS: dict[str, tuple[str, ...]] = {
    "ui": (
        "handlers",
        "installer",
        "installer_fs",
        "installer_loader",
        "installer_self_update",
        "installer_verify",
        "os",
        "requests",
        "shutil",
        "sqlite3",
        "storage",
    ),
}
FORBIDDEN_MODULE_IMPORTS: dict[str, tuple[str, ...]] = {
    "hub/core.py": ("ui", "hub.ui", "handlers", "hub.handlers"),
    "hub/storage.py": ("ui", "hub.ui", "handlers", "hub.handlers"),
    "hub/plugin_inspector.py": ("ui", "hub.ui", "handlers", "hub.handlers"),
}


def _iter_prod_files() -> list[Path]:
    files: list[Path] = []
    for target in PROD_TARGETS:
        if target.is_file() and target.suffix == ".py":
            files.append(target)
        elif target.is_dir():
            files.extend(
                p for p in target.rglob("*.py")
                if not any(part in _SKIP_PARTS for part in p.parts)
            )
    return sorted(set(files))


def _rel_path(path: Path) -> str:
    try:
        return path.relative_to(PLUGIN_ROOT).as_posix()
    except ValueError:
        return path.relative_to(REPO_ROOT).as_posix()


def test_no_cross_module_private_imports() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = _rel_path(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            mod = node.module or ""
            top = mod.split(".", 1)[0]
            if node.level == 0 and top not in INTERNAL_PACKAGES:
                continue
            for alias in node.names:
                name = alias.name
                if name.startswith("_") and not (name.startswith("__") and name.endswith("__")):
                    violations.append(f"{rel}:{node.lineno} imports {name}")
    assert not violations, f"Cross-module private imports found: {violations}"


def test_no_disallowed_print_calls() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = _rel_path(path)
        if rel in CLI_PRINT_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Disallowed print() calls: {violations}"


def test_env_reads_confined_to_config() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = _rel_path(path)
        if rel in ENV_READ_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
                and node.attr in {"environ", "getenv"}
            ):
                violations.append(f"{rel}:{node.lineno} uses os.{node.attr}")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name in {"environ", "getenv"}:
                        violations.append(f"{rel}:{node.lineno} imports os.{alias.name}")
    assert not violations, f"os.environ/getenv outside config: {violations}"


def test_no_unittest_testcase_in_tests() -> None:
    violations: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                    if base_name == "TestCase":
                        violations.append(f"{_rel_path(path)}:{node.lineno} {node.name}")
    assert not violations, f"Use pure pytest instead of unittest.TestCase: {violations}"


def test_module_and_function_size_within_limit() -> None:
    mod_violations: list[str] = []
    fn_violations: list[str] = []
    for path in _iter_prod_files():
        rel = _rel_path(path)
        text = path.read_text(encoding="utf-8")
        loc = len(text.splitlines())
        if loc > MAX_MODULE_LOC:
            mod_violations.append(f"{rel} ({loc} LOC > {MAX_MODULE_LOC})")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                flen = (node.end_lineno or node.lineno) - node.lineno + 1
                if flen > MAX_FUNCTION_LOC:
                    fn_violations.append(f"{rel}:{node.lineno} {node.name} ({flen} LOC > {MAX_FUNCTION_LOC})")
    assert not mod_violations, f"Oversized modules: {mod_violations}"
    assert not fn_violations, f"Oversized functions: {fn_violations}"


def _collect_import_targets(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if isinstance(node, ast.ImportFrom):
        if node.module:
            return [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
        return [a.name for a in node.names]
    return []


def _matches_forbidden_import(name: str, forbidden: tuple[str, ...]) -> bool:
    candidates = (name, name[4:]) if name.startswith("hub.") else (name,)
    return any(
        cand == bad or cand.startswith(bad + ".")
        for cand in candidates
        for bad in forbidden
    )


def test_layer_import_boundaries() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = _rel_path(path)
        parts = Path(rel).parts
        layer = next((part for part in parts[:-1] if part in FORBIDDEN_LAYER_IMPORTS), None)
        forbidden = FORBIDDEN_LAYER_IMPORTS.get(layer, ()) if layer else ()
        forbidden = (*forbidden, *FORBIDDEN_MODULE_IMPORTS.get(rel, ()))
        if not forbidden:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            for name in _collect_import_targets(node):
                if _matches_forbidden_import(name, forbidden):
                    violations.append(f"{rel}:{node.lineno} imports {name}")
    assert not violations, f"Layer boundary violations: {violations}"


def test_test_file_hygiene() -> None:
    violations: list[str] = []
    for path in sorted(TESTS_ROOT.glob("test_*.py")):
        name = path.name
        if "resilience" in name or "regressions" in name:
            violations.append(f"{name}: catch-all test filename forbidden")
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > MAX_TEST_FILE_LOC:
            violations.append(f"{name}: {loc} LOC > {MAX_TEST_FILE_LOC}")
    assert not violations, f"Test hygiene violations: {violations}"

"""Mechanical AST guardrails for AutoSMM layer boundaries and invariants."""

from __future__ import annotations

import ast
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PROD_TARGETS: tuple[Path, ...] = (PLUGIN_ROOT / "src",)
INTERNAL_PACKAGES: frozenset[str] = frozenset({"src", "core", "services", "storage", "tg"})
TESTS_ROOT = PLUGIN_ROOT / "tests"
MAX_MODULE_LOC = 500
_SKIP_PARTS = {".venv", "venv", "__pycache__", ".git", ".cache", "build", "dist"}

CLI_PRINT_ALLOWLIST: frozenset[str] = frozenset()
ENV_READ_ALLOWLIST: frozenset[str] = frozenset()
# Ratchet: pre-existing legacy debt (shrink-only)
LEGACY_OVERSIZED_ALLOWLIST: frozenset[str] = frozenset(
    {
        "src/core/event_inbox_sync.py",
        "src/core/funpay_events.py",
        "src/core/funpay_sync.py",
        "src/core/orders.py",
        "src/core/panel_balances.py",
        "src/models.py",
        "src/plugin.py",
        "src/services/analytics.py",
        "src/services/currency.py",
        "src/services/fx_rates.py",
        "src/services/notifications.py",
        "src/storage/backups.py",
        "src/storage/db_orders.py",
        "src/storage/storage.py",
        "src/tg/common.py",
        "src/tg/files.py",
        "src/tg/lot_editor.py",
        "src/tg/panels.py",
        "src/tg/settings.py",
    }
)
LEGACY_PRIVATE_IMPORT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "src/core/buyer_commands.py",
        "src/core/buyer_delivery.py",
        "src/core/buyer_flow.py",
        "src/core/buyer_messages.py",
        "src/core/buyer_recovery.py",
        "src/core/buyer_state.py",
        "src/core/event_inbox_sync.py",
        "src/core/funpay_events.py",
        "src/core/funpay_sync.py",
        "src/core/order_polling.py",
        "src/core/order_retries.py",
        "src/core/orders.py",
        "src/core/panel_api.py",
        "src/core/panel_balances.py",
        "src/core/panel_http.py",
        "src/core/panel_status_parser.py",
        "src/core/panel_submission.py",
        "src/core/panel_submission_outcomes.py",
        "src/core/refunds.py",
        "src/plugin.py",
        "src/services/analytics.py",
        "src/services/fx_rates.py",
        "src/services/notifications.py",
        "src/services/telemetry.py",
        "src/storage/backups.py",
        "src/storage/config_storage.py",
        "src/storage/db_inbox.py",
        "src/storage/db_order_mapper.py",
        "src/storage/db_orders.py",
        "src/storage/db_state.py",
        "src/storage/storage.py",
        "src/tg/analytics.py",
        "src/tg/files.py",
        "src/tg/lot_editor.py",
        "src/tg/lots.py",
        "src/tg/panels.py",
        "src/tg/settings.py",
        "src/tg/telemetry.py",
        "src/tg/templates.py",
    }
)
LEGACY_UNITTEST_ALLOWLIST: frozenset[str] = frozenset(
    {
        "tests/test_analytics.py",
        "tests/test_build.py",
        "tests/test_buyer_flow.py",
        "tests/test_buyer_messages.py",
        "tests/test_currency.py",
        "tests/test_defaults.py",
        "tests/test_engine.py",
        "tests/test_funpay_sync.py",
        "tests/test_links.py",
        "tests/test_lot_editor.py",
        "tests/test_orders.py",
        "tests/test_panel_api.py",
        "tests/test_panel_balances_and_ui.py",
        "tests/test_refunds_and_status.py",
        "tests/test_removed_old_file_cleanup.py",
        "tests/test_resilience_edge_cases.py",
        "tests/test_storage.py",
        "tests/test_telemetry.py",
        "tests/test_tg_files_and_panels.py",
    }
)
LEGACY_LAYER_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("src/services/notifications.py", "tg.common"),
        ("src/services/telemetry.py", "tg.common"),
    }
)

FORBIDDEN_LAYER_IMPORTS: dict[str, tuple[str, ...]] = {
    "storage": ("tg",),
    "services": ("tg",),
    "core": ("tg",),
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


def test_no_cross_module_private_imports() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(PLUGIN_ROOT).as_posix()
        if rel in LEGACY_PRIVATE_IMPORT_ALLOWLIST:
            continue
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
        rel = path.relative_to(PLUGIN_ROOT).as_posix()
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
        rel = path.relative_to(PLUGIN_ROOT).as_posix()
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
    assert not violations, f"os.environ/getenv outside config: {violations}"


def test_no_unittest_testcase_in_tests() -> None:
    violations: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        rel = path.relative_to(PLUGIN_ROOT).as_posix()
        if rel in LEGACY_UNITTEST_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                    if base_name == "TestCase":
                        violations.append(f"{rel}:{node.lineno} {node.name}")
    assert not violations, f"Use pure pytest instead of unittest.TestCase: {violations}"


def test_module_size_within_limit() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(PLUGIN_ROOT).as_posix()
        if rel in LEGACY_OVERSIZED_ALLOWLIST:
            continue
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > MAX_MODULE_LOC:
            violations.append(f"{rel} ({loc} LOC > {MAX_MODULE_LOC})")
    assert not violations, f"Oversized modules: {violations}"


def test_layer_import_boundaries() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(PLUGIN_ROOT).as_posix()
        parts = path.relative_to(PLUGIN_ROOT).parts
        layer = next((part for part in parts[:-1] if part in FORBIDDEN_LAYER_IMPORTS), None)
        if layer is None:
            continue
        forbidden = FORBIDDEN_LAYER_IMPORTS[layer]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                if any(name == bad or name.startswith(bad + ".") for bad in forbidden):
                    if (rel, name) not in LEGACY_LAYER_ALLOWLIST:
                        violations.append(f"{rel}:{node.lineno} imports {name}")
    assert not violations, f"Layer boundary violations: {violations}"

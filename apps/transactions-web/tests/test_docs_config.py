"""SELF-HOSTING.md's environment variable table matches what the web app reads.

The variables are found by parsing the app's source, not by importing it: every
``os.environ.get``/``os.getenv``/``os.environ[...]`` with a literal name, plus
calls with a literal name to helpers such as ``_int_env(name, default)`` that
pass their parameter on to ``os.environ.get``.
"""

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "apps" / "transactions-web" / "src" / "transactions_web"
SELF_HOSTING = ROOT / "SELF-HOSTING.md"
SECTION = "## Environment variables"

_NO_DEFAULT = object()
"""The code passes no literal default, so the documented one can't be compared."""


@dataclass
class EnvRead:
    name: str
    default: object
    where: str


def _is_environ(node: ast.expr) -> bool:
    """``os.environ`` or a bare ``environ``."""
    if isinstance(node, ast.Attribute):
        return node.attr == "environ" and isinstance(node.value, ast.Name) and node.value.id == "os"
    return isinstance(node, ast.Name) and node.id == "environ"


def _is_env_getter(func: ast.expr) -> bool:
    """``os.environ.get``, ``os.getenv`` or a bare ``getenv``."""
    if isinstance(func, ast.Attribute):
        if func.attr == "get" and _is_environ(func.value):
            return True
        return func.attr == "getenv" and isinstance(func.value, ast.Name) and func.value.id == "os"
    return isinstance(func, ast.Name) and func.id == "getenv"


def _literal(node: ast.expr | None) -> object:
    if node is None:
        return _NO_DEFAULT
    try:
        return ast.literal_eval(node)
    except ValueError:
        return _NO_DEFAULT


def _env_helpers(trees: dict[str, ast.Module]) -> dict[str, object]:
    """Functions that read the variable named by their first parameter, with the default they fall back to.

    The default is the helper's own literal in ``os.environ.get(name, "")``; callers usually pass
    theirs as the second argument, which ``_env_reads`` prefers.
    """
    helpers: dict[str, object] = {}
    for tree in trees.values():
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef) or not function.args.args:
                continue
            param = function.args.args[0].arg
            for call in ast.walk(function):
                if (
                    isinstance(call, ast.Call)
                    and _is_env_getter(call.func)
                    and call.args
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id == param
                ):
                    helpers[function.name] = _literal(call.args[1] if len(call.args) > 1 else None)
    return helpers


def _env_reads(sources: dict[str, str]) -> dict[str, EnvRead]:
    trees = {path: ast.parse(text, filename=path) for path, text in sources.items()}
    helpers = _env_helpers(trees)
    reads: dict[str, EnvRead] = {}
    for path, tree in trees.items():
        for node in ast.walk(tree):
            name_node: ast.expr | None = None
            default: object = _NO_DEFAULT
            if isinstance(node, ast.Call) and node.args:
                func = node.func
                if _is_env_getter(func):
                    name_node = node.args[0]
                    default = _literal(node.args[1] if len(node.args) > 1 else None)
                elif isinstance(func, ast.Name) and func.id in helpers:
                    name_node = node.args[0]
                    default = _literal(node.args[1]) if len(node.args) > 1 else helpers[func.id]
            elif isinstance(node, ast.Subscript) and _is_environ(node.value):
                name_node = node.slice
            if not (isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)):
                continue
            name = name_node.value
            where = f"{Path(path).name}:{getattr(node, 'lineno', '?')}"
            if name not in reads or reads[name].default is _NO_DEFAULT:
                reads[name] = EnvRead(name, default, where)
    return reads


def _documented(markdown: str) -> dict[str, str]:
    """Variable name to the Default cell of the table in SELF-HOSTING.md's environment variables section."""
    start = markdown.index(SECTION) + len(SECTION)
    next_heading = re.search(r"^## ", markdown[start:], re.MULTILINE)
    section = markdown[start : start + next_heading.start()] if next_heading else markdown[start:]
    rows: dict[str, str] = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not line.lstrip().startswith("|") or len(cells) < 2:
            continue
        match = re.fullmatch(r"`([A-Z][A-Z0-9_]*)`", cells[0])
        if match:
            rows[match.group(1)] = cells[1]
    return rows


def _documented_literal(cell: str) -> str | None:
    """The default when the cell is just one literal value, such as `360`, or "empty"; else ``None``."""
    if cell.lower() in ("empty", "*(empty)*"):
        return ""
    match = re.fullmatch(r"`([^`]*)`", cell)
    return match.group(1) if match else None


def _code_literal(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _app_sources() -> dict[str, str]:
    return {str(path): path.read_text() for path in sorted(SOURCE.rglob("*.py"))}


@pytest.fixture(scope="module")
def reads() -> dict[str, EnvRead]:
    return _env_reads(_app_sources())


@pytest.fixture(scope="module")
def documented() -> dict[str, str]:
    return _documented(SELF_HOSTING.read_text())


def test_the_source_scan_finds_the_known_variables(reads):
    # Guards the scanner itself: if it silently found nothing, the checks below would pass vacuously.
    assert {"SECRET_KEY", "TZ", "SYNC_INTERVAL_MINUTES", "DATABASE_URL", "PORT", "HOST"} <= reads.keys()


def test_every_variable_the_app_reads_is_documented(reads, documented):
    missing = {name: read.where for name, read in reads.items() if name not in documented}
    assert not missing, f"Read by the app but missing from {SELF_HOSTING.name}'s {SECTION!r} table: {missing}"


def test_every_documented_variable_is_read_by_the_app(reads, documented):
    stale = sorted(documented.keys() - reads.keys())
    assert not stale, f"Documented in {SELF_HOSTING.name} but never read by the app: {stale}"


def test_documented_defaults_match_the_code(reads, documented):
    compared = set()
    mismatches = {}
    for name, cell in documented.items():
        doc_default = _documented_literal(cell)
        read = reads.get(name)
        if doc_default is None or read is None or read.default is _NO_DEFAULT:
            continue
        compared.add(name)
        if _code_literal(read.default) != doc_default:
            mismatches[name] = f"documented {doc_default!r}, code ({read.where}) {_code_literal(read.default)!r}"
    assert not mismatches, mismatches
    # Most rows state a plain default; make sure they were really compared.
    assert {"TZ", "SYNC_INTERVAL_MINUTES", "SYNC_COOLDOWN_MINUTES", "SECURE_COOKIES", "PORT", "HOST"} <= compared


def test_the_scanner_sees_helpers_direct_reads_and_subscripts():
    source = """
import os

def _int_env(name, default):
    value = os.environ.get(name)
    return int(value) if value else default

def _list_env(name):
    return os.environ.get(name, "").split(",")

LIMIT = _int_env("LIMIT", 5)
HOSTS = _list_env("HOSTS")
TOKEN = os.environ["TOKEN"]
MODE = os.getenv("MODE", "fast")
"""
    reads = _env_reads({"example.py": source})

    assert {name: read.default for name, read in reads.items()} == {
        "LIMIT": 5,
        "HOSTS": "",
        "TOKEN": _NO_DEFAULT,
        "MODE": "fast",
    }

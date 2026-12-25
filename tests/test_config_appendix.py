"""Appendix A of the PRD lists every environment variable, and only those that work (PRD §3.15).

Two directions, both CI failures:

* a variable the service reads that Appendix A does not list. "The service" is the
  ``arango_sparql`` package and the BYOC ``entrypoint``; a read is ``os.getenv(...)``,
  ``os.environ.get(...)``, ``os.environ[...]`` (not an assignment) or ``... in os.environ``.
  Writes (``setdefault``, ``pop``, assignment) are not reads: the entrypoint's ``.env``
  loader sets whatever names its file holds. The name is resolved from a string literal,
  a module-level constant (also one imported, anywhere in the module, from another
  module of the package), a loop over a module-level tuple of names, or a lookup in a
  module-level dict of names. A read whose name cannot be resolved that way
  fails too, so no variable can slip past the check;
* a row for a variable nothing reads, unless its description starts with
  ``**Not implemented:**``. That marker is how the appendix keeps documenting a planned
  setting without promising an operator that setting it does anything. A row that is
  marked but read fails as well, so the marker comes off when the setting is wired.

Rows under A.9 (UI build) are read by ``ui/``, and rows under A.10 (test-only) by
``tests/`` and the CI workflows, so those are searched as text instead.

The scan is static on purpose: it needs no service import, no environment and no
database, and it cannot be fooled by a code path no test happens to run.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_PRD = _REPO / "docs" / "architecture" / "PRD.md"
_PACKAGE = _REPO / "arango_sparql"
_ENTRYPOINT = _REPO / "entrypoint"
_NOT_IMPLEMENTED = "**Not implemented:**"
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Read by the service but not configuration of it, so not listed in Appendix A.
_STANDARD = {
    "PYTHONPATH": "the BYOC entrypoint prepends the project root before starting uvicorn",
}

# Listed in Appendix A, read by a dependency the service starts rather than by
# the package: each launcher leaves the setting to it.
_READ_BY_DEPENDENCY = {
    "FORWARDED_ALLOW_IPS": "uvicorn's Config; no launcher passes forwarded_allow_ips "
    "(tests/security/test_forwarded_for.py)",
}

# Appendix sections whose variables are read outside the package, as text.
_TEXT_READERS = {
    "A.9": ("ui",),
    "A.10": ("tests", ".github"),
}


# ---------------------------------------------------------------------------
# What the service reads
# ---------------------------------------------------------------------------


@dataclass
class Reads:
    """Variable names read, each with its first read site, and the reads not resolved."""

    names: dict[str, str] = field(default_factory=dict)
    unresolved: list[str] = field(default_factory=list)


def _names_in(node: ast.expr) -> list[str] | None:
    """The variable names a module-level value holds: a str, or a tuple/list/set/dict of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        items = node.elts
    elif isinstance(node, ast.Dict):
        items = node.values
    else:
        return None
    names = [item.value for item in items if isinstance(item, ast.Constant) and isinstance(item.value, str)]
    return names if len(names) == len(items) else None


def _module_constants(tree: ast.Module) -> dict[str, list[str]]:
    constants: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        names = _names_in(value)
        if names is not None:
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = names
    return constants


def _module_path(importer: Path, package_root: Path, module: str | None, level: int) -> Path | None:
    """The file a ``from <module> import ...`` in *importer* names, if it is inside the package."""
    if level:
        base = importer.parent
        for _ in range(level - 1):
            base = base.parent
    elif module and module.split(".")[0] == package_root.name:
        base, module = package_root.parent, module
    else:
        return None
    target = base.joinpath(*module.split(".")) if module else base
    for candidate in (target.with_suffix(".py"), target / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


@dataclass(frozen=True)
class _OsNames:
    """What *os*, ``os.getenv`` and ``os.environ`` are called in one module."""

    modules: frozenset[str]
    getenv: frozenset[str]
    environ: frozenset[str]

    @classmethod
    def of(cls, tree: ast.AST) -> _OsNames:
        modules, getenv, environ = {"os"}, set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {alias.asname or alias.name for alias in node.names if alias.name == "os"}
            elif isinstance(node, ast.ImportFrom) and node.module == "os" and not node.level:
                for alias in node.names:
                    if alias.name == "getenv":
                        getenv.add(alias.asname or alias.name)
                    elif alias.name == "environ":
                        environ.add(alias.asname or alias.name)
        return cls(frozenset(modules), frozenset(getenv), frozenset(environ))

    def is_environ(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.environ
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "environ"
            and isinstance(node.value, ast.Name)
            and node.value.id in self.modules
        )

    def is_getenv(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.getenv
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "getenv"
            and isinstance(node.value, ast.Name)
            and node.value.id in self.modules
        )


def _read_arguments(tree: ast.AST) -> Iterator[tuple[ast.expr, int]]:
    """The expression naming the variable, for every environment read in *tree*."""
    os_names = _OsNames.of(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args:
            func = node.func
            if os_names.is_getenv(func) or (
                isinstance(func, ast.Attribute) and func.attr == "get" and os_names.is_environ(func.value)
            ):
                yield node.args[0], node.lineno
        elif (
            isinstance(node, ast.Subscript)
            and os_names.is_environ(node.value)
            and isinstance(node.ctx, ast.Load)
        ):
            yield node.slice, node.lineno
        elif isinstance(node, ast.Compare) and any(os_names.is_environ(c) for c in node.comparators):
            yield node.left, node.lineno


def scan(files: list[Path], package_root: Path, base: Path) -> Reads:
    """Every environment variable *files* read, resolved as the module docstring describes."""
    trees = {path: ast.parse(path.read_text(encoding="utf-8"), filename=str(path)) for path in files}
    own = {path: _module_constants(tree) for path, tree in trees.items()}
    reads = Reads()
    for path, tree in trees.items():
        constants = dict(own[path])
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                source = _module_path(path, package_root, node.module, node.level)
                if source is not None and source in own:
                    for alias in node.names:
                        if alias.name in own[source]:
                            constants[alias.asname or alias.name] = own[source][alias.name]
        loops: dict[str, list[str]] = {}
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.For, ast.comprehension))
                and isinstance(node.target, ast.Name)
                and isinstance(node.iter, ast.Name)
                and node.iter.id in constants
            ):
                loops[node.target.id] = constants[node.iter.id]
        for argument, line in _read_arguments(tree):
            names: list[str] | None
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                names = [argument.value]
            elif isinstance(argument, ast.Name):
                names = constants.get(argument.id) or loops.get(argument.id)
            elif isinstance(argument, ast.Subscript) and isinstance(argument.value, ast.Name):
                names = constants.get(argument.value.id)
            else:
                names = None
            site = f"{path.relative_to(base)}:{line}"
            if not names:
                reads.unresolved.append(f"{site} reads {ast.unparse(argument)}")
                continue
            for name in names:
                reads.names.setdefault(name, site)
    return reads


def _service_files() -> list[Path]:
    return sorted(_PACKAGE.rglob("*.py")) + [_ENTRYPOINT]


# ---------------------------------------------------------------------------
# What Appendix A lists
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    section: str
    names: tuple[str, ...]
    description: str


def appendix_rows(prd: str) -> list[Row]:
    """Every variable row of Appendix A: the names in its first cell, and its description."""
    start = prd.index("## Appendix A. Configuration reference")
    text = prd[start : prd.index("## Appendix B.", start)]
    rows: list[Row] = []
    section = ""
    for line in text.splitlines():
        heading = re.match(r"### (A\.\d+) ", line)
        if heading:
            section = heading.group(1)
            continue
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        names = tuple(name for name in re.findall(r"`([^`]+)`", cells[0]) if _NAME.fullmatch(name))
        rows.append(Row(section, names, cells[-1]))
    return rows


def _read_as_text(name: str, roots: tuple[str, ...]) -> bool:
    pattern = re.compile(rf"\b{re.escape(name)}\b")
    for root in roots:
        for path in (_REPO / root).rglob("*"):
            if not path.is_file() or {"node_modules", "dist", "__pycache__"} & set(path.parts):
                continue
            if path.suffix not in {".py", ".ts", ".tsx", ".js", ".mjs", ".json", ".yml", ".yaml", ".toml"}:
                continue
            if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
                return True
    return False


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def test_every_environment_read_names_its_variable() -> None:
    reads = scan(_service_files(), _PACKAGE, _REPO)
    assert not reads.unresolved, (
        "these environment reads name no variable the check can resolve; read a string "
        "literal or a module-level constant so Appendix A can be checked against it:\n  "
        + "\n  ".join(reads.unresolved)
    )


def test_every_variable_the_service_reads_is_in_appendix_a() -> None:
    reads = scan(_service_files(), _PACKAGE, _REPO)
    listed = {name for row in appendix_rows(_PRD.read_text(encoding="utf-8")) for name in row.names}
    missing = sorted(set(reads.names) - listed - set(_STANDARD))
    assert not missing, "read by the service but not listed in PRD Appendix A:\n  " + "\n  ".join(
        f"{name} (first read at {reads.names[name]})" for name in missing
    )


def test_every_appendix_a_variable_is_read_or_marked_not_implemented() -> None:
    read = set(scan(_service_files(), _PACKAGE, _REPO).names)
    unread_unmarked: list[str] = []
    read_but_marked: list[str] = []
    for row in appendix_rows(_PRD.read_text(encoding="utf-8")):
        roots = _TEXT_READERS.get(row.section)
        marked = row.description.startswith(_NOT_IMPLEMENTED)
        for name in row.names:
            is_read = _read_as_text(name, roots) if roots else name in read or name in _READ_BY_DEPENDENCY
            if not is_read and not marked:
                unread_unmarked.append(f"{row.section} {name}")
            elif is_read and marked:
                read_but_marked.append(f"{row.section} {name}")
    assert not unread_unmarked, (
        f"Appendix A lists these, but nothing reads them: wire them, or start the "
        f"description with {_NOT_IMPLEMENTED!r}:\n  " + "\n  ".join(unread_unmarked)
    )
    assert not read_but_marked, (
        f"these are read now: take {_NOT_IMPLEMENTED!r} off their rows:\n  " + "\n  ".join(read_but_marked)
    )


# ---------------------------------------------------------------------------
# The scanner and the parser themselves
# ---------------------------------------------------------------------------


def test_the_scanner_resolves_every_supported_shape_and_flags_the_rest(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "names.py").write_text('IMPORTED_ENV = "FROM_ANOTHER_MODULE"\n')
    (package / "reader.py").write_text(
        "import os\n"
        "import os as aliased_os\n"
        "from os import environ as env, getenv as ge\n"
        "from .names import IMPORTED_ENV\n"
        'CONSTANT_ENV = "FROM_A_CONSTANT"\n'
        'LOOPED = ("LOOP_ONE", "LOOP_TWO")\n'
        'BY_KEY = {"a": "DICT_ONE", "b": "DICT_TWO"}\n'
        'os.getenv("LITERAL")\n'
        'os.environ.get("ENVIRON_GET", "x")\n'
        'os.environ["SUBSCRIPT"]\n'
        'os.environ.setdefault("NOT_A_READ", "x")\n'
        'os.environ["ASSIGNED"] = "x"\n'
        '"MEMBERSHIP" in os.environ\n'
        "os.getenv(CONSTANT_ENV)\n"
        "os.getenv(IMPORTED_ENV)\n"
        "[os.getenv(v) for v in LOOPED]\n"
        'os.getenv(BY_KEY["a"])\n'
        'aliased_os.getenv("ALIASED_MODULE")\n'
        'ge("ALIASED_GETENV")\n'
        'env.get("ALIASED_ENVIRON")\n'
        'env["ALIASED_SUBSCRIPT"]\n'
        "def f(name):\n"
        "    from .names import IMPORTED_ENV as LOCAL_ENV\n"
        "    os.getenv(LOCAL_ENV)\n"
        "    return os.getenv(name)\n"
    )
    reads = scan(sorted(package.rglob("*.py")), package, tmp_path)
    assert set(reads.names) == {
        "LITERAL",
        "ENVIRON_GET",
        "SUBSCRIPT",
        "MEMBERSHIP",
        "FROM_A_CONSTANT",
        "FROM_ANOTHER_MODULE",
        "LOOP_ONE",
        "LOOP_TWO",
        "DICT_ONE",
        "DICT_TWO",
        "ALIASED_MODULE",
        "ALIASED_GETENV",
        "ALIASED_ENVIRON",
        "ALIASED_SUBSCRIPT",
    }
    assert reads.unresolved == ["pkg/reader.py:25 reads name"]


def test_the_scan_of_the_service_finds_reads_of_every_shape() -> None:
    # A scan that silently found nothing would pass every check above.
    names = scan(_service_files(), _PACKAGE, _REPO).names
    assert {"ARANGO_URL", "HTTPS_PROXY", "ARANGO_SPARQL_DEFAULT_TENANT", "PORT", "BACKEND_PORT"} <= set(names)


def test_the_appendix_parser_reads_rows_and_their_sections() -> None:
    rows = appendix_rows(_PRD.read_text(encoding="utf-8"))
    by_name = {name: row for row in rows for name in row.names}
    assert len(by_name) > 80
    assert by_name["ARANGO_URL"].section == "A.4"
    assert by_name["RUN_INTEGRATION"].section == "A.10"
    assert by_name["INTEGRATION_HTTP_ADDRESS"] is by_name["INTEGRATION_HTTP_ADDRESS_FULL"]

"""The PRD's threat model names tests that exist: PRD §3.13, §8.6, §13.1.

Each row of the §8.6 STRIDE matrix has an **Asserted by** cell. It cites the
tests that hold the row's mitigation in force (``tests/…`` or ``ui/…`` paths,
optionally ``::Class::test`` names), or starts with **Process:** (the
mitigation is the operator's or CI's, not code) or **Not built:** (nothing to
assert yet; the Mitigation cell says what is missing). This file fails when a
row cites nothing and says neither, when a cited file or test does not exist,
when §8.6 names a test path anywhere that does not exist, or when the §13.1
list of ``tests/security/`` files and the directory disagree.

It cannot tell whether a cited test asserts what the row claims; review does
that. What it stops is the drift that left §8.6 and §13.1 citing four test
files that had never been written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = pytest.mark.security

ROOT = Path(__file__).resolve().parents[2]
PRD = ROOT / "docs" / "architecture" / "PRD.md"
SECURITY_DIR = ROOT / "tests" / "security"

#: Rows the matrix must have: T1–T21.
ROW_IDS = [f"T{n}" for n in range(1, 22)]
#: How an Asserted-by cell without a test says why.
EXEMPT_PREFIXES = ("**Process:**", "**Not built:**")
#: A cited test: a backticked path under tests/ or ui/, optionally ``::Name`` parts.
_REF = re.compile(r"`((?:tests|ui)/[^`\s:]+)((?:::[A-Za-z_][A-Za-z0-9_]*)*)`")


@dataclass(frozen=True)
class Row:
    row_id: str
    mitigation: str
    asserted_by: str


def _section(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def matrix_rows(prd: str) -> list[Row]:
    """The STRIDE matrix rows of §8.6, in order."""
    matrix = _section(prd, "**STRIDE matrix.**", "**Threats explicitly accepted")
    lines = [ln for ln in matrix.splitlines() if ln.startswith("| ")]
    header = _cells(lines[0])
    assert header[-2:] == ["Mitigation in v1.0", "Asserted by"], header
    rows = []
    for line in lines[2:]:
        cells = _cells(line)
        assert len(cells) == len(header), f"row has {len(cells)} cells, header {len(header)}: {line[:60]}"
        rows.append(Row(row_id=cells[0], mitigation=cells[-2], asserted_by=cells[-1]))
    return rows


def missing_references(text: str) -> list[str]:
    """Every cited path, class or test in *text* that does not exist."""
    missing = []
    for match in _REF.finditer(text):
        path, names = match.group(1), [n for n in match.group(2).split("::") if n]
        target = ROOT / path
        if not target.is_file():
            missing.append(path)
            continue
        if not names:
            continue
        source = target.read_text(encoding="utf-8")
        *classes, test = names
        for name in classes:
            if not re.search(rf"^class {name}\b", source, re.MULTILINE):
                missing.append(f"{path}::{name}")
        if not re.search(rf"^\s*(?:async )?def {test}\b|^class {test}\b", source, re.MULTILINE):
            missing.append(f"{path}{match.group(2)}")
    return missing


def security_table_files(prd: str) -> list[str]:
    """The file names the §13.1 security-testing table lists."""
    table = _section(prd, "**Security testing rows.**", "### 13.2")
    files = []
    for line in table.splitlines():
        if line.startswith("| `"):
            files.append(_cells(line)[0].strip("`"))
    return files


@pytest.fixture(scope="module")
def prd() -> str:
    return PRD.read_text(encoding="utf-8")


def test_the_matrix_has_every_row_once_in_order(prd: str) -> None:
    assert [row.row_id for row in matrix_rows(prd)] == ROW_IDS


def test_every_row_cites_a_test_or_says_why_not(prd: str) -> None:
    bare = [
        row.row_id
        for row in matrix_rows(prd)
        if not _REF.search(row.asserted_by) and not row.asserted_by.startswith(EXEMPT_PREFIXES)
    ]
    assert bare == [], (
        f"rows whose Asserted-by cell cites no test and is not marked Process/Not built: {bare}"
    )


def test_every_test_the_threat_model_names_exists(prd: str) -> None:
    section = _section(prd, "### 8.6 Threat model", "### 8.7")
    assert missing_references(section) == []


def test_the_security_table_lists_exactly_the_files_in_tests_security(prd: str) -> None:
    listed = security_table_files(prd)
    present = sorted(p.name for p in SECURITY_DIR.glob("test_*.py"))
    assert sorted(listed) == present
    assert len(listed) == len(set(listed)), "a file is listed twice"


def test_every_file_in_tests_security_carries_the_security_marker() -> None:
    unmarked = [
        p.name
        for p in sorted(SECURITY_DIR.glob("test_*.py"))
        if "pytestmark = pytest.mark.security" not in p.read_text(encoding="utf-8")
    ]
    assert unmarked == []


def test_the_reference_checker_finds_missing_files_classes_and_tests(tmp_path: Path) -> None:
    """The checker itself: a real reference passes, each kind of wrong one is reported."""
    real = "`tests/security/test_threat_model_table.py::test_the_matrix_has_every_row_once_in_order`"
    assert missing_references(real) == []
    assert missing_references("`tests/security/test_no_such_file.py`") == [
        "tests/security/test_no_such_file.py"
    ]
    assert missing_references("`tests/security/test_threat_model_table.py::test_no_such_test`") == [
        "tests/security/test_threat_model_table.py::test_no_such_test"
    ]
    assert missing_references("`tests/security/test_threat_model_table.py::NoSuchClass::test_x`") == [
        "tests/security/test_threat_model_table.py::NoSuchClass",
        "tests/security/test_threat_model_table.py::NoSuchClass::test_x",
    ]
    assert missing_references("`ui/src/no-such-file.test.ts`") == ["ui/src/no-such-file.test.ts"]

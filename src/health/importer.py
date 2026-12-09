"""Read Gym_3.xlsx into a block definition, with the standard library alone.

The `Reps` beside `Sets` is the range to work within (`rep_low`/`rep_high`);
the one beside `Weight` is the number hit on each set (`rep_targets`), so
`10/12/12` is a ten then two twelves. No performance is imported: the cells
carry no date. A row with a name but no `Part` is the timed finisher.
"""

from __future__ import annotations

import re
import zipfile
from datetime import date
from xml.etree import ElementTree

from .model import Block, Day, Exercise

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

# Worksheet name -> day key; "A" is the first session of the week.
DAY_KEYS = ("A", "B")


def import_workbook(path: str, started: date | None = None, name: str = "") -> Block:
    """Build a block from an `.xlsx`, one day per worksheet."""
    sheets = read_workbook(path)
    if not sheets:
        raise ValueError(f"{path} contains no worksheets")
    if len(sheets) > len(DAY_KEYS):
        raise ValueError(
            f"{path} has {len(sheets)} worksheets; this expects at most "
            f"{len(DAY_KEYS)} (one per training day)"
        )

    start = started or date.today()
    days = {
        key: Day(label=label, exercises=tuple(_exercises(rows)))
        for key, (label, rows) in zip(DAY_KEYS, sheets.items(), strict=False)
    }
    return Block(
        id=start.isoformat(),
        name=name or f"Block from {path.rsplit('/', 1)[-1]}",
        started=start.isoformat(),
        days=days,
    )


def _exercises(rows: list[list[str]]) -> list[Exercise]:
    out: list[Exercise] = []
    for row in rows[1:]:  # row 0 is the header
        cells = [c.strip() for c in row] + [""] * 7
        # Two `Reps` columns with different meanings: see the module docstring.
        part, name, sets, target_range, rest, per_set, weight = cells[:7]
        if not name:
            continue
        if not part:
            out.append(Exercise(slot="finisher", name=name))
            continue
        count = _int(sets)
        low, high = _rep_range(target_range)
        out.append(
            Exercise(
                slot=part.lower(),
                name=name,
                sets=count,
                rep_low=low,
                rep_high=high,
                # Kept even when uniform: the two columns routinely disagree.
                rep_targets=_rep_targets(per_set, count),
                rest_seconds=_rest_seconds(rest),
                seed_weight=_float(weight),
            )
        )
    return out


def _rep_range(value: str) -> tuple[int, int]:
    """`10-12` -> (10, 12); a bare `10` -> (10, 10); anything else -> (0, 0)."""
    numbers = [int(n) for n in re.findall(r"\d+", value)]
    if not numbers:
        return 0, 0
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return min(numbers), max(numbers)


def _rep_targets(value: str, sets: int) -> tuple[int, ...]:
    """`10/12/12` -> (10, 12, 12); a bare `15` across 3 sets -> (15, 15, 15).

    Padded with the last or truncated when the count disagrees with `Sets`.
    """
    numbers = [int(n) for n in re.findall(r"\d+", value)]
    if not numbers or sets <= 0:
        return ()
    if len(numbers) == 1:
        return (numbers[0],) * sets
    if len(numbers) < sets:
        numbers += [numbers[-1]] * (sets - len(numbers))
    return tuple(numbers[:sets])


def _rest_seconds(value: str) -> int:
    """`90secs` -> 90; `60-70secs` -> 65."""
    numbers = [int(n) for n in re.findall(r"\d+", value)]
    if not numbers:
        return 0
    return round(sum(numbers) / len(numbers))


def _int(value: str) -> int:
    try:
        return int(float(value))
    except ValueError:
        return 0


def _float(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def read_workbook(path: str) -> dict[str, list[list[str]]]:
    """Every worksheet as `{name: rows}`, placed by cell reference, as blank cells are omitted."""
    with zipfile.ZipFile(path) as archive:
        shared = _shared_strings(archive)
        sheets: dict[str, list[list[str]]] = {}
        for name, target in _sheet_targets(archive).items():
            sheets[name] = _rows(archive.read(target), shared)
    return sheets


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    # S314: the user's own export via the CLI, never a web upload.
    root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))  # noqa: S314
    return ["".join(t.text or "" for t in si.iter(f"{NS}t")) for si in root.findall(f"{NS}si")]


def _sheet_targets(archive: zipfile.ZipFile) -> dict[str, str]:
    """Worksheet name -> path inside the archive, in the workbook's own order."""
    # S314: as above.
    workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))  # noqa: S314
    # S314: as above.
    rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))  # noqa: S314
    targets = {rel.get("Id"): rel.get("Target", "") for rel in rels}

    out: dict[str, str] = {}
    for sheet in workbook.iter(f"{NS}sheet"):
        target = targets.get(sheet.get(f"{REL_NS}id", ""), "")
        if not target:
            continue
        path = target if target.startswith("xl/") else f"xl/{target.lstrip('/')}"
        if path in archive.namelist():
            out[sheet.get("name", "")] = path
    return out


def _rows(blob: bytes, shared: list[str]) -> list[list[str]]:
    # S314: as above.
    root = ElementTree.fromstring(blob)  # noqa: S314
    rows: list[list[str]] = []
    for row in root.iter(f"{NS}row"):
        cells: dict[int, str] = {}
        for cell in row.findall(f"{NS}c"):
            index = _column(cell.get("r", "A1"))
            cells[index] = _value(cell, shared)
        if not cells:
            continue
        width = max(cells)
        values = [cells.get(i, "") for i in range(1, width + 1)]
        if any(v.strip() for v in values):
            rows.append(values)
    return rows


def _value(cell: ElementTree.Element, shared: list[str]) -> str:
    kind = cell.get("t")
    inline = cell.find(f"{NS}is")
    if inline is not None:
        return "".join(t.text or "" for t in inline.iter(f"{NS}t"))
    node = cell.find(f"{NS}v")
    if node is None or node.text is None:
        return ""
    if kind == "s":
        index = int(node.text)
        return shared[index] if 0 <= index < len(shared) else ""
    return node.text


def _column(reference: str) -> int:
    """`C7` -> 3. Spreadsheet columns are base-26 with no zero digit."""
    letters = re.match(r"([A-Z]+)", reference)
    if not letters:
        return 1
    index = 0
    for char in letters.group(1):
        index = index * 26 + (ord(char) - 64)
    return index

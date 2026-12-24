"""CSV entity/rule extraction for domain knowledge.

Zero external dependencies — uses stdlib ``csv`` module.

Supports two CSV layouts:
1. **Entity-per-row**: each row defines a field; an ``entity`` column groups
   rows into entities. Columns: entity, field_name, type, description, nullable, pii.
2. **Entity-per-file**: no ``entity`` column; filename is the entity name;
   each row is a field. Columns: field_name, type, description, nullable, pii.

Layout is auto-detected from column headers. Any other column is appended to
the field value as ``column(value)``, and a row with no field name is kept
whole as one ``ROW`` field, so no cell is dropped.
"""

from __future__ import annotations

import csv
import io
import os
from dataclasses import dataclass, field
from typing import Any, Iterable

from .ir import Certainty, IREntity, IRField, IRSource, IRWarning


# ── CSV Parser ──


@dataclass
class CSVData:
    """Parsed CSV data."""

    headers: list[str] = field(default_factory=list)
    rows: list[dict[str, str]] = field(default_factory=list)
    layout: str = ""  # "entity_per_row" or "entity_per_file"


def csv_parse(text: str, *, filename: str = "") -> CSVData:
    """Parse CSV text into structured data with layout detection.

    Returns a CSVData object with headers, rows, and detected layout.
    """
    if not text.strip():
        return CSVData()

    # A spreadsheet export may start with a byte order mark.
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    # Rows are keyed by the stripped header. A blank or repeated header gets
    # its own name, otherwise one column would overwrite the other.
    headers: list[str] = []
    for n, raw_header in enumerate(reader.fieldnames or [], 1):
        header = raw_header.strip() or f"column-{n}"
        while header in headers:
            header += f"-{n}"
        headers.append(header)
    reader.fieldnames = headers
    rows = list(reader)

    # Normalize headers to lowercase for matching
    norm_headers = [h.strip().lower() for h in headers]

    # Auto-detect layout
    layout = "entity_per_file"  # default
    if "entity" in norm_headers or "entity_name" in norm_headers:
        layout = "entity_per_row"

    return CSVData(
        headers=headers,
        rows=rows,
        layout=layout,
    )


# ── Entity Extraction ──


def extract_entities_from_csv(
    data: CSVData,
    *,
    filename: str = "",
) -> tuple[list[IREntity], list[IRField], list[IRWarning]]:
    """Extract IREntities and standalone rules from parsed CSV data.

    Returns (entities, standalone_rules, warnings).
    """
    entities: list[IREntity] = []
    standalone_rules: list[IRField] = []
    warnings: list[IRWarning] = []

    if not data.rows:
        if data.headers:
            warnings.append(IRWarning(
                entity="",
                message=(f"{filename}: only a header line, no rows: "
                         f"{', '.join(data.headers)}"),
                source=IRSource(file=filename),
            ))
        return entities, standalone_rules, warnings

    source = IRSource(file=filename)

    if data.layout == "entity_per_row":
        entities = _extract_entity_per_row(data, source, filename, warnings)
    else:
        entities = _extract_entity_per_file(data, source, filename)

    return entities, standalone_rules, warnings


def _extract_entity_per_row(
    data: CSVData, source: IRSource, filename: str, warnings: list[IRWarning]
) -> list[IREntity]:
    """Extract entities from entity-per-row layout.

    Groups rows by the ``entity`` column, creating one IREntity per group.
    Rows with a blank ``entity`` cell are kept under the filename's entity,
    with a warning.
    """
    # Find the entity column (case-insensitive)
    norm_headers = {h.strip().lower(): h.strip() for h in data.headers}
    entity_col = norm_headers.get("entity", norm_headers.get("entity_name", ""))

    if not entity_col:
        return []

    # Group rows by entity name
    groups: dict[str, list[dict[str, str]]] = {}
    unnamed = 0
    for row in data.rows:
        entity_name = _cell(row, entity_col)
        if not entity_name:
            if not _row_text(row):
                continue
            unnamed += 1
            entity_name = _entity_name_from_filename(filename)
        if entity_name not in groups:
            groups[entity_name] = []
        groups[entity_name].append(row)
    if unnamed:
        warnings.append(IRWarning(
            entity=_entity_name_from_filename(filename),
            message=(f"{filename}: {unnamed} row(s) have no entity name, "
                     f"kept under the file name"),
            source=source,
        ))

    # Convert each group to an IREntity
    entities: list[IREntity] = []
    for entity_name, rows in groups.items():
        fields = _rows_to_fields(rows, entity_col, source, data.headers)
        entity = IREntity(
            name=_canonicalize_name(entity_name),
            fields=fields,
            sources=[source],
        )
        entities.append(entity)

    return entities


def _extract_entity_per_file(
    data: CSVData, source: IRSource, filename: str
) -> list[IREntity]:
    """Extract a single entity from entity-per-file layout.

    The entity name is derived from the filename.
    """
    entity_name = _entity_name_from_filename(filename)
    fields = _rows_to_fields(data.rows, "", source, data.headers)

    return [
        IREntity(
            name=entity_name,
            fields=fields,
            sources=[source],
        )
    ]


def _cell(row: dict[str, str], col: str) -> str:
    """The stripped cell, or "" for no such column or a short row."""
    return (row.get(col) or "").strip() if col else ""


def _row_text(row: dict[str, str], skip: Iterable[str] = ()) -> str:
    """Every non-empty cell outside ``skip`` as ``column(value)`` pairs."""
    parts = [f"{_hyphenate(col)}({_cell(row, col)})"
             for col in row if col is not None and col not in skip
             and _cell(row, col)]
    # DictReader files cells beyond the last header under None.
    parts.extend(f"extra({cell.strip()})"
                 for cell in row.get(None) or [] if cell.strip())  # type: ignore[call-overload]
    return "+".join(parts)


def _rows_to_fields(
    rows: list[dict[str, str]],
    entity_col: str,
    source: IRSource,
    headers: list[str],
) -> list[IRField]:
    """Convert CSV rows into IRField objects.

    Each row becomes one field. The field name comes from the ``field_name``
    or ``name`` column. Type, description, nullable, pii columns are compressed
    into the value; every other column follows as ``column(value)``.
    """
    norm_headers = {h.strip().lower(): h.strip() for h in headers}
    field_col = norm_headers.get(
        "field_name",
        norm_headers.get("field", norm_headers.get("name", norm_headers.get("column_name", ""))),
    )
    type_col = norm_headers.get("type", norm_headers.get("data_type", ""))
    desc_col = norm_headers.get("description", norm_headers.get("desc", ""))
    nullable_col = norm_headers.get("nullable", norm_headers.get("null", ""))
    pii_col = norm_headers.get("pii", norm_headers.get("pii_classification", ""))

    fields: list[IRField] = []

    for row in rows:
        field_name = _cell(row, field_col)
        if not field_name:
            # No field name: keep the whole row
            row_text = _row_text(row, (entity_col,))
            if row_text:
                fields.append(IRField(
                    key="ROW",
                    value=row_text,
                    raw_value=row,
                    source=source,
                    certainty=Certainty.EXPLICIT,
                ))
            continue
        used = {entity_col, field_col, type_col, desc_col}

        # Build compressed value
        parts: list[str] = []

        field_type = _cell(row, type_col)
        if field_type:
            parts.append(field_type)

        # A flag cell that is neither true nor false (a PII level, say) is
        # content, so it stays in the row text.
        for flag, col in (("nullable", nullable_col), ("pii", pii_col)):
            flag_val = _cell(row, col).lower()
            if flag_val in ("true", "yes", "1"):
                parts.append(flag)
            if flag_val in ("true", "yes", "1", "false", "no", "0"):
                used.add(col)

        desc_val = _cell(row, desc_col)

        # Compose the compressed field value
        if parts:
            value = f"{field_name}({','.join(parts)})"
        else:
            value = field_name

        other = _row_text(row, used)
        if other:
            value += f"+{other}"
        if desc_val:
            value += f"  # {desc_val}"

        fields.append(
            IRField(
                key="FIELD",
                value=value,
                raw_value=row,
                source=source,
                certainty=Certainty.EXPLICIT,
            )
        )

    return fields


def _entity_name_from_filename(filename: str) -> str:
    """Derive an entity name from a filename.

    ``customer.csv`` → ``CUSTOMER``
    ``data/order_items.csv`` → ``ORDER-ITEMS``
    """
    basename = os.path.basename(filename)
    name, _ = os.path.splitext(basename)
    return _canonicalize_name(name)


# ── Compression helpers ──


def _compress_value(val: Any) -> str:
    """Compress any Python value to L2 notation."""
    if val is None:
        return "null"
    if isinstance(val, bool):
        return str(val).lower()
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return val.replace("_", "-")
    if isinstance(val, list):
        items = [_compress_value(v) for v in val]
        return "+".join(items)
    if isinstance(val, dict):
        parts = []
        for k, v in val.items():
            cv = _compress_value(v)
            parts.append(f"{_hyphenate(k)}({cv})")
        return "+".join(parts)
    return str(val)


def _hyphenate(text: str) -> str:
    return text.replace(" ", "-").replace("_", "-")


def _canonicalize_name(name: str) -> str:
    name = name.upper().replace("_", "-").replace(" ", "-")
    for prefix in ("ENTITY-", "ENTITY_"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name

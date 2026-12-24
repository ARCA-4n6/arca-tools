# SPDX-License-Identifier: Apache-2.0
"""Minimal writer for PostgreSQL custom-format dumps (pg_dump -Fc), for synthetic test UFDRs only.

Writes what arca_tools.importers.ufdr.pgdump reads (that reader was checked against real dumps; this writer is
tested against it, not the other way round): header of archive version 1.14, a SCHEMA entry, per table a TABLE entry
with its CREATE TABLE text and a TABLE DATA entry whose data block holds the rows in COPY text format, uncompressed.
compression="zstd" writes a version 1.15 header that announces zstd, which the reader must refuse (fallback test).

    write(path, schema, [(table, [(column, sql type), ...], [row tuple, ...]), ...], compression=None)

Values: None -> NULL (\\N); backslash, tab, newline and carriage return are escaped as COPY does.
"""
from __future__ import annotations

from pathlib import Path

INT_SIZE, OFF_SIZE = 4, 8


def _int(v: int) -> bytes:
    return bytes([1 if v < 0 else 0]) + abs(v).to_bytes(INT_SIZE, "little")


def _str(s: str | None) -> bytes:
    if s is None:
        return _int(-1)
    b = s.encode("utf-8")
    return _int(len(b)) + b


def _copy_text(v) -> str:
    if v is None:
        return "\\N"
    s = str(v)
    return s.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _entry(dump_id: int, tag: str, desc: str, defn: str, namespace: str, offset: int | None) -> bytes:
    out = _int(dump_id) + _int(1 if desc == "TABLE DATA" else 0) + _str("0") + _str("0") + _str(tag) + _str(desc)
    out += _int(2) + _str(defn) + _str("") + _str("") + _str(namespace) + _str("")   # section, drop, copy, ns, space
    out += _str("heap")                                                                # table access method (1.14)
    out += _str("postgres") + _str("false") + _int(-1)                                 # owner, with oids, no deps
    out += bytes([2 if offset is not None else 1]) + (offset or 0).to_bytes(OFF_SIZE, "little")
    return out


def write(path: Path, schema: str, tables: list, compression: str | None = None) -> None:
    header = b"PGDMP" + bytes([1, 15 if compression else 14, 0, INT_SIZE, OFF_SIZE, 1])
    header += bytes([3]) if compression == "zstd" else _int(0)
    header += b"".join(_int(x) for x in (0, 0, 12, 1, 0, 126, 0))                        # creation time
    header += _str("postgres") + _str("16.0") + _str("16.0")
    blocks = []
    for i, (table, columns, rows) in enumerate(tables):
        data = "".join("\t".join(_copy_text(v) for v in row) + "\n" for row in rows) + "\\.\n"
        raw = data.encode("utf-8")
        blocks.append(bytes([1]) + _int(1000 + i) + _int(len(raw)) + raw + _int(0))

    def toc(offsets):
        entries = [_entry(1, schema, "SCHEMA", f'CREATE SCHEMA "{schema}";\n', "", None)]
        for i, (table, columns, rows) in enumerate(tables):
            cols = ",\n".join(f'    "{c}" {t}' for c, t in columns)
            entries.append(_entry(100 + i, table, "TABLE", f'CREATE TABLE "{schema}"."{table}" (\n{cols}\n);\n',
                                  schema, None))
            entries.append(_entry(1000 + i, table, "TABLE DATA", "", schema, offsets[i]))
        return _int(len(entries)) + b"".join(entries)

    size = len(header) + len(toc([0] * len(tables)))
    offsets, pos = [], size
    for b in blocks:
        offsets.append(pos)
        pos += len(b)
    Path(path).write_bytes(header + toc(offsets) + b"".join(blocks))


def dumps(schema: str, tables: list, compression: str | None = None) -> bytes:
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "db.dump"
        write(p, schema, tables, compression)
        return p.read_bytes()


__all__ = ["write", "dumps"]

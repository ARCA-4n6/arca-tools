# SPDX-License-Identifier: CC0-1.0
"""Minimal reader for PostgreSQL custom-format dumps (pg_dump -Fc), standard library only.

Taken from sauce.py in github.com/kalink0/useful_scripts (cellebrite/, CC0 1.0) and extended by the
table namespace (schema), so that no PostgreSQL tools (pg_restore) are needed on airgapped systems.
Supports archive versions 1.12 to 1.16, uncompressed or gzip-compressed data, and dumps written to a pipe
(no offsets in the table of contents).
"""
from __future__ import annotations

import re
import zlib


class PgDump:
    def __init__(self, fh):
        self.fh = fh
        if fh.read(5) != b"PGDMP":
            raise ValueError("not a pg_dump custom-format archive")
        vmaj, vmin, vrev, self.intsize, self.offsize, fmt = fh.read(6)
        self.version = (vmaj, vmin, vrev)
        if fmt != 1:
            raise ValueError(f"unsupported pg_dump format {fmt}")
        if self.version >= (1, 15, 0):
            algorithm = fh.read(1)[0]  # 0 none, 1 gzip, 2 lz4, 3 zstd
            if algorithm not in (0, 1):
                raise ValueError("only uncompressed or gzip-compressed dumps are supported")
            self.compressed = algorithm == 1
        else:
            self.compressed = self.int() != 0
        for _ in range(7):  # creation timestamp
            self.int()
        for _ in range(3):  # db name, server version, pg_dump version
            self.bytes()
        self.entries = [self._entry() for _ in range(self.int())]
        self.data_start = fh.tell()
        if not any(e["offset"] for e in self.entries if e["desc"] == "TABLE DATA"):
            self._scan_offsets()   # dump written to a pipe: no offsets in the TOC, data blocks follow it

    def _scan_offsets(self):
        by_id = {e["dump_id"]: e for e in self.entries}
        self.fh.seek(self.data_start)
        while True:
            pos = self.fh.tell()
            kind = self.fh.read(1)
            if not kind or kind[0] not in (1, 3):   # 1 = data block, 3 = large objects
                break
            dump_id = self.int()
            if dump_id in by_id:
                by_id[dump_id]["offset"] = pos
            while (n := self.int()) > 0:
                self.fh.seek(n, 1)

    def int(self):
        sign = self.fh.read(1)[0]
        value = int.from_bytes(self.fh.read(self.intsize), "little")
        return -value if sign else value

    def bytes(self):
        n = self.int()
        return self.fh.read(n) if n > 0 else b""

    def str(self):
        return self.bytes().decode("utf-8", "replace")

    def _entry(self):
        e = {"dump_id": self.int(), "had_dumper": self.int()}
        self.bytes(), self.bytes()  # table oid, oid
        e["tag"], e["desc"] = self.str(), self.str()
        self.int()  # section
        e["defn"] = self.str()
        self.bytes(), self.bytes()  # drop stmt, copy stmt
        e["namespace"] = self.str()
        self.bytes()  # tablespace
        if self.version >= (1, 14, 0):
            self.bytes()  # table access method
        if self.version >= (1, 16, 0):
            self.int()  # relkind
        self.bytes(), self.bytes()  # owner, with oids
        while self.bytes():  # dependencies, terminated by an empty string
            pass
        state = self.fh.read(1)[0]
        offset = int.from_bytes(self.fh.read(self.offsize), "little")
        e["offset"] = offset if state == 2 else None  # 2 = K_OFFSET_POS_SET
        return e

    def tables(self, namespace: str | None = None):
        """TABLE entries that have data, sorted by file offset (forward seeks only)."""
        data = {(e["namespace"], e["tag"]): e for e in self.entries if e["desc"] == "TABLE DATA" and e["offset"]}
        out = []
        for e in self.entries:
            key = (e["namespace"], e["tag"])
            if e["desc"] == "TABLE" and key in data and (namespace is None or e["namespace"] == namespace):
                cols, types = [], {}
                for line in e["defn"].splitlines():
                    line = line.strip()
                    if line.startswith('"'):
                        name, _, rest = line[1:].partition('"')
                        cols.append(name)
                        types[name] = re.sub(r"\s+NOT NULL.*|\s+DEFAULT.*|,$", "", rest.strip()).strip()
                out.append({"name": e["tag"], "namespace": e["namespace"], "columns": cols, "types": types,
                            "dump_id": data[key]["dump_id"], "offset": data[key]["offset"]})
        return sorted(out, key=lambda t: t["offset"])

    def chunks(self, table):
        """Raw (decompressed) COPY data of a table, chunk by chunk."""
        self.fh.seek(table["offset"])
        self.fh.read(1)  # block type
        if self.int() != table["dump_id"]:
            raise ValueError(f"data block mismatch for table {table['name']}")
        dec = zlib.decompressobj() if self.compressed else None
        while (n := self.int()) > 0:
            chunk = self.fh.read(n)
            yield dec.decompress(chunk) if dec else chunk
        if dec:
            yield dec.flush()

    def lines(self, table):
        """COPY text lines (one row each) up to the end marker."""
        rest = b""
        for c in self.chunks(table):
            *lines, rest = (rest + c).split(b"\n")
            for line in lines:
                if line == b"\\.":
                    return
                if line:
                    yield line
        if rest and rest != b"\\.":
            yield rest

    def rows(self, table):
        """Rows as dicts; NULL -> None, COPY text escapes resolved."""
        for line in self.lines(table):
            vals = line.decode("utf-8", "replace").split("\t")
            yield dict(zip(table["columns"], (copy_value(v) for v in vals)))


_COPY_ESC = re.compile(r"\\(?:([0-7]{1,3})|x([0-9A-Fa-f]{1,2})|(.))", re.S)
_COPY_CHR = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def copy_value(v: str):
    """One COPY text value: \\N is NULL; backslash escapes resolved (\\b \\f \\n \\r \\t \\v, octal \\ooo, hex \\xhh,
    any other character stands for itself), as PostgreSQL's COPY text format defines them."""
    if v == "\\N":
        return None
    if "\\" not in v:
        return v

    def sub(m):
        if m.group(1):
            return chr(int(m.group(1), 8) & 0xFF)
        if m.group(2):
            return chr(int(m.group(2), 16))
        return _COPY_CHR.get(m.group(3), m.group(3))
    return _COPY_ESC.sub(sub, v)

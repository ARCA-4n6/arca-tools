# SPDX-License-Identifier: Apache-2.0
"""LAVA output folder (iLEAPP/ALEAPP and other LEAPPs, LAVA schema v2) -> ARCA v0.1 package.

Usage: arca-import-lava <lava folder> <out.arca> --schemas <arca-spec>/schemas/0.1
                        [--files all|referenced] [--validate] [--no-index] [--workers N]
                        [--title TEXT] [--operator NAME] [--device-id ID] [--device-label TEXT] [--evidence-ref REF]
                        [--types TYPE,TYPE] [--app NAME] [--artifact NAME] [--app-aliases FILE]

A LAVA folder is the output of one LEAPP run over one input, so it is one device. The LEAPP writes no device
identifiers into LAVA; the device label defaults to the LEAPP and the name of its input. Non-empty case data of the
LEAPP is kept as x-lava.case.<name> on the device.

The folder is only read: _lava_artifacts.db is opened with mode=ro&immutable=1 and refused if a non-empty -wal file
lies next to it (its rows would be missing). Rows are streamed table by table, so memory stays flat. Media files
are stored byte-identical under their SHA-256 with one files.jsonl line per media item; with --files referenced only
media that a record refers to are stored. The mapping is documented in arca_tools.importers.lava.mapping.

Selection (arca_tools.selection, type AND (app OR artifact)): every record is decided once, after
importers.common.checked(); only media of the records taken are stored, with their files.jsonl lines, and --files has
no effect. Each row is first mapped with a resolver that stores nothing; a taken record gets its files afterwards. An
artifact whose rows cannot give a selected type (mapping.possible_types) is not mapped at all; its records are counted
without mapping (one per row, one per group of MMS part rows), so records_left_out stays exact. The run entry gets the
selection (spec 3), the report goes to the console and the log, and a requested app or artifact that finds nothing
gives exit code 1.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

from arca_tools import selection
from arca_tools.importers.common import checked
from arca_tools.importers.lava.mapping import PLUGIN, Artifact, Mapper, part_key, possible_types, tstamp
from arca_tools.writer import PackageWriter, sha256_file

HOST = {"name": "lava-importer (standalone host)", "version": "0.1.0"}
DB_NAME, META_NAME = "_lava_artifacts.db", "_lava_data.lava"
CASE_SKIP = re.compile(r"logo", re.I)   # the agency logo is an image, not case data
PENDING = "pending:"   # placeholder for a media file that is stored only if its record is taken


class LavaSource:
    """Read-only access to one LAVA folder."""

    def __init__(self, folder: Path):
        self.dir = Path(folder)
        self.db_path, self.meta_path = self.dir / DB_NAME, self.dir / META_NAME
        for p in (self.db_path, self.meta_path):
            if not p.is_file():
                raise FileNotFoundError(f"{p.name} not found in the LAVA folder")
        wal = self.db_path.with_name(DB_NAME + "-wal")
        if wal.exists() and wal.stat().st_size:
            raise RuntimeError(f"{wal.name} is not empty: the LEAPP or LAVA did not close the database. Close it "
                               "properly, or import a copy of the folder that includes the -wal file.")
        self.meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        if self.meta.get("lava_schema_version") != 2:
            raise RuntimeError(f"LAVA schema version {self.meta.get('lava_schema_version')!r} is not supported (2)")
        self.db = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        self.db.text_factory = lambda b: b.decode("utf-8", "replace")
        info = self.meta.get("parser_info") or {}
        self.tool = {"name": info.get("leapp_name") or "LEAPP", "version": info.get("leapp_version")}
        self.tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def artifacts(self):
        for category, arts in (self.meta.get("artifacts") or {}).items():
            for art in arts:
                yield Artifact(category, art)

    def rows(self, a: Artifact):
        """Rows in table order as dicts with _rowid. Adjacent MMS part rows of one message come as one group
        (mapping.part_key); every other row comes alone."""
        cur = self.db.execute(f'SELECT rowid AS _rowid, * FROM "{a.table.replace(chr(34), chr(34) * 2)}" ORDER BY rowid')
        names = [d[0] for d in cur.description]
        group, key = [], None
        for values in cur:
            row = dict(zip(names, values))
            k = part_key(a.table, row) if a.conv else None
            if group and (k is None or k != key):
                yield group
                group = []
            group.append(row)
            key = k
            if k is None:
                yield group
                group = []
        if group:
            yield group

    def mms_parts(self) -> dict:
        """Stored Path -> attachment row of get_sms_mms_attachments (ALEAPP smsmms.py), for the Body rule."""
        if "get_sms_mms_attachments" not in self.tables:
            return {}
        cur = self.db.execute("SELECT * FROM get_sms_mms_attachments")
        names = [d[0] for d in cur.description]
        if "stored_path" not in names:
            return {}
        return {row["stored_path"]: row for row in (dict(zip(names, v)) for v in cur) if row.get("stored_path")}

    def media_items(self):
        return self.db.execute("SELECT id, source_path, extraction_path, type, updated_at, is_embedded "
                               "FROM _lava_media_items ORDER BY rowid")

    def media_item_of(self, ref: str):
        return self.db.execute("SELECT media_item_id FROM _lava_media_references WHERE id = ?", (ref,)).fetchone()

    def media_item(self, item_id: str):
        return self.db.execute("SELECT id, source_path, extraction_path, type, updated_at, is_embedded "
                               "FROM _lava_media_items WHERE id = ?", (item_id,)).fetchone()

    def media_path(self, extraction_path: str) -> Path | None:
        if not extraction_path:
            return None
        p = (self.dir / extraction_path).resolve()
        if self.dir.resolve() not in p.parents or not p.is_file():
            return None
        return p


def media_line(item) -> dict:
    item_id, source_path, extraction_path, mime, updated_at, embedded = item
    name = os.path.basename((source_path or "").replace("\\", "/")) or os.path.basename(extraction_path or "") \
        or item_id
    line = {"name": name, "original_path": source_path or None, "mime": mime or None, "md5": None,
            "times": [t for t in [tstamp("x-lava.updated_at", updated_at)] if t], "deleted": None,
            "locator": f"{DB_NAME};media_item={item_id}", "x-lava.media_item_id": item_id,
            "x-lava.extraction_path": extraction_path}
    if embedded is not None:
        line["x-lava.is_embedded"] = bool(embedded)
    return line


def import_lava(folder: Path, out: Path, schemas: Path, files: str = "all", validate: bool = False,
                index: bool = True, title: str | None = None, operator: str | None = None, device_id: str = "dev-01",
                device_label: str | None = None, evidence_ref: str | None = None, workers: int = 0,
                progress=print, sel: selection.Selection | None = None) -> dict:
    t0 = time.time()
    sel = sel or selection.Selection()
    lazy = sel.active
    src = LavaSource(folder)
    inputs = [{"name": p.name, "size": p.stat().st_size, "sha256": sha256_file(p), "md5": None, "sha1": None}
              for p in (src.db_path, src.meta_path)]
    param_input = os.path.basename(str(src.meta.get("param_input") or "").replace("\\", "/"))
    default_label = f"{src.tool['name']} input {param_input}" if param_input else None
    device = {"device_id": device_id, "identifiers": None, "label": device_label or default_label}
    if evidence_ref:
        device["evidence_ref"] = evidence_ref
    for name, value in (src.meta.get("case_data") or {}).items():
        key = re.sub(r"[^a-z0-9_]+", "_", str(name).strip().lower()).strip("_")
        if key and value not in (None, "") and not CASE_SKIP.search(name):
            device["x-lava.case." + key] = value
    stats = {"artifacts": 0, "rows": 0, "row_count_mismatch": [], "missing_tables": [], "artifacts_not_mapped": 0}
    counts: dict[str, int] = {}
    demoted: dict[str, int] = {}
    with PackageWriter(out, schemas, title=title or f"LAVA import {src.dir.name}", plugin=PLUGIN, tool=src.tool,
                       host=HOST, inputs=inputs, devices=[device], operator=operator, validate=validate,
                       index=index, workers=workers, selection=sel) as w:
        if lazy:
            msg = "selection: only media of the records taken are stored; --files has no effect"
            progress(msg)
            w.log("info", msg)
        stored: dict[str, str | None] = {}   # media item id -> sha256 (None: file missing)

        def store(item) -> str | None:
            item_id = item[0]
            if item_id in stored:
                return stored[item_id]
            path = src.media_path(item[2])
            if path is None:
                w.log("warning", f"media item {item_id}: file not in the LAVA folder")
                stored[item_id] = None
                return None
            size = path.stat().st_size
            sha = w.add_file(lambda: open(path, "rb"), size, item[3] or None)
            w.add_file_name(dict(media_line(item), sha256=sha, size=size))
            stored[item_id] = sha
            return sha

        def resolve(ref: str) -> str | None:
            row = src.media_item_of(ref)
            if row is None:
                return None
            if row[0] in stored:
                return stored[row[0]]
            item = src.media_item(row[0])
            if item is None:
                return None
            if lazy and src.media_path(item[2]) is not None:
                return PENDING + item[0]
            return store(item)

        def take_files(rec):
            """Store the media of a taken record and put their sha256 in place of the placeholders."""
            out, seen = [], set()
            for f in rec.get("files") or ():
                sha = f["sha256"]
                if sha.startswith(PENDING):
                    sha = store(src.media_item(sha[len(PENDING):]))
                if (sha, f["role"]) not in seen:
                    seen.add((sha, f["role"]))
                    out.append(dict(f, sha256=sha))
            rec["files"] = out

        def describe(ref: str) -> dict | None:
            """What the media item of a reference says about a file that is not stored."""
            row = src.media_item_of(ref)
            item = src.media_item(row[0]) if row else None
            if item is None:
                return None
            line = media_line(item)
            return {"name": line["name"], "original_path": line["original_path"], "mime": line["mime"]}

        if files == "all" and not lazy and "_lava_media_items" in src.tables:
            for item in src.media_items():
                store(item)
        mapper = Mapper(resolve, describe, src.mms_parts())
        last = time.time()
        for a in src.artifacts():
            if a.table not in src.tables:
                if a.art.get("record_count"):
                    stats["missing_tables"].append(a.table)
                    w.log("warning", f"artifact {a.name!r}: table {a.table} not in {DB_NAME}")
                continue
            stats["artifacts"] += 1
            prov = {"x-lava.artifact": a.name, "x-lava.category": a.category, "x-lava.module": a.art.get("module")}
            n_rows = 0
            mapped = not (sel.types and not possible_types(a) & set(sel.types))   # else no row can match
            if not mapped:
                stats["artifacts_not_mapped"] += 1
            n_records = 0
            for rows in src.rows(a):
                n_rows += len(rows)
                if not mapped:   # one record per row, or per group of MMS part rows: counted, not mapped
                    n_records += 1
                    continue
                for rec in mapper.records(a, rows):
                    rec = checked(rec, demoted)
                    if not sel.matches(rec):
                        continue
                    if lazy:
                        take_files(rec)
                    w.add_record(rec, prov)
                    counts[rec["type"]] = counts.get(rec["type"], 0) + 1
                if time.time() - last > 10:
                    last = time.time()
                    progress(f"{w.n_records} records, {w.n_files} files, {w.n_rejected} rejected")
            if not mapped:
                sel.skip(n_records)
            stats["rows"] += n_rows
            if a.art.get("record_count") is not None and n_rows != a.art["record_count"]:
                stats["row_count_mismatch"].append(a.table)
                w.log("warning", f"artifact {a.name!r}: {n_rows} rows, _lava_data.lava says {a.art['record_count']}")
        for reason, n in sorted(demoted.items()):
            w.log("warning", f"{n} record(s) kept as other: {reason}")
        for reason, n in sorted(mapper.missing.items()):
            w.log("info", f"{n} missing file(s) listed, reason {reason}")
        unresolved = len(mapper.warnings)
        if unresolved:
            w.log("warning", f"{unresolved} media references without a file in the LAVA folder")
    stats.update(device=device_id, records=w.n_records, rejected=w.n_rejected, files_stored=w.n_files,
                 mapped_by_type=counts, kept_as_other=demoted, missing_files=mapper.missing,
                 media_unresolved=len(mapper.warnings), selection=sel.report(),
                 tool=src.tool, total_s=round(time.time() - t0, 1))
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="LAVA output folder -> ARCA v0.1 package")
    ap.add_argument("lava", type=Path, help="folder with _lava_artifacts.db and _lava_data.lava")
    ap.add_argument("out", type=Path)
    ap.add_argument("--schemas", type=Path, required=True, help="<arca-spec>/schemas/0.1")
    ap.add_argument("--files", choices=["all", "referenced"], default="all")
    ap.add_argument("--validate", action="store_true",
                    help="validate every record against the JSON Schemas at commit (optional, spec 8.5)")
    ap.add_argument("--no-index", action="store_true", help="do not write the optional position index index.sqlite")
    ap.add_argument("--workers", type=int, default=None,
                    help="worker processes; default: CPUs minus one with --validate, else 0")
    ap.add_argument("--title")
    ap.add_argument("--operator")
    ap.add_argument("--device-id", default="dev-01")
    ap.add_argument("--device-label")
    ap.add_argument("--evidence-ref", help="exhibit number of the device")
    selection.add_arguments(ap)
    a = ap.parse_args(argv)
    try:
        sel = selection.Selection.from_args(a)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        stats = import_lava(a.lava, a.out, a.schemas, a.files, a.validate, not a.no_index, a.title, a.operator,
                            a.device_id, a.device_label, a.evidence_ref,
                            a.workers if a.workers is not None else
                            (max(0, (os.cpu_count() or 1) - 1) if a.validate else 0), sel=sel)
    except (FileNotFoundError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(stats, indent=2))
    for line in sel.report():
        print(line, file=sys.stderr)
    return 1 if sel.not_found() else 0


if __name__ == "__main__":
    sys.exit(main())

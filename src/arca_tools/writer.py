# SPDX-License-Identifier: Apache-2.0
"""Streaming ARCA v0.1 package writer (the host part of spec section 8), for any importer.

An importer hands over records, files and file names one at a time; nothing is kept in memory per record.
The writer adds record ids and provenance (spec 6.1, 6.2), checks that every record is an object with type and
locator, optionally validates it against the JSON Schemas (spec 8.5: optional at commit; invalid ones go to
rejected.jsonl; conformance is checked separately with arca-validate), deduplicates files by SHA-256 (spec 4 rule 2), stores them in
ZIP64 segments of at most `segment_limit` bytes (spec 4 rule 3), optionally writes the position index
index.sqlite (spec 5.1: where each record line and each stored file is) and finally the manifest with the
hash-chained run entry, which lists the devices (spec 3). Records and file names name their device in
device_id; the writer checks it against the devices (spec 8.5). If the importer took only a part of its input, it
passes its arca_tools.selection.Selection as `selection`: at commit its criteria() go into the run entry (spec 3) and
its report() into the log. Without a selection, or with one that restricts nothing, the run entry has no selection.

Usage:
    with PackageWriter(out, schemas_dir, title=..., plugin=..., tool=..., host=..., inputs=[...],
                       devices=[{"device_id": "dev-01", "label": "Phone A", "identifiers": {"IMEI": ...}}]) as w:
        sha = w.add_file(opener, size)          # opener() returns a new binary stream each call
        w.add_file_name({...files.jsonl line without run_id...})
        w.add_record({...record as an importer writes it...}, extra_provenance={...})
        w.log("info", "...")

The package is complete and valid only after the context manager exits without an exception. A failed run
leaves `.partial` segments and no manifest (spec 4 rule 1).
"""
from __future__ import annotations

import datetime
import hashlib
import json
import multiprocessing
import os
import re
import sqlite3
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import BinaryIO, Callable

from .canon import canon, sha256_canon

CHUNK = 1 << 20
DEFAULT_SEGMENT_LIMIT = int(3.5 * 1024 ** 3)   # spec 4 rule 3 [Proposal]
RECORDS_PER_ENTRY = 1_000_000                  # records-NNN.jsonl split
INDEX_BATCH = 5_000
WORKER_BATCH = 500


def uuid7() -> str:
    ms = int(time.time() * 1000)
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms << 80) | (0x7 << 76) | (((rand >> 64) & 0xFFF) << 64) | (0b10 << 62) | (rand & ((1 << 62) - 1))
    return str(uuid.UUID(int=value))


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def record_id(source_sha256: str, locator: str, rtype: str) -> str:
    """Spec 6.2."""
    return hashlib.sha256(f"{source_sha256}\x00{locator}\x00{rtype}".encode("utf-8")).hexdigest()[:32]


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


_W: dict = {}


def _worker_init(schemas_dir: str | None, ctx: dict) -> None:
    _W["ctx"] = ctx
    _W["schemas"] = None
    if schemas_dir:
        from arca_validate.schemas import SchemaSet
        _W["schemas"] = SchemaSet(Path(schemas_dir))


def _prepare_batch(items: list) -> list:
    return [_prepare(item, _W["ctx"], _W["schemas"]) for item in items]


def _prepare(item: tuple, ctx: dict, schemas) -> dict:
    """Host fields (spec 6.1, 6.2), schema validation (spec 8.5) and canonical JSON for one record.
    Pure function of its input, so it can run in a worker process."""
    rec, extra_provenance, src = item
    if not isinstance(rec, dict) or not isinstance(rec.get("type"), str) or not isinstance(rec.get("locator"), str):
        # spec 8.5: always checked, both are needed for the record id
        return {"errors": "not a JSON object with type and locator", "line": canon(rec), "locator": None}
    rec["record_id"] = record_id(src, rec["locator"], rec["type"])
    rec["run_id"] = ctx["run_id"]
    prov = {"source_sha256": src, "locator": rec["locator"], "tool": ctx["tool"].get("name"),
            "tool_version": ctx["tool"].get("version"), "plugin": ctx["plugin"]["name"],
            "plugin_version": ctx["plugin"]["version"], "run_id": ctx["run_id"]}
    if extra_provenance:
        prov.update(extra_provenance)
    rec["provenance"] = prov
    errors = None
    if schemas:
        schema = schemas.record_types.get(rec["type"])
        errs = (schemas.errors(schema, rec) if schema else [f"unknown record type {rec['type']!r}"])
        errs += schemas.host_field_errors(rec)
        errors = "; ".join(errs) if errs else None
    line = canon(rec)
    if errors:
        return {"errors": errors, "line": line, "locator": rec.get("locator")}
    first = next((t.get("utc") for t in rec.get("times") or () if isinstance(t, dict) and t.get("utc")), None)
    return {"errors": None, "line": line, "locator": rec["locator"], "record_id": rec["record_id"],
            "type": rec["type"], "ts_utc": first, "device_id": rec.get("device_id"),
            "files": [f.get("sha256") for f in rec.get("files") or () if isinstance(f, dict)]}


class PackageWriter:
    def __init__(self, out: Path, schemas_dir: Path, *, title: str, plugin: dict, tool: dict, host: dict,
                 inputs: list[dict], devices: list[dict], operator: str | None = None,
                 validate: bool = False, segment_limit: int = DEFAULT_SEGMENT_LIMIT, index: bool = True,
                 workers: int = 0, selection=None):
        out = Path(out)
        if out.exists():
            raise FileExistsError(f"{out} exists; ARCA packages are never overwritten")
        self.out, self.schemas_dir = out, Path(schemas_dir)
        self.title, self.plugin, self.tool, self.host, self.inputs = title, plugin, tool, host, inputs
        self.devices: list[dict] = []
        for d in devices:
            self.add_device(d)
        self.operator, self.segment_limit, self.index = operator, segment_limit, index
        self.selection = selection   # arca_tools.selection.Selection or None; its criteria go into the run entry
        self.run_id, self.package_id = uuid7(), uuid7()
        self.started = utc_now()
        self.default_source = inputs[0]["sha256"]
        self.schemas = None
        if validate:
            from arca_validate.schemas import SchemaSet   # reference validator of arca-spec (jsonschema)
            self.schemas = SchemaSet(self.schemas_dir)
        (out / "containers").mkdir(parents=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="arca-", dir=out))
        self.segments: list[str] = []
        self.zip: zipfile.ZipFile | None = None
        self.seg_bytes = 0
        self.stored: set[str] = set()          # sha256 stored in this run
        self.n_records = self.n_rejected = self.n_files = self.n_names = 0
        self.rec_parts: list[Path] = []
        self.rec_fh = None
        self.rec_in_part = 0
        self.names_fh = open(self.tmp / "files.jsonl", "w", encoding="utf-8")
        self.rejected_fh = open(self.tmp / "rejected.jsonl", "w", encoding="utf-8")
        self.log_fh = open(self.tmp / "log.jsonl", "w", encoding="utf-8")
        self.mime: dict[str, str | None] = {}
        self.db = None
        if index:
            self._open_index()
        self._ctx = {"run_id": self.run_id, "plugin": self.plugin, "tool": self.tool}
        self.workers, self.pool, self._buffer, self._pending = workers, None, [], []
        if workers > 0:
            ctx = multiprocessing.get_context("spawn")   # same behaviour on Windows and Linux
            self.pool = ctx.Pool(workers, _worker_init, (str(self.schemas_dir) if validate else None, self._ctx))
        self.log("info", f"run {self.run_id} started; schema validation at commit: {'on' if validate else 'off'}", 0)

    # ------------------------------------------------------------------ index
    def _open_index(self) -> None:
        """Optional position index (spec 5.1). Secondary indexes are built after the bulk load."""
        self.db = sqlite3.connect(self.out / "index.sqlite")
        self.db.execute("PRAGMA journal_mode = OFF")     # the index is rebuildable; a crashed run is discarded
        self.db.execute("PRAGMA synchronous = OFF")
        ddl = (self.schemas_dir / "index.sql").read_text(encoding="utf-8")
        ddl = re.sub(r"--[^\n]*", "", ddl)              # comments may contain ';'
        statements = [st for st in ddl.split(";") if "CREATE" in st.upper()]
        create = [st for st in statements if "CREATE TABLE" in st.upper()]
        self._index_ddl = ";".join(st for st in statements if "CREATE INDEX" in st.upper())
        self.db.executescript(";".join(create))
        self.rows: list = []

    def _flush(self) -> None:
        if self.db is not None and self.rows:
            # segment and entry are known only at commit; see _index_finish
            self.db.executemany("INSERT INTO record VALUES (?,?,?,?,?,'',?,?)", self.rows)
        self.rows = []

    # ------------------------------------------------------------------ devices
    def add_device(self, device: dict) -> None:
        """Add a device to the run (spec 3). Allowed until commit, before the first line that names it."""
        if any(d["device_id"] == device["device_id"] for d in self.devices):
            raise ValueError(f"device_id {device['device_id']!r} listed twice")
        entry = {"device_id": device["device_id"], "label": device.get("label"),
                 "identifiers": device.get("identifiers") or None}
        for key in ("evidence_ref", "parent_device_id"):
            if device.get(key) is not None:
                entry[key] = device[key]
        entry.update({k: v for k, v in device.items() if k.startswith("x-")})   # lab-specific fields
        self.devices.append(entry)

    def _device_error(self, device_id) -> str | None:
        """Spec 3 / 8.5: device_id must be a listed device; required with several devices."""
        if device_id is None:
            return "device_id is missing; the run has several devices" if len(self.devices) > 1 else None
        if not any(d["device_id"] == device_id for d in self.devices):
            return f"device_id {device_id!r} is not one of the run's devices"
        return None

    def _device_of(self, device_id):
        return device_id or (self.devices[0]["device_id"] if len(self.devices) == 1 else None)

    # ------------------------------------------------------------------ files
    def _segment(self) -> zipfile.ZipFile:
        if self.zip is None:
            name = f"containers/r-{self.run_id}-{len(self.segments):03d}.zip"
            self.segments.append(name)
            self.zip = zipfile.ZipFile(self.out / (name + ".partial"), "w", allowZip64=True)
            self.seg_bytes = 0
        return self.zip

    def _close_segment(self) -> None:
        if self.zip is not None:
            self.zip.close()
            self.zip = None

    def add_file(self, opener: Callable[[], BinaryIO], size: int | None = None, mime: str | None = None) -> str:
        """Store one file by content. Reads it twice (hash, then copy) so nothing is buffered on disk."""
        h = hashlib.sha256()
        with opener() as f:
            for block in iter(lambda: f.read(CHUNK), b""):
                h.update(block)
        sha = h.hexdigest()
        if sha in self.stored:
            return sha
        if self.zip is not None and size and self.seg_bytes and self.seg_bytes + size > self.segment_limit:
            self._close_segment()
        z = self._segment()
        info = zipfile.ZipInfo(f"files/{sha}", date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_STORED
        with opener() as src, z.open(info, "w", force_zip64=True) as dst:
            for block in iter(lambda: src.read(CHUNK), b""):
                dst.write(block)
                self.seg_bytes += len(block)
        self.stored.add(sha)
        self.mime[sha] = mime
        self.n_files += 1
        if self.seg_bytes >= self.segment_limit:
            self._close_segment()
        return sha

    def add_file_name(self, line: dict, source_sha256: str | None = None) -> None:
        line = dict(line, run_id=self.run_id)
        error = self._device_error(line.get("device_id"))
        if error:
            self.n_rejected += 1
            self.rejected_fh.write(canon({"file": "files.jsonl", "line_number": self.n_names + 1, "line": canon(line),
                                          "reason": error}) + "\n")
            self.log("warning", f"rejected files.jsonl line for {line.get('sha256')}: {error}")
            return
        if self.schemas:
            errors = self.schemas.errors("files-line.schema.json", line)
            if errors:
                self.log("warning", f"files.jsonl line for {line.get('sha256')} invalid: {'; '.join(errors)[:300]}")
                return
        self.names_fh.write(canon(line) + "\n")
        self.n_names += 1

    # ------------------------------------------------------------------ records
    def add_record(self, rec: dict, extra_provenance: dict | None = None, source_sha256: str | None = None) -> None:
        """Add host fields, optionally validate, write. With workers > 0 this happens in batches in worker processes;
        results are committed in submission order, so the package is the same as with workers = 0."""
        item = (rec, extra_provenance, source_sha256 or self.default_source)
        if self.pool is None:
            self._commit_prepared(_prepare(item, self._ctx, self.schemas))
            return
        self._buffer.append(item)
        if len(self._buffer) >= WORKER_BATCH:
            self._pending.append(self.pool.apply_async(_prepare_batch, (self._buffer,)))
            self._buffer = []
            while len(self._pending) > 2 * self.workers or (self._pending and self._pending[0].ready()):
                for prepared in self._pending.pop(0).get():
                    self._commit_prepared(prepared)

    def _drain(self) -> None:
        if self.pool is None:
            return
        if self._buffer:
            self._pending.append(self.pool.apply_async(_prepare_batch, (self._buffer,)))
            self._buffer = []
        while self._pending:
            for prepared in self._pending.pop(0).get():
                self._commit_prepared(prepared)
        self.pool.close()
        self.pool.join()
        self.pool = None

    def _commit_prepared(self, p: dict) -> None:
        if p["errors"]:
            self._reject(p["line"], p["locator"], p["errors"])
            return
        error = self._device_error(p["device_id"])
        if error:
            self._reject(p["line"], p["locator"], error)
            return
        missing = [sha for sha in p["files"] if sha not in self.stored]
        if missing:
            self._reject(p["line"], p["locator"], f"files not stored in this run: {', '.join(missing)}")
            return
        if self.rec_fh is None or self.rec_in_part >= RECORDS_PER_ENTRY:
            if self.rec_fh:
                self.rec_fh.close()
            self.rec_parts.append(self.tmp / f"records-{len(self.rec_parts):03d}.jsonl")
            self.rec_fh = open(self.rec_parts[-1], "w", encoding="utf-8")
            self.rec_in_part = 0
        self.rec_fh.write(p["line"] + "\n")
        self.rec_in_part += 1
        self.n_records += 1
        if self.db is not None:
            self.rows.append((p["record_id"], p["type"], self.run_id, self._device_of(p["device_id"]), p["ts_utc"],
                              self.rec_parts[-1].name, self.rec_in_part))
            if len(self.rows) >= INDEX_BATCH:
                self._flush()

    def _reject(self, line: str, locator: str, reason: str) -> None:
        self.n_rejected += 1
        self.rejected_fh.write(canon({"file": "records.jsonl", "line_number": self.n_records + self.n_rejected,
                                      "line": line, "reason": reason}) + "\n")
        self.log("warning", f"rejected {locator}: {reason[:300]}")

    def log(self, level: str, msg: str, progress: float | None = None) -> None:
        self.log_fh.write(canon({"ts_utc": utc_now(), "level": level, "msg": msg, "progress": progress}) + "\n")

    # ------------------------------------------------------------------ commit
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            if self.pool is not None:
                self.pool.terminate()
            self._close_segment()
            if self.db is not None:
                self.db.close()
        return False

    def commit(self) -> dict:
        ids = {d["device_id"] for d in self.devices}
        for d in self.devices:   # spec 3: a parent is another device of the package (here: of this run)
            parent = d.get("parent_device_id")
            if parent is not None and (parent == d["device_id"] or parent not in ids):
                raise ValueError(f"parent_device_id {parent!r} of {d['device_id']!r} is not another device of the run")
        self._drain()
        self._flush()
        if self.rec_fh:
            self.rec_fh.close()
        for fh in (self.names_fh, self.rejected_fh):
            fh.close()
        self.log("info", f"{self.n_records} records, {self.n_files} files, {self.n_rejected} rejected", 1)
        criteria = self.selection.criteria() if self.selection is not None else None
        for line in (self.selection.report() if self.selection is not None else ()):
            self.log("warning" if line.startswith("WARNING") else "info", line)
        self.log_fh.close()
        entry = {"run_id": self.run_id, "kind": "import", "plugin": self.plugin, "tool": self.tool, "host": self.host,
                 "started_utc": self.started, "finished_utc": utc_now(), "operator": self.operator,
                 "devices": self.devices,
                 "inputs": self.inputs,
                 **({"selection": criteria} if criteria else {}),
                 "counts": {"records": self.n_records, "files": self.n_files, "rejected": self.n_rejected},
                 "prev_hash": None}
        # Records and metadata go into the last segment; every segment gets run.json (spec 4).
        z = self._segment()
        records_segment = self.segments[-1]
        for part in self.rec_parts:
            z.write(part, part.name if len(self.rec_parts) > 1 else "records.jsonl", zipfile.ZIP_DEFLATED)
        for name in ("files.jsonl", "rejected.jsonl", "log.jsonl"):
            p = self.tmp / name
            if p.stat().st_size or name == "log.jsonl":
                z.write(p, name, zipfile.ZIP_DEFLATED)
        self._close_segment()
        run_json = canon(entry)
        containers = []
        for name in self.segments:
            partial = self.out / (name + ".partial")
            with zipfile.ZipFile(partial, "a", allowZip64=True) as za:
                za.writestr("run.json", run_json, zipfile.ZIP_DEFLATED)
            os.replace(partial, self.out / name)
            containers.append({"name": name, "size": (self.out / name).stat().st_size,
                               "sha256": sha256_file(self.out / name)})
        entry["containers"] = containers
        entry["entry_hash"] = sha256_canon(entry)
        if self.db is not None:
            self._index_finish(entry, records_segment)
        manifest = {"format": "arca", "format_version": "0.1", "package_id": self.package_id, "title": self.title,
                    "created_utc": self.started, "origin": None, "runs": [entry], "signatures": []}
        for p in self.tmp.iterdir():
            p.unlink()
        self.tmp.rmdir()
        (self.out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                                encoding="utf-8")
        return manifest

    def _index_finish(self, entry: dict, records_segment: str) -> None:
        db = self.db
        db.execute("INSERT INTO run VALUES (?,?)", (self.run_id, entry["entry_hash"]))
        # records of this run all sit in the last segment; a single part is named records.jsonl (spec 4)
        if len(self.rec_parts) == 1:
            db.execute("UPDATE record SET segment = ?, entry = 'records.jsonl'", (records_segment,))
        else:
            db.execute("UPDATE record SET segment = ?", (records_segment,))
        rows = []
        for seg in self.segments:   # location of every stored file for one seek and one read (spec 4 rule 4)
            with zipfile.ZipFile(self.out / seg) as z:
                for info in z.infolist():
                    if info.filename.startswith("files/"):
                        sha = info.filename[6:]
                        rows.append((sha, info.file_size, self.mime.get(sha), seg, info.header_offset,
                                     info.compress_size, info.compress_type))
                    if len(rows) >= INDEX_BATCH:
                        db.executemany("INSERT INTO file VALUES (?,?,?,?,?,?,?)", rows)
                        rows = []
        db.executemany("INSERT INTO file VALUES (?,?,?,?,?,?,?)", rows)
        db.executescript(self._index_ddl)
        bad = db.execute("PRAGMA foreign_key_check").fetchmany(5)
        if bad:
            raise RuntimeError(f"index.sqlite foreign key violations, e.g. {bad}")
        db.commit()
        db.close()

# SPDX-License-Identifier: Apache-2.0
"""Magnet AXIOM case or portable case -> ARCA v0.1 package.

Usage: arca-import-axiom <case folder | Case Files folder | Case.mfdb> <out.arca> --schemas <arca-spec>/schemas/0.1
                         [--validate] [--workers N] [--temp-dir DIR] [--allow-unknown-schema]
                         [--title TEXT] [--operator NAME] [--device-id ID] [--device-label TEXT] [--evidence-ref REF]
                         [--types TYPE,TYPE] [--app NAME] [--artifact NAME] [--app-aliases FILE]

Reading: arca_tools.importers.axiom.reader (Case.mfdb and the .attachments files with their -wal files applied;
--temp-dir reads from a copy that is deleted afterwards). Checked case schema: 5.22 (AXIOM 10.6.0.51501); another
schema version is refused unless --allow-unknown-schema is given. Mapping: arca_tools.importers.axiom.mapping.

Inputs: Case.mfdb with its SHA-256 (the source of every record id). The other files of the case are read but not
hashed.

Devices (spec section 3): one device per evidence item (source_evidence), device_id dev-01, dev-02, ... in table
order, label = evidence number, x-axiom.evidence_location and x-axiom.source_evidence_id. A hit belongs to the device
whose root source holds all of its locations; a hit without locations, or with locations under several or unlisted
root sources, goes to an extra device `unassigned` (logged). Every record and files.jsonl line carries its device_id.
--device-id, --device-label and --evidence-ref apply to a case with exactly one evidence item.

Files: the content of an attachment is stored byte-identical (joined segments) once a record that refers to it is
taken, with one files.jsonl line: name from the hit's file name field (content types FileName, AttachmentName) for its
main file (role self, else the first attachment), else the base name of the source path where the hit's location is a whole file ("n/a"), else
hit-<hit id>-<field> with x-axiom.name_constructed = true; original_path = that source path or the hit's FilePath
field; mime = the MIME type AXIOM stored for the attachment.

Selection (arca_tools.selection, type AND (app OR artifact)): every record is decided once, after
importers.common.checked(); only the files of records taken are stored.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path, PureWindowsPath

from arca_tools import selection
from arca_tools.importers.axiom.mapping import PLUGIN, Mapper, slug, value_of
from arca_tools.importers.axiom.reader import AxiomCase, SegmentStream, list_value
from arca_tools.importers.common import checked
from arca_tools.writer import PackageWriter, sha256_file

HOST = {"name": "axiom-importer (standalone host)", "version": "0.1.0"}
PENDING = "pending:"
UNASSIGNED = "unassigned"


def import_axiom(case_path: Path, out: Path, schemas: Path, validate: bool = False, title: str | None = None,
                 operator: str | None = None, device_id: str | None = None, device_label: str | None = None,
                 evidence_ref: str | None = None, workers: int = 0, temp_dir: Path | None = None,
                 allow_unknown_schema: bool = False, progress=print,
                 sel: selection.Selection | None = None) -> dict:
    t0 = time.time()
    sel = sel or selection.Selection()
    with AxiomCase(case_path, temp_dir, allow_unknown_schema) as case:
        db_path = case.db_path
        inputs = [{"name": db_path.name, "size": db_path.stat().st_size, "sha256": sha256_file(db_path),
                   "md5": None, "sha1": None}]
        devices, root_dev = [], {}
        for i, ev in enumerate(case.evidence, 1):
            dev = {"device_id": f"dev-{i:02d}", "label": ev["number"], "identifiers": None,
                   "x-axiom.evidence_location": ev["location"], "x-axiom.source_evidence_id": ev["source_evidence_id"]}
            devices.append(dev)
            root_dev[ev["source_id"]] = dev["device_id"]
        if device_id or device_label or evidence_ref:
            if len(devices) != 1:
                raise RuntimeError("--device-id, --device-label and --evidence-ref need a case with one evidence item")
            old = devices[0]["device_id"]
            devices[0].update({k: v for k, v in (("device_id", device_id), ("label", device_label),
                                                 ("evidence_ref", evidence_ref)) if v})
            root_dev = {r: devices[0]["device_id"] if d == old else d for r, d in root_dev.items()}
        counts: dict[str, int] = {}
        demoted: dict[str, int] = {}
        unassigned = 0
        with PackageWriter(out, schemas, title=title or f"AXIOM import {case.case.get('name') or db_path.parent.name}",
                           plugin=PLUGIN, tool=case.tool, host=HOST, inputs=inputs, devices=devices,
                           operator=operator, validate=validate, workers=workers, selection=sel) as w:
            w.log("info", f"AXIOM {case.tool.get('version')}, case schema {case.schema[0]}.{case.schema[1]}, "
                          f"{len(case.att)} attachments file(s)")
            if temp_dir is not None:
                w.log("info", "read from a temporary copy of the case files")
            mapper = Mapper(lambda fid: case.attachment(fid)[0], case.fields_of)
            stored: dict[int, str] = {}

            def store(hit, fr, role, dev, main_file) -> str:
                if fr.id in stored:
                    return stored[fr.id]
                state, info = case.attachment(fr.id)
                if state != "ok":   # cannot happen: the mapper only references attachments with content
                    raise RuntimeError(f"attachment {fr.id} of hit {hit.id}: {state}")
                db, segs, size = info
                sha = w.add_file(lambda: SegmentStream(db, segs), size)
                stored[fr.id] = sha
                w.add_file_name(file_line(hit, fr, role, sha, size, dev, main_file))
                return sha

            last = time.time()
            for hit, art in case.hits():
                roots = {loc["root_source_id"] for loc in hit.locations}
                devs = {root_dev.get(r) for r in roots}
                if len(devs) == 1 and None not in devs:
                    dev = devs.pop()
                else:
                    dev = UNASSIGNED
                    if unassigned == 0:
                        w.add_device({"device_id": UNASSIGNED, "label": UNASSIGNED, "identifiers": None})
                        w.log("warning", "hits without a single evidence item go to the extra device 'unassigned' "
                                         "(spec section 3)")
                    unassigned += 1
                rec, atts = mapper.record(hit)
                rec = checked(rec, demoted)
                if rec["type"] == "other" and rec["attrs"].get("x-arca-tools.not_mapped_because") == \
                        "media without file":
                    demoted["media without file"] = demoted.get("media without file", 0) + 1
                rec["device_id"] = dev
                if not sel.matches(rec):
                    continue
                shas, main = {}, next((fr.id for fr, role in atts if role == "self"), None)
                if main is None:
                    main = next((fr.id for fr, role in atts if role == "attachment"), None)
                for fr, role in atts:
                    shas[f"{PENDING}{fr.id}"] = store(hit, fr, role, dev, fr.id == main)
                seen, files = set(), []
                for f in rec["files"]:
                    sha = shas.get(f["sha256"], f["sha256"])
                    if (sha, f["role"]) not in seen:
                        seen.add((sha, f["role"]))
                        files.append(dict(f, sha256=sha))
                rec["files"] = files
                w.add_record(rec, {"x-axiom.artifact": art.name, "x-axiom.artifact_group": art.group})
                counts[rec["type"]] = counts.get(rec["type"], 0) + 1
                if time.time() - last > 10:
                    last = time.time()
                    progress(f"{w.n_records} records, {w.n_files} files, {w.n_rejected} rejected")
            for reason, n in sorted(demoted.items()):
                w.log("warning", f"{n} record(s) kept as other: {reason}")
            for reason, n in sorted(mapper.missing.items()):
                w.log("info", f"{n} missing file(s) listed, reason {reason}")
            if unassigned:
                w.log("warning", f"{unassigned} record(s) on the device 'unassigned'")
        return {"tool": case.tool, "case_schema": f"{case.schema[0]}.{case.schema[1]}", "devices": len(devices),
                "records": w.n_records, "rejected": w.n_rejected, "files_stored": w.n_files, "mapped_by_type": counts,
                "kept_as_other": demoted, "missing_files": mapper.missing, "unassigned": unassigned,
                "selection": sel.report(), "total_s": round(time.time() - t0, 1)}


def file_line(hit, fr, role, sha, size, dev, first_file) -> dict:
    """files.jsonl line of one stored attachment (see module docstring)."""
    whole = next((loc for loc in hit.locations if loc["location_value"] == "n/a" and loc["source_path"]), None)
    name = None
    if first_file:
        names = list_value(value_of(hit.by_type("FileName", "AttachmentName")))
        name = names[0] if names else None
        if name is None and whole is not None:
            name = PureWindowsPath(whole["source_path"]).name or None
    original = None
    if first_file:
        original = whole["source_path"] if whole is not None else (list_value(value_of(hit.by_type("FilePath")))
                                                                     or [None])[0]
    line = {"device_id": dev, "sha256": sha, "size": size, "name": name or f"hit-{hit.id}-{slug(fr.field.name)}",
            "original_path": original, "mime": fr.value if isinstance(fr.value, str) and fr.value.strip() else None,
            "locator": f"attachments;hit_fragment_id={fr.id}", "x-axiom.hit_id": hit.id,
            "x-axiom.field": fr.field.name}
    if name is None:
        line["x-axiom.name_constructed"] = True
    return line


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Magnet AXIOM case or portable case -> ARCA v0.1 package")
    ap.add_argument("case", type=Path, help="case folder, portable case folder, its 'Case Files' folder or Case.mfdb")
    ap.add_argument("out", type=Path)
    ap.add_argument("--schemas", type=Path, required=True, help="<arca-spec>/schemas/0.1")
    ap.add_argument("--validate", action="store_true",
                    help="validate every record against the JSON Schemas at commit (optional, spec 9)")
    ap.add_argument("--workers", type=int, default=None,
                    help="worker processes; default: CPUs minus one with --validate, else 0")
    ap.add_argument("--temp-dir", type=Path, help="read from a copy of the case files in this folder (deleted after)")
    ap.add_argument("--allow-unknown-schema", action="store_true", help="read a case schema version not checked")
    ap.add_argument("--title")
    ap.add_argument("--operator")
    ap.add_argument("--device-id")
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
        stats = import_axiom(a.case, a.out, a.schemas, a.validate, a.title, a.operator, a.device_id, a.device_label,
                             a.evidence_ref, a.workers if a.workers is not None else
                             (max(0, (os.cpu_count() or 1) - 1) if a.validate else 0), a.temp_dir,
                             a.allow_unknown_schema, sel=sel)
    except (FileNotFoundError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(stats, indent=2))
    for line in sel.report():
        print(line, file=sys.stderr)
    return 1 if sel.not_found() else 0


if __name__ == "__main__":
    sys.exit(main())

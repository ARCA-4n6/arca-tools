# arca-tools

Tools for [ARCA](https://github.com/arca-4n6/arca-spec) packages (Artifact Records and Case Archive):
a streaming package writer, importers that turn tool output into ARCA, and exporters that turn ARCA into other
formats. ARCA always sits in the middle: for example Cellebrite UFDR → ARCA → LAVA (the output format of the
LEAPPs). The specification, the JSON Schemas and the reference validator live in arca-spec; this repository only
uses them. All test data is synthetic.

| Part | What it does |
| --- | --- |
| `arca_tools/writer.py` | Streaming ARCA package writer, usable by any importer. Adds host fields, optionally validates against the JSON Schemas, writes ZIP64 segments, the optional position index `index.sqlite` and the manifest (with the device in the run entry). Optional validation can run in worker processes. |
| `arca_tools/canon.py` | RFC 8785 canonical JSON with a fast path. Falls back to the reference implementation of arca-spec wherever plain `json.dumps` could differ. |
| `arca_tools/importers/ufdr/reader.py` | Streaming, read-only UFDR reader: tagged files, decoded models from `report.xml`, device info from `DbData/database.db`. Memory stays flat, even for chats with millions of messages. |
| `arca_tools/importers/ufdr/pgdump.py` | Reader for pg_dump custom-format archives, standard library only (from `sauce.py` in kalink0/useful_scripts, CC0). Means no `pg_restore` is needed on airgapped systems. |
| `arca_tools/importers/ufdr/mapping.py` | UFED models → ARCA records. Works only on generic model dicts, so a future database reader can replace the XML reader without changing the mapping. |
| `arca_tools/importers/ufdr/importer.py` | CLI: UFDR → ARCA package. |
| `arca_tools/importers/lava/mapping.py` | LAVA rows → ARCA records: conversation views → `message`, a documented table for calls, contacts, web history, app usage and locations, everything else → `other`. |
| `arca_tools/importers/lava/importer.py` | CLI: LAVA folder (output of iLEAPP, ALEAPP and the other LEAPPs) → ARCA package. |
| `arca_tools/importers/common.py` | Minimum rules shared by the importers (see Mapping). |
| `arca_tools/exporters/lava.py` | CLI: ARCA package → LAVA folder (`_lava_artifacts.db`, `_lava_data.lava`, `media/`). |
| `tools/make_synthetic_ufdr.py` | Writes synthetic UFDR files for tests and load measurements. |
| `tools/make_synthetic_lava.py` | Writes a synthetic LAVA folder with the forms seen in real ALEAPP output. |
| `tests/` | End-to-end tests (pytest). |

## Use

Requires Python 3.11+ and a checkout of `arca-spec`. arca-spec provides the schemas and `arca_validate`,
and with it `jsonschema`, pinned in its `requirements.txt`. Nothing else is needed, and nothing is loaded from
the network.

```
python -m venv .venv && . .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r <arca-spec>/requirements.txt <arca-spec>
pip install -e . -r requirements-dev.txt
arca-import-ufdr case.ufdr case.arca --schemas <arca-spec>/schemas/0.1 [--validate] [--no-index] [--workers N]
                 [--files all|referenced]
arca-import-lava <LAVA folder> case.arca --schemas <arca-spec>/schemas/0.1 [--validate] [--no-index]
                 [--files all|referenced] [--device-label TEXT] [--evidence-ref REF]
arca-validate --full --schemas <arca-spec>/schemas case.arca
arca-export-lava case.arca case_lava [--operator NAME] [--journal-writer WRITER_ID] [--types ...]
ARCA_SPEC=<arca-spec> python -m pytest
```

Schema validation at commit is optional (spec 8.5) and off by default; `--validate` turns it on. Conformance is
checked separately with `arca-validate`, for example before a package is handed over. `--workers` defaults to the
number of CPUs minus one with `--validate` and to 0 without it: without validation, handing records to worker
processes costs more than it saves. The position index `index.sqlite` (spec 5.1) is written by default and can
be left out with `--no-index`; the LAVA exporter does not need it.

A UFDR is one device, even if it holds several extractions (e.g. logical, file system, SIM). The device comes from
the UFDR itself; the person running the import does not need to know anything about it. Its identifiers are all
Device Info entries as stored; a memory card that brings none simply has no identifiers. The evidence number of
`<caseInformation>` (field "Evidence number") becomes `evidence_ref`, and all case fields are kept as
`x-ufed.case.<name>`; `--evidence-ref` only overrides. Every record keeps the extraction it came from as
`x-ufed.extraction_id`. The LAVA export shows the device in the column `Device`. The writer itself accepts several
devices per run (arca-spec section 3) for sources where one input holds several devices.

Every LAVA export writes an export receipt (arca-spec section 7) into the output folder:
`arca-export-receipt.json` with the exported counts, the runs, devices, exhibit numbers and input hashes they come
from, operator, time and the SHA-256 of every output file, plus `arca-export-records.txt` with the exported record
ids. `--journal-writer WRITER_ID` also appends the receipt as an `export.done` event to the package journal, the
only part of a package that may change after creation. A case management system can read the receipt as it is.

## Sources checked for the UFDR format (2026-12-21)

- UFEDLib, github.com/SEilers/UFEDLib, commit df2b125: `report.xml` structure, namespace, model and field
  names, and from reportVersion 8.5 the database `DbData/database.db` (pg_dump custom format),
  `DbData/database.json` → `DeviceId`, table `"device_<DeviceId>"."DeviceInfoEntries"`.
- IPED, github.com/sepinf-inc/IPED, `UfedXmlReader.java` and the test file `ufed-model-chat.xml`: `taggedFiles`,
  `Local Path`, `file_id` on attachments, `attachment_extracted_path`, model attributes, timestamp values.
- `sauce.py` (github.com/kalink0/useful_scripts, cellebrite/) and crush-forensics (github.com/kalink0/crush-forensics) `crush/core/ufdr.py`: pg_dump reader,
  database tables are plural (`InstantMessages`, `Contacts`, ...), model tables carry `DecodingConfidence`,
  `ModelLabels` and `SourceExtraction`, the file system tree is in the `Nodes` table.
- Decoded models are in both `report.xml` and the database (examiner information, 2026-12-21). Whether
  `report.xml` will stay is not known.

Assumptions in the synthetic generator: the wrapper elements `<accessInfo>`, `<metadata section="File">` and
`<sourceExtractions>`, value enumerations such as `Direction`, and stored versus deflated ZIP entries. The
importer does not depend on the wrapper elements; it finds `<timestamp>` and `<item>` anywhere below a `<file>`.

## LAVA import

A LAVA folder is the output of one LEAPP run over one input, so it is one device; the LEAPP writes no device
identifiers into LAVA. `_lava_artifacts.db` is opened read-only (`mode=ro&immutable=1`), and the folder is refused
if a non-empty `-wal` file lies next to it. Rows are streamed table by table; media are stored byte-identical. The
rules are in the docstring of `src/arca_tools/importers/lava/mapping.py`. In short:

- Artifacts with a conversation view → `message`. The time of the view gets the role `message`. Direction: the
  view's sent value → outgoing, `Incoming`/`Received` → incoming, everything else (empty, `0`, `3`, ...) → unknown;
  the stored value is kept as `x-lava.direction`.
- SMS/MMS (ALEAPP `smsmms.py`): MMS part rows are merged into one message only if `MSG ID` and every message column
  are equal (in the combined table only `Message Type` MMS); text parts are joined in row order. A `Body` that is
  the stored path of a missing attachment becomes a missing file, not text. Draft, Outbox and Failed are outgoing
  with status draft, pending and failed. SMS, MMS and the combined table hold the same messages; each is kept.
- Google Messages: one record per part row (no message id); an attachment part names a file it does not deliver,
  which becomes a missing file. A media reference whose file is not in the LAVA folder is a missing file too.
- Calls (`get_calllog`, call type from the Android call log type), contacts, Chromium and Firefox web history,
  usage stats (`app_usage`) and three location artifacts have their own mapping; everything else → `other`.
- Every `datetime` column is a time (role `x-lava.<column>` unless the mapping names one). A value the LEAPP could
  not parse stays text (`x-lava.text`, no UTC); `date` columns are not turned into midnight UTC.
- Every row is kept complete in `raw`.

## Sources checked for the LAVA format (2026-12-24)

- ALEAPP commit e3943c8: `scripts/lavafuncs.py` (column types, `datetime` as Unix seconds UTC or unparsed text,
  `date` as `YYYY-MM-DD`, media references), `smsmms.py` (one row per MMS part, `MSG ID` = `pdu._id`, stored path in
  `Body` for a missing attachment, Draft/Outbox/Failed), `googleMessages.py` (one row per part, no message id).
- Real output of ALEAPP 2026.5.2-dev, LAVA schema version 2: table and column names, value lists of the mapped
  columns, direction values per conversation view, MMS part rows adjacent and equal in all message columns, Google
  Messages attachment parts. The ALEAPP source of version 2026.5.2-dev itself was not checked.
- Android SDK documentation: `CallLog.Calls.TYPE` and `UsageEvents.Event` constants.

## Mapping

Shared by both importers (`src/arca_tools/importers/common.py`), following arca-spec section 5.2:

- Incomplete items keep their type: a message without text, a call without time or number, a contact without name
  and a location without time stay `message`, `call`, `contact` and `location`; `arca-validate` reports them as
  `record.incomplete`. Only where a type's schema requires the missing part (`web_visit`, `app_usage`, `event` and
  `log_entry` need a time; an `app_usage` summary needs a duration or launch count) is the item kept as `other`, with
  `x-arca-tools.intended_type` and `x-arca-tools.not_mapped_because`. A location without coordinates is `other`.
- Files that the source names but does not deliver go into `missing_files[]` with role, reason (`not_in_source`,
  `remote_only`, `unknown`) and what the source states (name, path, URL, MIME type, size). Nothing is invented and
  no URL is fetched. The LAVA export shows them in the column `Missing Files`.

The UFDR rules and their reasons are in the docstring of `src/arca_tools/importers/ufdr/mapping.py`. In short:

- Messages: `TimeStamp` gets the role `message`, because the model does not say whether it is the sent or
  received time. Direction comes from `IsPhoneOwner` of the `From` party, or `FromIsOwner`, otherwise `unknown`.
  Deleted comes from `deleted_state`. Attachments link to the tagged file through `file_id`.
- Calls and locations: `TimeStamp` gets the role `x-ufed.timestamp`, not `start` or `recorded`, because the
  sources checked do not document its meaning. The call status comes from the field `Status` (Missed, Rejected,
  Established → answered; Voicemail and other values stay in `x-ufed.call_status`).
- Chats become one `other` record each (participants, times); their messages become `message` records.
- Every model is kept complete in `raw`. Values as stored are kept as `x-ufed.*`.
- Tagged files are stored byte-identical under their SHA-256, with original path, file system times, deleted
  flag and MD5 as reported.
- Tagged files whose UFED class (metadata item `Tags`) is Image, Video, Audio or Document get a `media` record:
  capture time, dimensions, camera and location as read by UFED, every other metadata item as `x-ufed.meta.*`.
  Other files (databases, applications, text, ...) get no record.

Checked on a real UFDR (reportVersion 8.5, 2026-12-24): element order below `<project>` (no `Device Info`
metadata section; the device info comes from `DbData/database.db`), `caseInformation` field names, `extractionId`
on models and files, value lists of the mapped fields, the file class in `Tags`. `DbData/database.db` holds the
same models with the same ids and counts, and more (file system tree, OCR, document text, tables for examiner tags,
translations and transcripts); it is not read for models yet.

## LAVA export

LAVA structure is taken from ALEAPP `scripts/lavafuncs.py` / `ilapfuncs.py` (commit 760b7a2). There is one
artifact per record type (message, call, contact, location, web_visit, app_usage), messages split by service (or
by source artifact without a service), with a conversation view; `other` and the remaining types get one artifact
per source artifact. Every row carries the tool, the locator, the ARCA record id and a Media column with the files
of its record. Booleans are written as `True`/`False`, the way lavafuncs stores them. Media go under
`media/<sha1><ext>`, with `_lava_media_items` and `_lava_media_references` filled in.

Checked: the export can be read by the LAVA → ARCA example of arca-spec, which produces a valid package again,
and the attachments stay byte-identical. On real ALEAPP output (2026.5.2-dev), LAVA → ARCA → LAVA keeps every row
(found again by its locator), message text, message time and attachment hashes. Not checked: how the LAVA
application itself shows the output.

## Performance notes (synthetic, 4 vCPU container, 15 GB RAM, SSD, 2026-12-21)

Test file: 251 MB UFDR, 638 MB `report.xml`, 275,200 records (200k messages, 20k calls, 5k contacts,
50k locations, 200 chats), 70,000 files (20k images, 50k files of 4 KB).

Measured:

| Step | Time | Per record | Peak memory |
| --- | --- | --- | --- |
| Import, default (no validation, position index, main process) | 115 s | 0.42 ms | ~210 MB |
| Import, no validation, 3 workers | 131 s | 0.48 ms | |
| Import, no validation, no index, 3 workers | 140 s | 0.51 ms | ~180 MB |
| Import with `--validate`, 3 workers | 145 s | 0.53 ms | ~230 MB |
| Export to LAVA (one pass over the containers, incl. 20k media) | 29 s | 0.11 ms | ~95 MB |
| `arca-validate` quick / `--full` (streaming) | 227 s / 224 s | 0.82 ms | 135 / 183 MB |

Package size: 403 MB with index, 297 MB without (UFDR: 251 MB). `records.jsonl` is 958 MB uncompressed and
65 MB deflated (~240 B per record); `index.sqlite` is 106 MB (~390 B per record, including the file table).

Extrapolation (estimated, linear, same hardware, one import process per device; real records are bigger than
the synthetic ones):

| | Base: 10M records / 5M files / 250 GB | Reserve: 40M / 20M / 1 TB |
| --- | --- | --- |
| Import, CPU part (0.42 ms per record), one process | ~70 min | ~4.7 h |
| Same, devices imported in parallel on 4 cores (5 or 10 devices) | ~20–25 min | ~1.3–1.5 h |
| File I/O (hash and copy, two reads, one write) | ~25–45 min, disk-bound | ~1.5–3 h |
| SHA-256 of the input | ~10 min | ~35 min |
| Container size for records (deflated) | ~2.4 GB | ~10 GB |
| `index.sqlite` (optional) | ~4 GB | ~16 GB |
| `arca-validate` (one process) | ~2.3 h, ~1 GB RAM | ~9 h, ~3–4 GB RAM |
| Export to LAVA | ~20 min | ~75 min |

Where the time goes (import, main process): reading `report.xml` ~30 s, mapping ~45 s, canonical JSON ~10 s,
deflate ~10 s, file copy and commit the rest. Validation (`jsonschema`, ~0.65 ms per record) is no longer on the
import path. The validator is the slowest step now; it runs in one process and could be split per container
entry.

# arca-tools

Tools for [ARCA](https://github.com/arca-4n6/arca-spec) packages (Artifact Records and Case Archive):
a streaming package writer, importers that turn tool output into ARCA, and exporters that turn ARCA into other
formats. ARCA always sits in the middle: for example Cellebrite UFDR → ARCA → LAVA (the output format of the
LEAPPs). The specification, the JSON Schemas and the reference validator live in arca-spec; this repository only
uses them. All test data is synthetic.

| Part | What it does |
| --- | --- |
| `arca_tools/writer.py` | Streaming ARCA package writer, usable by any importer. Adds host fields, optionally validates against the JSON Schemas, writes ZIP64 segments and the manifest (with the device in the run entry). Optional validation can run in worker processes. |
| `arca_tools/canon.py` | RFC 8785 canonical JSON with a fast path. Falls back to the reference implementation of arca-spec wherever plain `json.dumps` could differ. |
| `arca_tools/importers/ufdr/reader.py` | Streaming, read-only UFDR reader for `report.xml` (older UFDRs): tagged files, decoded models, device info. Memory stays flat, even for chats with millions of messages. |
| `arca_tools/importers/ufdr/dbreader.py` | Read-only UFDR reader for `DbData/database.db` (newer UFDRs): the same events and model dicts as `reader.py`, with the code tables of the database. |
| `arca_tools/importers/ufdr/pgdump.py` | Reader for pg_dump custom-format archives, standard library only (from `sauce.py` in kalink0/useful_scripts, CC0). Means no `pg_restore` is needed on airgapped systems. |
| `arca_tools/importers/ufdr/mapping.py` | UFED models → ARCA records, the same for both readers. |
| `arca_tools/importers/ufdr/importer.py` | CLI: UFDR → ARCA package. |
| `arca_tools/importers/lava/mapping.py` | LAVA rows → ARCA records: conversation views → `message`, a documented table for calls, contacts, web history, app usage and locations, everything else → `other`. |
| `arca_tools/importers/lava/importer.py` | CLI: LAVA folder (output of iLEAPP, ALEAPP and the other LEAPPs) → ARCA package. |
| `arca_tools/importers/axiom/reader.py` | Read-only reader for a Magnet AXIOM case or portable case: `Case.mfdb` and the `.attachments` files, with their `-wal` files applied. |
| `arca_tools/importers/axiom/mapping.py` | AXIOM hits → ARCA records, by the language-free field content types. |
| `arca_tools/importers/axiom/importer.py` | CLI: AXIOM case → ARCA package. |
| `arca_tools/importers/common.py` | Minimum rules shared by the importers (see Mapping). |
| `arca_tools/exporters/lava.py` | CLI: ARCA package → LAVA folder (`_lava_artifacts.db`, `_lava_data.lava`, `media/`). |
| `arca_tools/exporters/ufdr.py` | CLI: ARCA package → UFDR container for programs that read Cellebrite UFDR reports. Marked as converted. |
| `tools/make_synthetic_ufdr.py` | Writes synthetic UFDR files for tests and load measurements, with the same content in `report.xml` and `database.db`. |
| `tools/pgdump_writer.py` | Minimal pg_dump custom-format writer for the synthetic UFDRs (tests need no PostgreSQL). |
| `tools/make_synthetic_lava.py` | Writes a synthetic LAVA folder with the forms seen in real ALEAPP output. |
| `tools/make_synthetic_axiom.py` | Writes a synthetic AXIOM case (`-wal` rows, two devices, segmented and incomplete attachments). |
| `tests/` | End-to-end tests (pytest). |

## Use

Requires Python 3.11+ and a checkout of `arca-spec`. arca-spec provides the schemas and `arca_validate`,
and with it `jsonschema`, pinned in its `requirements.txt`. Nothing else is needed, and nothing is loaded from
the network.

```
python -m venv .venv && . .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r <arca-spec>/requirements.txt <arca-spec>
pip install -e . -r requirements-dev.txt
arca-import-ufdr case.ufdr case.arca --schemas <arca-spec>/schemas/0.1 [--validate] [--workers N]
                 [--files all|referenced] [--source auto|db|xml] [--temp-dir DIR] [selection]
arca-import-lava <LAVA folder> case.arca --schemas <arca-spec>/schemas/0.1 [--validate]
                 [--files all|referenced] [--device-label TEXT] [--evidence-ref REF] [selection]
arca-import-axiom <case folder | portable case folder | Case.mfdb> case.arca --schemas <arca-spec>/schemas/0.1
                 [--validate] [--temp-dir DIR] [--allow-unknown-schema] [--evidence-ref REF] [selection]
arca-validate --full --schemas <arca-spec>/schemas case.arca
arca-list case.arca [selection]
arca-export-lava case.arca case_lava [--operator NAME] [--target-description TEXT] [--no-media] [selection]
arca-export-ufdr case.arca case_ufdr [--name NAME] [--files all|referenced|none] [--operator NAME] [selection]
    selection: [--types TYPE,TYPE] [--app NAME]... [--artifact NAME]... [--app-aliases FILE]
ARCA_SPEC=<arca-spec> python -m pytest
```

Schema validation while writing is optional (arca-spec section 9) and off by default; `--validate` turns it on. Conformance is
checked separately with `arca-validate`, for example before a package is handed over. `--workers` defaults to the
number of CPUs minus one with `--validate` and to 0 without it: without validation, handing records to worker
processes costs more than it saves. No index is written; readers find records and files from the manifest and
the containers alone.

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
ids. The package itself is not touched. A case management system can read the receipt as it is.

## Selecting by type and app

All importers and exporters take the same options and use one module for them (`src/arca_tools/selection.py`):

| Option | Meaning |
| --- | --- |
| `--types message,call` | record types |
| `--app NAME` | app by display name, package id or short name; repeatable |
| `--artifact NAME` | the source tool's artifact name, e.g. `SMS Messages`; repeatable |
| `--app-aliases FILE` | TOML file instead of the shipped `app_aliases.toml` |

They combine as type AND (app OR artifact). Without them everything is taken, as before. Example: only the messages
of Facebook Messenger, for a tool that should see nothing else.

```
arca-list case.arca --types message                       # what can be selected: type, app names, artifact, count
arca-export-lava case.arca messenger_lava --types message --app messenger
```

**Recommended:** import everything once, then export only what is needed. The package stays complete, the
selection is stated in the export receipt (`selection.criteria`), and another selection needs no new import. An
import with a selection (same options on `arca-import-ufdr`, `arca-import-lava` and `arca-import-axiom`) gives the same record ids, but
the package is incomplete for good: its run entry states the selection (arca-spec section 3) and `arca-validate`
reports it as `run.partial`. Use it only when the full package does not fit.

Rules:

- App names are compared as whole names, ignoring case; `messenger` does not hit Session Messenger. Tools name an
  app differently (package id, display name, artifact name); `app_aliases.toml` maps a short name to all of them,
  e.g. `messenger` to `com.facebook.orca`, `Facebook Messenger` and the ALEAPP artifacts `Facebook Messenger - ...`.
- The app of a record is what the importer put into `attrs.app`, `app_name`, `service` or `browser`; `x-` fields of
  a tool are never read. A record that states no app is left out and counted, never guessed; the report lists
  the artifacts of such records, and `--artifact` takes them in.
- Only the files that the records taken refer to are stored or exported, with their file names; with a selection
  `--files` of the importers has no effect, and the LAVA table `_file_path_list` lists only those names.
- Every run shows the selection report on the console (imports also in the log): records taken, left out, left out
  for naming no app. A requested app or artifact that finds nothing is named with similar names from the data, and
  the tool exits with code 1 after writing, so that an empty result does not read as "no messages exist".

## UFDR: two sources

Newer UFDRs carry the decoded models twice: in `report.xml` and in `DbData/database.db` (a pg_dump archive);
older ones only in `report.xml`, which may disappear in future versions. `--source auto` (default) reads the
database if it is there and readable, otherwise `report.xml`; a fallback is shown on the console and in the log
with its reason (e.g. a zstd or lz4 compressed dump, which the Python standard library cannot read). `--source db`
or `xml` forces one; the two are never mixed for the models. Both readers give the same model dicts to the same
mapping. Locators are neutral (`model=<id>`, `file=<id>`): the model and file ids are the same in both sources, so a
record has the same `record_id` whichever source it came from; `x-ufed.read_from` in the provenance names it.
Changing to neutral locators changed all record ids once (plugin version 0.2.0).

The database reader copies the tables it needs into a temporary SQLite file (it contains evidence) in the import's
temporary folder (`--temp-dir`), checks the free space first and deletes the file in every case. Without
`report.xml` it reads everything from the database; only the case information (`<caseInformation>`) is not in the
database. What only the database has (columns and tables without a counterpart in `report.xml`, e.g. a message
direction code, picture text recognition, document text, the timeline) is not mapped for now: it stays in `raw`
(key `db`) or is not read, and the log lists it with counts. Tables with examiner data (tags, translations,
transcripts, bookmarks) are not read; if one is not empty, the log says so.

Differences between the two routes, checked on a real UFDR (2026-12-24):

- Files: the database lists every node whose content is in the UFDR (`ReportPaths`), including the same content
  under further device paths that `report.xml` does not list as tagged files. The database route therefore has more
  `files.jsonl` lines and media records (no more stored bytes).
- Media metadata (`NodesMetaData`): capture time as local time without zone (report.xml sometimes gives UTC),
  coordinates rounded to four decimals. A capture time without zone is never output as UTC: raw kept, `utc`
  empty, `tz_assumed` `unknown` (on both routes).
- Times: database values are UTC without offset (`tz_assumed` UTC, precision not stated, because PostgreSQL drops
  trailing zeros); the moment is the same as in `report.xml`.
- Models in `<RelatedModels>` (report.xml) become records of their own on both routes; the database has no link to
  the parent, so only the XML route keeps their ids in the parent's `raw`.
- **Thread ids with control characters:** the database keeps a chat id (`Chats.ChatId`) as stored, control
  characters included; `report.xml` replaces each control character with `_` (XML 1.0 cannot carry them). The
  importer keeps the value of the source it reads, so such a thread has a different `thread.id` on the two routes
  (real UFDR: 1 of 271 chats, 7 characters).
- Chats without an `Id` field (database: `Chats.ChatId` NULL) get the chat's model id as thread id on both routes.
  Their messages name the chat's `PaId` in `InstantMessages.ChatId` instead of its `Id`; the database reader links
  them by `PaId` (real UFDR: 2 chats, 86 messages). A `ChatId` that matches neither stays without a thread and is
  counted in the log.
- Embedded messages (a copy of a message shown inside another one: `EmbeddedInstantMessage` in `report.xml`,
  `IsEmbeddedOnly` in the database) are records of their own on both routes with the same ids, marked
  `x-ufed.embedded_only` = true: they are not messages sent on their own. Only `report.xml` nests them in their
  parent (`x-ufed.embedded_in_model_id`); the database has no column naming the parent, so no parent is guessed
  there. `report.xml` does not name their chat (no thread); the database does for some (thread there).
- File metadata: `report.xml` writes the device path as item `CoreFileSystemFileSystemNodeFilePath` and the media
  attributes `IsResourceFile`, `MediaOrigin`, `MediaOriginReasoning` and `ServiceIdentifier` as items; the database
  reader takes them from `Nodes.FullPath` and `MediaAttributes` under the same names. A `<file>` in `report.xml` can
  hold `<RelatedNodes>` with other files (e.g. the original of a thumbnail) whose items carry the same names; they
  are kept apart in `raw` (`related_files`, ids in `x-ufed.related_file_ids` of `files.jsonl`) and never mixed into
  the file's own metadata. An item given more than once keeps every value (also a `NodesMetaData` name with
  several rows); JSON booleans of `NodesMetaData` are written `True`/`False` as in `report.xml`.
- In `report.xml` a chat's `Account` and `ChatType` follow its messages. The XML reader buffers the messages of the
  chat being read in a temporary file next to the output package (it contains evidence; never in the system temp
  folder) and deletes it at the end, also after an error.

Code tables of the database (numbers → the words of `report.xml`), proved by joining both sources on the id of one
real UFDR (reportVersion 8.5), except `Passwords.Type` (from sauce.py):

| Column | Codes |
| --- | --- |
| `Deleted` (all models) | 0 Unknown, 1 Intact, 2 Deleted, 3 Trash |
| `DecodingConfidence` | 0 High |
| `Calls.Direction` | 0 Unknown, 1 Incoming, 2 Outgoing |
| `Calls.Status` | 0 Unknown, 1 Missed, 2 Established, 5 Voicemail, 6 NotEstablishedUnknownReason, 8 Rejected |
| `InstantMessages.Type` | 0 AppMessage, 1 Sms, 2 Mms, 4 Rcs |
| `InstantMessages.Status` | 0 Default, 1 Sent, 3 Read, 4 Unread, 9 Delivered |
| `InstantMessages.Platform` / `Label` | 0 Unknown, 2 Mobile / 0 Default |
| `Contacts.Type` | 0 Unknown, 1 Friend, 3 Following, 4 FollowingAndFollower, 5 Spam, 10 PendingRequest, 12 Suggested, 13 Group, 14 ChatParticipant, 16 PhoneBook, 18 AppContact |
| `Chats.ChatType` | 0 Unknown, 1 OneOnOne, 2 Group |
| `Locations.Origin` | 0 Unknown |
| party `Role` (`*_Parties`, `*_From`, ...) | 0 General, 1 To, 2 From |
| `Passwords.Type` | 0 Default, 1 Key, 2 Secret, 3 Token |
| `ExtractionInfos.Type` | 3 FileSystem |
| `Emails.Status` / `Priority` | 0 Default, 3 Read, 4 Unread / 0 Normal |
| `AppsUsageLogs.Action` | 0 Launch, 1 Close, 2 BringToFocus, 3 SendToBackground |
| `Notifications.Status` / `Type` | 0 Default, 3 Read / 0 General |
| `DeviceConnectivities.ConnectivityMethod` / `ConnectivityNature` / `DeviceType` | 1 Bluetooth, 4 WiFi / 3 Paired, 4 Detected / 0 Unknown, 12 LocationTracker |
| `SearchedItems.Origin` | 0 Default, 1 Unknown |
| `DeviceEvents.EventType` | 4 DeviceLockStatus, 8 PowerEvent |
| `FileDownloads.DownloadState` | 2 Canceled |

Only the codes seen are listed. The same enum of `report.xml` (e.g. `MessageStatus` on messages, e-mails and
notifications) is not assumed to use the same numbers in another table. Array columns (`text[]`) are the
`<multiField>`s of `report.xml`.

An unknown code is never guessed: the field stays empty (so a core field is null), the number stays in `raw` and
the log lists the code with its count. Records are assigned to their extraction by `SourceExtraction` →
`ExtractionInfos.Index` (= the extraction id of `report.xml`). Only UFDRs with one extraction were checked; several
extractions and several device schemas in one database are untested on real data.

## Sources checked for the UFDR format (2026-12-21, database 2026-12-24)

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
- sauce.py (commit c7b346f, CC0) and crush `crush/core/ufdr.py` (commit 7cadb0d, Apache-2.0): child tables before
  or after their parent, NUL written as `~!!~`, timestamps without time zone in UTC, `Nodes.Type` (1 folder, 2 file,
  10 derived item), compressed dumps, chat messages listed twice in `report.xml`.
- A real UFDR (reportVersion 8.5, one extraction), both sources joined by id (2026-12-24): ids, counts, codes,
  times, party and child tables, `Nodes` = tagged files, `ReportPaths` = `Local Path`.

Assumptions in the synthetic generator: the wrapper elements `<accessInfo>`, `<metadata section="File">` and
`<sourceExtractions>`, value enumerations such as `Direction`, and stored versus deflated ZIP entries. The
importer does not depend on the wrapper elements; it finds `<timestamp>` and `<item>` anywhere below a `<file>`,
except inside `<RelatedNodes>`, which belong to other files.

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

## AXIOM import

Checked on AXIOM 10.6.0.51501, case schema 5.22 (`db_setting` `case_schema_version` 5, `case_schema_minor_version`
22), on a portable case and the full case it came from (2026-12-25). Another case schema version is refused unless
`--allow-unknown-schema` is given. The rules are in the docstrings of `src/arca_tools/importers/axiom/`. In short:

- A case and its portable case have the same tables and hit ids; the folder, the portable case folder, its
  `Case Files` folder or `Case.mfdb` can be given. `Case.mfdb` and the `.attachments` files are opened with
  `mode=ro`, so that SQLite applies their `-wal` files (AXIOM leaves non-empty ones; in the checked case the `-wal`
  held rows that `Case.mfdb` lacks). SQLite writes to the `-shm` files for this. `--temp-dir DIR` reads from a copy
  instead, deleted afterwards. Only `Case.mfdb` is hashed: it is the input of every record id.
- Every hit is one record, `Case.mfdb;hit=<hit_id>`, kept complete in `raw`; hits are never merged (AXIOM's Android
  Messages and Android SMS/MMS stay separate records, arca-spec 6.4).
- Fields are mapped by `fragment_content_type`, which does not depend on the language of the AXIOM user interface;
  the field name only where the content type does not tell fields apart (e.g. Sender and Sender Name).
- One device per evidence item; a hit whose locations do not lie under one evidence item goes to the device
  `unassigned`.
- Messages, calls, contacts, media, locations, web history, app usage and Google Play searches have a core type;
  refined results (artifact group `Refined Results`) and everything else are `other`, refined results marked with
  `x-axiom.derived`. Direction, status and deleted come only from a field that states them; AXIOM's read flag (Read,
  Unread) is no status. Times are AXIOM's `unix_timestamp_ms` (the field names state UTC); 0 is AXIOM's empty time;
  local-time fields keep their text with `tz_assumed` unknown.
- Attachments are stored byte-identical, joined from their segments in `sequence` order. An attachment without
  content, with a missing segment, or with AXIOM's placeholder `EXTERNAL` (content not copied into a full case) is a
  missing file. A media hit without content for its main file is `other` (the `media` schema requires that file).

## Mapping

Shared by the importers (`src/arca_tools/importers/common.py`), following arca-spec section 5.2:

- Incomplete items keep their type: a message without text, a call without time or number, a contact without name
  and a location without time stay `message`, `call`, `contact` and `location`; `arca-validate` reports them as
  `record.incomplete`. Only where a type's schema requires the missing part (`web_visit`, `app_usage`, `event` and
  `log_entry` need a time; `web_visit` needs a URL, `app_usage` an app; an `app_usage` summary needs a duration or
  launch count) is the item kept as `other`, with
  `x-arca-tools.intended_type` and `x-arca-tools.not_mapped_because`. A location without coordinates is `other`.
- Files that the source names but does not deliver go into `missing_files[]` with role, reason (`not_in_source`,
  `remote_only`, `unknown`) and what the source states (name, path, URL, MIME type, size). Nothing is invented and
  no URL is fetched. The LAVA export shows them in the column `Missing Files`.

- `sources[]` (arca-spec 6.5) says where in the evidence a record was read from. The importers take over what the tool
  states and look nothing up:
  - AXIOM: every location of a hit, with source path and table and row or offset; forms without a field of their own
    (XPath, JSON path, `Picture Offset`, ...) go to `position` as stored.
  - UFDR: from `database.db` (`SourceInfoNodes`), one entry per file with its tables and the offset; an offset of -1 is
    taken as not stated. `report.xml` has the same after all models; that is not read, so records of the XML route
    have no `sources[]`. Media: the path of the file.
  - LAVA: the columns `source_file` and `source_files` of the row, else the `source_path` of the artifact, which can name
    several files read for the whole artifact.
  - Both exporters write it: LAVA into the columns `Source File` and `Source Position` of every table, UFDR into
    `<extraInfos>` of the model (file, tables, offset). UFED has no place for a row or a position in words; the id map
    names them in `not_in_ufdr`.

The UFDR rules and their reasons are in the docstring of `src/arca_tools/importers/ufdr/mapping.py`. In short:

- Messages: `TimeStamp` gets the role `message`, because the model does not say whether it is the sent or
  received time. Direction comes from `IsPhoneOwner` of the `From` party, or `FromIsOwner`, otherwise `unknown`.
  Deleted comes from `deleted_state` (Deleted → true, Intact → false; Unknown and Trash → null, the value stays in
  `x-ufed.deleted_state`). Attachments link to the tagged file through `file_id`.
- Calls and locations: `TimeStamp` gets the role `x-ufed.timestamp`, not `start` or `recorded`, because the
  sources checked do not document its meaning. The call status comes from the field `Status` (Missed, Rejected,
  Established → answered; every other word, e.g. Voicemail, → `unknown`, never `missed`; no field → null; the word
  stays in `x-ufed.call_status`).
- Contact entries of type PhoneNumber, EmailAddress, UserID and WebAddress become parties.
- Chats become one `other` record each (participants, times); their messages become `message` records.
- Since plugin version 0.3.0 nine more model types get a core type: `Email` → `message` (service `email`, subject,
  from/to/cc/bcc, attachments), `VisitedPage` → `web_visit` (scope `url`, `LastVisited` → `last_visited`),
  `AppsUsageLog` and `ApplicationUsage` → `app_usage` (state changes from `Action`; usage summaries with active time
  and launch count), and `Notification`, `DeviceConnectivity`, `SearchedItem`, `DeviceEvent`, `FileDownload` →
  `event` (categories `notification`, `connectivity`, `search`, `device_state`/`power`, `download`). A model without
  the time, URL or app its type requires stays `other`, counted per model type in the log. Every other model type
  (e.g. `RecognizedDevice`, `Cookie`, `Password`, `InstalledApplication`, `UserAccount`, `Journey`) stays `other`.
- **Record ids:** the locator does not change, but the record id contains the type (arca-spec 6.2). Records of
  these nine model types that were `other` before plugin version 0.3.0 therefore got a new record id once; all other
  record ids, including those of models of these types that stay `other`, are unchanged.
- Plugin version 0.4.0 follows a comparison of both sources of a real UFDR (see "UFDR: two sources"): chat fields
  after the messages reach the messages (`x-ufed.chat_type` on the XML route), embedded messages become records of
  their own, related files no longer leak into a file's metadata, and the database route links messages by
  `Chats.PaId` and reads file path and media attributes. Locators and record ids do not change; the records of the
  same input do.
- App (plugin version 0.5.0): `app_name` = `Source` as stored for the model types whose `Source` names an app
  (checked per model type on a real UFDR: chats, messages, e-mails, calls, contacts, searches, downloads, web
  history, and `other` models such as cookies or autofill). Where `Source` names a log or a database (usage logs,
  device events, connectivity) or, within one model type, sometimes an app and sometimes a log (locations,
  notifications, journeys, passwords, user accounts), `app_name` stays null and `Source` stays in `x-ufed.source`.
  `ApplicationUsage` takes `app_name` from `Name`; media take it from the file's `decodedApplication`, the app whose
  data folder holds the file. A package id goes to `app` only from a field that states one (`Identifier` of the
  usage models); none is derived from a name. `source_artifact` is the plain model type (`Call`, `Chat`,
  `tagged file`). Locators and record ids do not change.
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
translations and transcripts); see "UFDR: two sources".

## LAVA export

LAVA structure is taken from ALEAPP `scripts/lavafuncs.py` / `ilapfuncs.py` (commit 760b7a2). Messages, calls,
contacts, locations, web history and app usage have tables of their own layout, messages with a conversation view
and columns for subject, Cc and Bcc; media, events, log entries, findings and `other` get the main time, the app, all
times, text, parties and attributes. Every row carries the tool, the source artifact, the locator, the ARCA record id
and a Media column with the files of its record. Message and call tables show `app_name` next to the service.

**Where an artifact appears, and under which name, follows the LEAPPs** (ALEAPP commit 4de5059, iLEAPP commit
78b8b6e): the category belongs to the app, so calls and contacts of WhatsApp are in Messaging, and app artifacts are
named `<App> - <what>`, e.g. `WhatsApp - Calls`. First match wins:

1. Records that came from a LEAPP keep their original category and artifact name (the same-tool exception of
   arca-spec section 8, from `x-lava.category` and `x-lava.artifact` of the provenance; without them, rules 2 to 4).
2. App usage and the system's events (notifications, connectivity, device state, power, ...) go by type into Device
   Activity, Network & Connectivity or Accounts & Credentials, one artifact per kind with the app in a column, as the
   LEAPPs keep usage stats and the notification history of all apps together. Searches and downloads are split by
   app.
3. Apps listed in `src/arca_tools/exporters/lava_categories.toml` (taken from the LEAPP sources) go to their category.
4. Everything else by type: Messaging, Email, Calls & Contacts, Locations & Maps, Browsers, Photos & Media, Device
   Activity, Logs & Diagnostics, Other.

Without an app the name is `<Label> (<source artifact>)`, e.g. `Locations (Location)`. Names that differ only in case
are one artifact; SMS, MMS and RCS are written in capitals; a package id is never merged with a display name. The
module stays `arca_<type>` and its description says that these are ARCA records, so that nobody takes them for the
output of a LEAPP module. Booleans are written as `True`/`False`, the way lavafuncs stores them. Media go under
`media/<sha1><ext>`, with `_lava_media_items` and `_lava_media_references` filled in.

The conversation name LAVA shows (`conversationLabelColumn`) is the column `Conversation`. It is **derived** by the
exporter, not taken from the source: most chats have no name (real UFDR, 2026-12-24: 16 of 271 chats). It is
the same on every row of a thread and built from common fields only (arca-spec section 8), never from `x-` fields or `raw`:

1. the thread label (`thread.label`), if there is one;
2. else the names of all distinct parties of all messages of the thread that are not the owner, the name before
   the identifier (parties with a name first, each group sorted); more than three: the first three plus `+N`.
   The owner is a party with `is_self` true in at least one message of the thread. A party whose `is_self` is
   null is listed: the owner is not guessed (LAVA input never says who the owner is);
3. else the thread id.

The column `Thread` keeps the thread label exactly as delivered, row by row. A LAVA folder written by this
exporter and imported again therefore gets the derived name as its thread label.

Checked: the export can be read by the LAVA → ARCA example of arca-spec, which produces a valid package again,
and the attachments stay byte-identical. On real ALEAPP output (2026.5.2-dev), LAVA → ARCA → LAVA keeps every row
(found again by its locator), message text, message time and attachment hashes. Not checked: how the LAVA
application itself shows the output.

## UFDR export

**Experimental.** Cellebrite Reader shows chats and messages; pictures in the chats do not open yet.

`arca-export-ufdr` writes a folder with `<name>.ufdr`, an id map (`arca-export-ufdr-map.jsonl`) and the export
receipt. The file is a **conversion, not a Cellebrite extraction**. Project name, extraction names and the metadata
section "Additional Fields" say so, together with the package id and the hashes of the original inputs. A partial
export or import is stated there too.

- Records of any tool are mapped from their common fields: `message` → `Chat`/`InstantMessage` or `Email`, `call` →
  `Call`, `contact` → `Contact`, `location` → `Location`, `web_visit` → `VisitedPage`, `app_usage` → `AppsUsageLog` or
  `ApplicationUsage`, `log_entry` → `LogEntry`, `event` → `Notification`, `DeviceConnectivity`, `SearchedItem`,
  `FileDownload` or `DeviceEvent` by category. `media` becomes metadata of the tagged file, as UFED shows it. The rules
  are in the docstring of `src/arca_tools/exporters/ufdr.py`.
- Records that came from a UFDR are written back from the UFED model in `raw` (same-tool exception, arca-spec section 8),
  whether they were read from `report.xml` or `database.db`. Ids, file ids and paths stay. The structure of `raw` is
  checked for every record; if it is not the expected one, the record is mapped like any other.
- Everything else has no UFED counterpart. It is left out and counted (`skipped_types`).
- The UFED models have no field for tool, locator and record id. The id map holds them for every model, with the names
  of all attributes that could not be written.
- With a selection (`--types`, `--app`, `--artifact`) only files of selected records are written.

UFDR has no public specification. The structure follows UFADE (github.com/prosch88/UFADE, commit b7c286c), which writes
UFDR files for Cellebrite Reader, and the readers UFEDLib and IPED. `reportVersion` is 5.0.0.0 and there is no
`DbData` folder; programs that need the PostgreSQL dump of newer UFDRs cannot read the file.

Checked with synthetic data (2026-12-24): UFDR → ARCA → UFDR → ARCA gives the same records and files from both sources;
UFEDLib and SAUCE read the output. Checked in Cellebrite Reader (2026-12-25): chats and messages are shown,
pictures in the chats do not open. **Not checked: Physical Analyzer and Pathfinder.** Measured:
275,200 records and 40,000 files in 72 s, 125 MB memory. Quoted messages (`x-ufed.embedded_only`) stay inside the message that quotes them.

## Performance notes (synthetic, 4 vCPU container, 15 GB RAM, SSD, 2026-12-21)

Test file: 251 MB UFDR, 638 MB `report.xml`, 275,200 records (200k messages, 20k calls, 5k contacts,
50k locations, 200 chats), 70,000 files (20k images, 50k files of 4 KB).

Measured when the writer still wrote the position index `index.sqlite`, which has been removed since:

| Step | Time | Per record | Peak memory |
| --- | --- | --- | --- |
| Import, default (no validation, position index, main process) | 115 s | 0.42 ms | ~210 MB |
| Import, no validation, 3 workers | 131 s | 0.48 ms | |
| Import with `--validate`, 3 workers | 145 s | 0.53 ms | ~230 MB |
| Export to LAVA (one pass over the containers, incl. 20k media) | 29 s | 0.11 ms | ~95 MB |
| `arca-validate` quick / `--full` (streaming) | 227 s / 224 s | 0.82 ms | 135 / 183 MB |

Package size: 297 MB without the index (UFDR: 251 MB). `records.jsonl` is 958 MB uncompressed and
65 MB deflated (~240 B per record).

Extrapolation (estimated, linear, same hardware, one import process per device; real records are bigger than
the synthetic ones):

| | Base: 10M records / 5M files / 250 GB | Reserve: 40M / 20M / 1 TB |
| --- | --- | --- |
| Import, CPU part (0.42 ms per record), one process | ~70 min | ~4.7 h |
| Same, devices imported in parallel on 4 cores (5 or 10 devices) | ~20–25 min | ~1.3–1.5 h |
| File I/O (hash and copy, two reads, one write) | ~25–45 min, disk-bound | ~1.5–3 h |
| SHA-256 of the input | ~10 min | ~35 min |
| Container size for records (deflated) | ~2.4 GB | ~10 GB |
| `arca-validate` (one process) | ~2.3 h, ~1 GB RAM | ~9 h, ~3–4 GB RAM |
| Export to LAVA | ~20 min | ~75 min |

Where the time goes (import, main process): reading `report.xml` ~30 s, mapping ~45 s, canonical JSON ~10 s,
deflate ~10 s, file copy and commit the rest. Validation (`jsonschema`, ~0.65 ms per record) is no longer on the
import path. The validator is the slowest step now; it runs in one process and could be split per container
entry.

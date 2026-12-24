# Changelog

## 0.1.0 (unreleased)

- Streaming ARCA v0.1 package writer (`arca_tools.writer`) with schema validation in worker processes.
- Importer Cellebrite UFDR → ARCA (`arca-import-ufdr`): tagged files and decoded models from `report.xml`,
  device info from `DbData/database.db` with a built-in pg_dump reader.
- Exporter ARCA → LAVA folder (`arca-export-lava`), LAVA schema v2.
- Synthetic UFDR generator and end-to-end tests.
- Schema validation at commit is optional and off by default (`--validate`), following arca-spec 8.5.
- `index.sqlite` reduced to the optional position index of arca-spec 5.1 (`--no-index` leaves it out); the device
  is written to the run entry.
- The LAVA exporter reads records from the containers in one pass and no longer needs the index.
- `--workers` defaults to 0 without validation.
- Devices per run (arca-spec section 3): the writer takes a list of devices and checks `device_id` on records and
  `files.jsonl` lines (rejected otherwise). A UFDR is one device; identifiers from all Device Info entries,
  extraction kept as `x-ufed.extraction_id`. LAVA column `Device`.
- Evidence number and case fields from `<caseInformation>` (`evidence_ref`, `x-ufed.case.*`); `--evidence-ref`
  overrides.
- Synthetic UFDR generator: `--sd` (memory card extraction), `--case`, `--no-device-info`.
- LAVA export writes an export receipt (`arca-export-receipt.json`, `arca-export-records.txt`); `--journal-writer`
  appends it to the package journal as `export.done`.
- Synthetic UFDR generator: `--sim` (second extraction) and `--unassigned`.
- Importer LAVA → ARCA (`arca-import-lava`): streaming and read-only, refuses a database with a non-empty `-wal`
  file; conversation views → `message`, own mapping for calls, contacts, web history, app usage and locations,
  everything else → `other`; unparsed `datetime` text and `date` columns kept without UTC; rows written once per
  attachment merged. Checked on ALEAPP 2026.5.2-dev output, LAVA schema version 2.
- Synthetic LAVA generator (`tools/make_synthetic_lava.py`) and tests.
- Both importers keep an item that breaks a minimum rule of its record type as `other`
  (`x-arca-tools.intended_type`, `x-arca-tools.not_mapped_because`) instead of writing an invalid record.
- UFDR: a message with only a Position is a shared location (`kind` location), one with only shared contacts has
  `kind` contact.
- LAVA export: `web_visit` and `app_usage` get their own artifacts, the remaining types go to one artifact per source
  artifact; every artifact has a Media column with the files of its records (before, only message attachments were
  exported); messages without a service are split by source artifact.

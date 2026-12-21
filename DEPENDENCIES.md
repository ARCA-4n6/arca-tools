# Dependencies

Every dependency of the code in this repository, with license. All are compatible with Apache-2.0.
Copyleft dependencies (GPL, AGPL, LGPL) need approval from the owner before they are added. No tool here
accesses the network at install or run time; install from a local wheel cache if the machine is offline.

## Runtime

| Package | Version | License | Why |
| --- | --- | --- | --- |
| arca-validate (arca-spec, `tools/arca_validate`) | 0.1.0 | Apache-2.0 | JSON Schema validation of records, RFC 8785 reference, package validation. Brings `jsonschema` and its dependencies, pinned in arca-spec's `requirements.txt` |

Everything else is the Python standard library (`zipfile`, `sqlite3`, `xml.etree`, `zlib`, `hashlib`,
`multiprocessing`). The pg_dump reader (`src/arca_tools/importers/ufdr/pgdump.py`) comes from `sauce.py` in
github.com/kalink0/useful_scripts (CC0 1.0); PostgreSQL tools are not needed.

## Development and tests

| Package | Version | License | Why |
| --- | --- | --- | --- |
| pytest | 9.2.0 | MIT | Test runner |
| pluggy | 1.7.0 | MIT | Required by pytest |
| iniconfig | 2.3.1 | MIT | Required by pytest |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause | Required by pytest |
| pygments | 2.21.0 | BSD-2-Clause | Required by pytest |
| colorama | 0.4.6 | BSD-3-Clause | Required by pytest on Windows only |

The test `test_device_info_from_pg_dump` builds a synthetic database dump and needs PostgreSQL server binaries
(`initdb`, `pg_ctl`, `psql`, `pg_dump`) on the test machine. It is skipped when they are missing.

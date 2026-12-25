# SPDX-License-Identifier: Apache-2.0
"""What can be selected in a package: a table of record type, app names, artifact and count.

Usage: arca-list <package.arca> [--types TYPE,TYPE] [--app NAME] [--artifact NAME] [--app-aliases FILE]

The rows come from arca_tools.selection.overview(), so they show exactly the names that --app and --artifact of the
importers and exporters compare with (attrs.app, app_name, service, browser and source_artifact; never x- fields).
"-" means that the records state no app (or no artifact); --artifact takes such records in. The package is only read.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from arca_tools import selection
from arca_tools.exporters.lava import ArcaPackage


def listing(pkg: Path, sel: selection.Selection | None = None) -> list[tuple[str, str, str, int]]:
    sel = sel or selection.Selection()
    return selection.overview(r for r in ArcaPackage(pkg).records() if sel.matches(r))


def table(rows, header=("TYPE", "APPS", "ARTIFACT", "COUNT")) -> str:
    cells = [header] + [(t, a, art, str(n)) for t, a, art, n in rows]
    width = [max(len(c[i]) for c in cells) for i in range(3)]
    return "\n".join("  ".join(c[i].ljust(width[i]) for i in range(3)) + "  " + c[3].rjust(len(header[3]))
                     for c in cells)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="List record types, app names and artifacts of an ARCA package")
    ap.add_argument("package", type=Path)
    selection.add_arguments(ap)
    a = ap.parse_args(argv)
    try:
        sel = selection.Selection.from_args(a)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    rows = listing(a.package, sel)
    print(table(rows))
    print(f"{sum(r[3] for r in rows)} records", file=sys.stderr)
    for line in sel.report():
        print(line, file=sys.stderr)
    return 1 if sel.not_found() else 0


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: Apache-2.0
"""Selection of records by type, app and tool artifact, shared by all importers and exporters.

    from arca_tools import selection
    selection.add_arguments(parser)
    sel = selection.Selection.from_args(args)
    if sel.matches(record): ...          # call it once per record; it also counts what is left out
    sel.criteria()                       # for the run entry (import) and the export receipt (export)
    sel.report()                         # lines for the log and the console; always show them

Rules
- Types, apps and artifacts are combined as: type AND (app OR artifact). Several names of one kind mean OR.
- App names are compared as whole names, ignoring case. No substring matching: 'messenger' would also hit other
  apps with that word in their name. If a name finds nothing, report() lists similar names that do occur.
- Tools name apps differently (package id, display name, artifact name). An alias file maps one short name to all
  of them; app_aliases.toml is the shipped one, --app-aliases replaces it.
- A record that states no app is not guessed. It is left out, counted and reported with its artifact names;
  --artifact takes such records in.
- Only common fields are read, never x- fields of a tool (arca-spec section 8). The app of a record is what the importer put
  into attrs.app, attrs.app_name, attrs.service or attrs.browser (APP_FIELDS), the artifact is attrs.source_artifact.
  If an app cannot be selected because its name is only in an x- field, the importer has to be fixed, not this module.
"""
from __future__ import annotations

import tomllib
from collections import Counter
from pathlib import Path

APP_FIELDS = ("app", "app_name", "service", "browser")
ARTIFACT_FIELDS = ("source_artifact",)
RECORD_TYPES = ("message", "call", "contact", "location", "media", "web_visit", "app_usage", "log_entry", "event",
                "finding", "other")
DEFAULT_ALIASES = Path(__file__).with_name("app_aliases.toml")


def _norm(name: str) -> str:
    return " ".join(name.split()).casefold()


def _names(rec: dict, fields: tuple) -> list[str]:
    attrs = rec.get("attrs") or {}
    return [v for v in map(attrs.get, fields) if isinstance(v, str) and v.strip()]


def load_aliases(path: Path) -> dict[str, dict]:
    """{alias: {"apps": [...], "artifact_prefixes": [...]}}"""
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    for alias, entry in data.items():
        if not isinstance(entry, dict) or set(entry) - {"apps", "artifact_prefixes"}:
            raise ValueError(f"{path}: [{alias}] may only have 'apps' and 'artifact_prefixes'")
        for key, value in entry.items():
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                raise ValueError(f"{path}: [{alias}] {key} must be a list of names")
    return {_norm(k): v for k, v in data.items()}


class Selection:
    def __init__(self, types=None, apps=None, artifacts=None, aliases=None):
        self.types = sorted(set(types)) if types else None
        unknown = set(self.types or ()) - set(RECORD_TYPES)
        if unknown:
            raise ValueError(f"unknown record type(s): {', '.join(sorted(unknown))}; known: {', '.join(RECORD_TYPES)}")
        self.apps = list(dict.fromkeys(apps)) if apps else None
        self.artifacts = list(dict.fromkeys(artifacts)) if artifacts else None
        self._app: dict[str, set[str]] = {}          # normalized name -> requested names it stands for
        self._prefix: list[tuple[str, str]] = []     # (normalized artifact prefix, requested name)
        for name in self.apps or ():
            entry = (aliases or {}).get(_norm(name), {})
            for n in [name, *entry.get("apps", ())]:
                self._app.setdefault(_norm(n), set()).add(name)
            self._prefix += [(_norm(n), name) for n in entry.get("artifact_prefixes", ())]
        self._artifact = {_norm(n): n for n in self.artifacts or ()}
        self.selected = self.skipped = self.unknown_app = 0
        self.uncounted = False                       # records were left out without being counted
        self.hits: Counter = Counter()               # requested app or artifact -> records
        self.no_app_artifacts: Counter = Counter()   # artifacts of records without an app
        self.other_names: Counter = Counter()        # app and artifact names of records left out

    @classmethod
    def from_args(cls, args) -> "Selection":
        types = [t.strip() for t in args.types.split(",") if t.strip()] if args.types else None
        aliases = load_aliases(args.app_aliases or DEFAULT_ALIASES) if args.app else None
        return cls(types, args.app, args.artifact, aliases)

    @property
    def active(self) -> bool:
        return bool(self.types or self.apps or self.artifacts)

    def matches(self, rec: dict) -> bool:
        """Decide on one record and count it. Without any criteria everything matches."""
        if self.types and rec.get("type") not in self.types:
            self.skipped += 1
            return False
        if not (self.apps or self.artifacts):
            self.selected += 1
            return True
        apps, artifacts = _names(rec, APP_FIELDS), _names(rec, ARTIFACT_FIELDS)
        hit = set()
        for n in map(_norm, apps):
            hit |= self._app.get(n, set())
        for n in map(_norm, artifacts):
            if n in self._artifact:
                hit.add(self._artifact[n])
            hit |= {name for prefix, name in self._prefix if n.startswith(prefix)}
        if hit:
            self.hits.update(hit)
            self.selected += 1
            return True
        if self.apps and not apps:
            self.unknown_app += 1
            self.no_app_artifacts.update(artifacts[:1] or ["-"])
        self.other_names.update(set(apps + artifacts))
        self.skipped += 1
        return False

    def skip(self, n: int | None) -> None:
        """Count records left out without reading them, e.g. a whole table whose type cannot match. None: the number
        is not known; records_left_out is then null, never a number that is too small."""
        if n is None:
            self.uncounted = True
        else:
            self.skipped += n

    def not_found(self) -> list[str]:
        """Requested apps and artifacts that found no record."""
        return [n for n in [*(self.apps or ()), *(self.artifacts or ())] if not self.hits[n]]

    def criteria(self) -> dict | None:
        """What was selected and how much was left out; None if nothing was restricted."""
        if not self.active:
            return None
        return {"types": self.types, "apps": self.apps, "artifacts": self.artifacts,
                "app_names": sorted(self._app) if self.apps else None,
                "artifact_prefixes": sorted({p for p, _ in self._prefix}) if self._prefix else None,
                "records_left_out": None if self.uncounted else self.skipped,
                "records_without_app": self.unknown_app}

    def report(self) -> list[str]:
        if not self.active:
            return []
        out = [f"selection: {self.selected} records taken, "
               + (f"at least {self.skipped} left out (not all counted)" if self.uncounted else f"{self.skipped} left out")]
        if self.unknown_app:
            top = ", ".join(f"{a} ({n})" for a, n in self.no_app_artifacts.most_common(10))
            out.append(f"{self.unknown_app} of the records left out state no app; --artifact NAME takes them in: {top}"
                       + (", ..." if len(self.no_app_artifacts) > 10 else ""))
        for name in self.not_found():
            similar = [n for n, _ in self.other_names.most_common() if _norm(name) in _norm(n)][:10]
            out.append(f"WARNING: nothing found for {name!r}"
                       + (f"; similar names in the data: {', '.join(similar)}" if similar else ""))
        return out


def add_arguments(parser) -> None:
    g = parser.add_argument_group("selection", "type AND (app OR artifact); without these options everything is taken")
    g.add_argument("--types", metavar="TYPE,TYPE", help="record types, e.g. message,call")
    g.add_argument("--app", action="append", metavar="NAME", help="app name, package id or alias; repeatable")
    g.add_argument("--artifact", action="append", metavar="NAME", help="name of the tool's artifact; repeatable")
    g.add_argument("--app-aliases", type=Path, metavar="FILE", help="TOML file instead of the shipped app_aliases.toml")


def overview(records) -> list[tuple[str, str, str, int]]:
    """(type, app names, artifact, count), most frequent first: what can be selected in this data."""
    c: Counter = Counter()
    for r in records:
        c[r.get("type") or "?", " | ".join(dict.fromkeys(_names(r, APP_FIELDS))) or "-",
          (_names(r, ARTIFACT_FIELDS) or ["-"])[0]] += 1
    return [(*k, n) for k, n in c.most_common()]

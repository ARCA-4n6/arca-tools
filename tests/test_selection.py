# SPDX-License-Identifier: Apache-2.0
import argparse

import pytest

from arca_tools import selection
from arca_tools.selection import Selection


def rec(rtype="message", artifact=None, **attrs):
    if artifact:
        attrs["source_artifact"] = artifact
    return {"type": rtype, "attrs": attrs}


def parse(*argv):
    ap = argparse.ArgumentParser()
    selection.add_arguments(ap)
    return Selection.from_args(ap.parse_args(argv))


def test_no_criteria_takes_everything():
    s = parse()
    assert s.matches(rec()) and s.matches(rec("other"))
    assert s.criteria() is None and s.report() == [] and not s.active


def test_types():
    s = parse("--types", "message,call")
    assert [s.matches(rec(t)) for t in ("message", "call", "contact")] == [True, True, False]
    assert s.criteria()["types"] == ["call", "message"] and s.criteria()["records_left_out"] == 1
    with pytest.raises(ValueError, match="unknown record type"):
        parse("--types", "messages")


def test_alias_covers_package_id_display_name_and_artifact():
    s = parse("--app", "Messenger")
    assert s.matches(rec(app="com.facebook.orca"))
    assert s.matches(rec(service="facebook messenger"))
    assert s.matches(rec("contact", app_name="Facebook Messenger"))
    assert s.matches(rec(artifact="Facebook Messenger - Chats (msys_database)"))
    assert s.matches(rec("other", artifact="Facebook Messenger - User ID"))


def test_no_substring_match():
    s = parse("--app", "messenger", "--app", "whatsapp")
    assert not s.matches(rec(app="network.loki.messenger", service="session messenger"))
    assert not s.matches(rec(artifact="WhatsApp Business - Contacts"))
    assert not s.matches(rec(app="com.whatsapp.w4b"))
    assert s.matches(rec(artifact="WhatsApp - Messages"))


def test_app_of_the_other_record_types():
    s = parse("--app", "Example Browser", "--app", "invalid.example.app", "--app", "email")
    assert s.matches(rec("web_visit", browser="Example Browser"))
    assert s.matches(rec("app_usage", app="invalid.example.app", app_name="Example App"))
    assert s.matches(rec("event", app_name="Example Browser", subject="Synthetic"))
    assert s.matches(rec(service="email", app_name="Example Mail"))
    assert not s.matches(rec("event", subject="Example Browser"))


def test_fields_of_a_tool_are_not_read():
    """arca-spec section 8: a name that is only in an x- field does not select a record."""
    s = parse("--app", "Example")
    assert not s.matches(rec(**{"x-ufed.source": "Example"}))
    assert s.criteria()["records_without_app"] == 1


def test_type_and_app_or_artifact():
    s = parse("--types", "message", "--app", "signal", "--artifact", "SMS Messages")
    assert s.matches(rec(service="signal")) and s.matches(rec(artifact="sms messages"))
    assert not s.matches(rec("call", service="signal"))


def test_records_without_app_are_reported_not_guessed():
    s = parse("--app", "signal")
    assert not s.matches(rec(artifact="Synthetic artifact")) and not s.matches(rec())
    assert s.criteria()["records_without_app"] == 2
    assert "Synthetic artifact (1)" in "\n".join(s.report())


def test_unknown_name_shows_similar_names():
    s = parse("--app", "Example")
    assert not s.matches(rec(app="invalid.example.chat"))
    assert "WARNING: nothing found for 'Example'; similar names in the data: invalid.example.chat" in s.report()


def test_alias_file(tmp_path):
    f = tmp_path / "a.toml"
    f.write_text('[demo]\napps = ["invalid.example.demo"]\n', encoding="utf-8")
    assert parse("--app", "DEMO", "--app-aliases", str(f)).matches(rec(app="invalid.example.demo"))
    f.write_text('[demo]\napp = ["x"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="may only have"):
        parse("--app", "demo", "--app-aliases", str(f))


def test_overview():
    rows = selection.overview([rec(service="signal"), rec(service="signal"), rec("call")])
    assert rows == [("message", "signal", "-", 2), ("call", "-", "-", 1)]

"""Tests for AppleMailConnector — read-only Apple Mail access via osascript.

``osascript`` is mocked; no macOS or Mail.app is required.
"""

from __future__ import annotations

import re
import subprocess
from datetime import datetime, timedelta

import pytest

from openjarvis.connectors import apple_mail as am
from openjarvis.connectors.apple_mail import AppleMailConnector
from openjarvis.core.registry import ConnectorRegistry

FS = am._FIELD_SEP
RS = am._RECORD_SEP


def _iso(minutes_ago: int) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )


def _header_row(pos, msg_id, minutes_ago, sender, subject, read="false"):
    fields = [str(pos), str(msg_id), _iso(minutes_ago), read, sender, subject]
    return FS.join(fields) + RS


@pytest.fixture
def darwin(monkeypatch):
    monkeypatch.setattr(am.sys, "platform", "darwin")


def _fake_mail(messages, calls, own=("robert@hope-ec.org",), name="Robert Taylor"):
    """Build a fake ``_run_osascript`` backed by an in-memory mailbox."""

    def run(script: str, timeout: float = 0) -> str:
        calls.append(script)
        if "email addresses of acc" in script:
            return FS.join([*own, f"name={name}", ""])
        if "date received" in script:
            s = int(re.search(r"set s to (\d+)", script).group(1))
            e = int(re.search(r"set e to (\d+)", script).group(1))
            rows = [
                _header_row(
                    i + 1,
                    m["id"],
                    m["age"],
                    m["sender"],
                    m["subject"],
                    read=m.get("read", "false"),
                )
                for i, m in enumerate(messages)
                if s <= i + 1 <= e
            ]
            return "".join(rows)
        # body script
        ids = [int(x) for x in re.findall(r"\{\d+, (\d+)\}", script)]
        by_id = {m["id"]: m for m in messages}
        return "".join(f"{i}{FS}{by_id[i].get('body', '')}{RS}" for i in ids)

    return run


def _msgs(n, start_id=1000):
    return [
        {
            "id": start_id - i,
            "age": i * 10,
            "sender": f"Person {i} <p{i}@example.org>",
            "subject": f"Subject {i}",
            "body": f"Body {i}",
        }
        for i in range(n)
    ]


def test_registered():
    # conftest clears registries between tests; re-register like the other
    # connector tests do.
    ConnectorRegistry.register_value("apple_mail", AppleMailConnector)
    assert ConnectorRegistry.contains("apple_mail")
    assert ConnectorRegistry.get("apple_mail").connector_id == "apple_mail"


def test_not_connected_off_macos(monkeypatch):
    monkeypatch.setattr(am.sys, "platform", "linux")
    conn = AppleMailConnector()
    assert conn.is_connected() is False
    assert list(conn.sync()) == []


def test_sync_yields_documents(darwin, monkeypatch):
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(_msgs(3), calls))
    docs = list(AppleMailConnector().sync())
    assert [d.doc_id for d in docs] == [
        "apple_mail:1000",
        "apple_mail:999",
        "apple_mail:998",
    ]
    assert docs[0].source == "apple_mail"
    assert docs[0].doc_type == "email"
    assert docs[0].title == "Subject 0"
    assert docs[0].content == "Body 0"
    assert docs[0].metadata["account"] == "Exchange"


def test_header_chunks_are_capped_at_25(darwin, monkeypatch):
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(_msgs(60), calls))
    docs = list(AppleMailConnector(max_messages=60, max_bodies=0).sync())
    assert len(docs) == 60
    header_calls = [c for c in calls if "date received" in c]
    assert len(header_calls) == 3
    for c in header_calls:
        s = int(re.search(r"set s to (\d+)", c).group(1))
        e = int(re.search(r"set e to (\d+)", c).group(1))
        assert e - s + 1 <= 25


def test_bodies_batched_and_capped(darwin, monkeypatch):
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(_msgs(30), calls))
    docs = list(AppleMailConnector(max_messages=30, max_bodies=12).sync())
    body_calls = [c for c in calls if "content of m" in c]
    assert len(body_calls) == 3  # 5 + 5 + 2
    for c in body_calls:
        assert len(re.findall(r"\{\d+, \d+\}", c)) <= 5
    with_body = [d for d in docs if d.content.startswith("Body")]
    assert len(with_body) == 12
    # The rest fall back to subject-only content.
    assert docs[-1].content == docs[-1].title


def test_since_stops_early(darwin, monkeypatch):
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(_msgs(10), calls))
    since = datetime.now().astimezone() - timedelta(minutes=35)
    docs = list(AppleMailConnector(max_bodies=0).sync(since=since))
    # ages 0,10,20,30 are inside the window
    assert len(docs) == 4


def test_cursor_stops_at_last_seen_id(darwin, monkeypatch):
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(_msgs(10), calls))
    conn = AppleMailConnector(max_bodies=0)
    first = list(conn.sync())
    assert conn.sync_status().cursor == "1000"
    assert len(first) == 10
    again = list(conn.sync(cursor=conn.sync_status().cursor))
    assert again == []


def test_one_time_code_subjects_skipped(darwin, monkeypatch):
    msgs = _msgs(2)
    msgs[0]["subject"] = "Your verification code"
    msgs[0]["body"] = "Code: 123456"
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(msgs, calls))
    docs = list(AppleMailConnector().sync())
    assert [d.title for d in docs] == ["Subject 1"]
    assert all("123456" not in d.content for d in docs)
    # The code message's body was never requested.
    body_calls = [c for c in calls if "content of m" in c]
    assert all("{1, 1000}" not in c for c in body_calls)


def test_error_with_no_mail_is_raised_and_reported(darwin, monkeypatch):
    """A failure that yields nothing must not look like an empty inbox."""

    def boom(script, timeout=0):
        raise am.AppleMailError("Mail is busy")

    monkeypatch.setattr(am, "_run_osascript", boom)
    conn = AppleMailConnector()
    with pytest.raises(am.AppleMailError, match="Mail is busy"):
        list(conn.sync())
    status = conn.sync_status()
    assert status.state == "error"
    assert "Mail is busy" in status.error


def test_partial_results_kept_when_bodies_fail(darwin, monkeypatch):
    msgs = _msgs(3)
    good = _fake_mail(msgs, [])

    def flaky(script, timeout=0):
        if "content of m" in script:
            raise am.AppleMailError("Mail is busy")
        return good(script)

    monkeypatch.setattr(am, "_run_osascript", flaky)
    conn = AppleMailConnector()
    docs = list(conn.sync())
    assert len(docs) == 3
    assert docs[0].content == docs[0].title  # subject-only fallback
    assert conn.sync_status().state == "error"


def test_time_budget_stops_fetching_and_returns_what_it_has(darwin, monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(am.time, "monotonic", lambda: clock["t"])
    inner = _fake_mail(_msgs(100), [])

    def slow(script, timeout=0):
        clock["t"] += 20.0  # every Mail call "takes" 20 s
        return inner(script)

    monkeypatch.setattr(am, "_run_osascript", slow)
    conn = AppleMailConnector(max_messages=100, max_bodies=0, time_budget=65)
    docs = list(conn.sync())
    # One own-address lookup plus two header calls (25 each) fit in 65 s;
    # a third header call would not.
    assert len(docs) == 50
    assert clock["t"] <= 65


def test_bodies_skipped_when_little_time_left(darwin, monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(am.time, "monotonic", lambda: clock["t"])
    calls: list = []
    inner = _fake_mail(_msgs(10), calls)

    def slow(script, timeout=0):
        clock["t"] += 30.0
        return inner(script)

    monkeypatch.setattr(am, "_run_osascript", slow)
    docs = list(AppleMailConnector(max_bodies=5, time_budget=45).sync())
    assert len(docs) == 10
    assert not [c for c in calls if "content of m" in c]


def test_run_osascript_timeout(monkeypatch):
    def raise_timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd="osascript", timeout=58)

    monkeypatch.setattr(am.subprocess, "run", raise_timeout)
    with pytest.raises(am.AppleMailError, match="did not respond"):
        am._run_osascript("return 1")


def test_run_osascript_permission_denied(monkeypatch):
    proc = subprocess.CompletedProcess(
        args=[], returncode=1, stdout="", stderr="Not authorized (-1743)"
    )
    monkeypatch.setattr(am.subprocess, "run", lambda *a, **k: proc)
    with pytest.raises(am.AppleMailError, match="Automation"):
        am._run_osascript("return 1")


@pytest.mark.parametrize("bad", ['Ex"change', "Ex\\change", "", "a\nb"])
def test_rejects_unsafe_account_names(bad):
    with pytest.raises(ValueError):
        AppleMailConnector(account=bad)
    with pytest.raises(ValueError):
        AppleMailConnector(mailbox=bad)


def test_scripts_are_read_only():
    """No AppleScript verb that changes mail state may appear in any script."""
    forbidden = [
        r"\bsend\b",
        r"\breply\b",
        r"\bforward\b",
        r"\bdelete\b",
        r"\bmove\b",
        r"\bmake new\b",
        r"set read status",
        r"set flagged",
        r"set junk",
        r"\bsave\b",
        r"set mailbox of",
    ]
    for script in (am._HEADER_SCRIPT, am._BODY_SCRIPT):
        for pattern in forbidden:
            assert not re.search(pattern, script, re.IGNORECASE), pattern


def test_digest_labels_exchange_separately():
    from openjarvis.connectors._stubs import Document
    from openjarvis.tools.digest_collect import _FORMATTERS

    doc = Document(
        doc_id="apple_mail:1",
        source="apple_mail",
        doc_type="email",
        content="x",
        title="Draw request",
        author="Jane <j@example.org>",
    )
    line = _FORMATTERS["apple_mail"](doc)
    assert line.startswith("[exchange]")
    assert "Draw request" in line


def test_defaults_fit_the_digest_budget():
    conn = AppleMailConnector()
    assert conn._max_messages == 40
    assert conn._max_bodies == 25
    assert conn._time_budget <= 170  # digest_collect allows 200 s


def test_automatic_replies_and_responses_are_dropped(darwin, monkeypatch):
    msgs = _msgs(5)
    msgs[0]["subject"] = "Automatic reply: CSA Ft Smith"
    msgs[1]["subject"] = "Accepted: CED Collaboration Meeting"
    msgs[2]["subject"] = "[EXTERNAL SOURCE] Out of Office until Monday"
    msgs[3]["subject"] = "Accepted offer for 12 Main St"  # real mail: keep
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(msgs, calls))
    docs = list(AppleMailConnector().sync())
    assert [d.title for d in docs] == ["Accepted offer for 12 Main St", "Subject 4"]


def test_external_tag_removed_from_title(darwin, monkeypatch):
    msgs = _msgs(1)
    msgs[0]["subject"] = "[EXTERNAL SOURCE] Draw request #7"
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(msgs, calls))
    (doc,) = list(AppleMailConnector().sync())
    assert doc.title == "Draw request #7"
    assert doc.metadata["external"] is True


def test_unread_and_human_mail_get_bodies_first(darwin, monkeypatch):
    msgs = _msgs(6)
    for m in msgs:
        m["read"] = "true"
    msgs[4]["read"] = "false"  # unread, older
    msgs[0]["sender"] = "No Reply <no-reply@vendor.com>"  # newest but automated
    calls: list = []
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(msgs, calls))
    docs = list(AppleMailConnector(max_bodies=2).sync())
    with_body = [d.title for d in docs if d.content.startswith("Body")]
    # Unread first, then the newest non-automated message; automated one last.
    assert with_body == ["Subject 1", "Subject 4"]


def test_body_cleaning_removes_quotes_banners_and_whitespace():
    raw = (
        "CAUTION: This email originated from outside the organization.\n"
        "Hi Robert,\n\nCan you approve draw #7 by Friday?   Amount is $1.2M.\n\n"
        "> quoted line\n"
        "From: Someone <s@x.org>\nSent: Monday\nTo: Robert\nSubject: Re: Draw\n"
        "old thread text that must disappear"
    )
    cleaned = am._clean_body(raw)
    assert cleaned == "Hi Robert, Can you approve draw #7 by Friday? Amount is $1.2M."


def test_body_cleaning_keeps_text_when_marker_is_first():
    raw = "From: Jane <j@x.org>\nPlease see the attached closing checklist."
    assert "closing checklist" in am._clean_body(raw)


def test_body_cleaning_truncates_on_word_boundary():
    out = am._clean_body("word " * 1000, limit=50)
    assert len(out) <= 51 and out.endswith("…")


def test_digest_includes_email_text_and_unread_flag():
    from openjarvis.connectors._stubs import Document
    from openjarvis.tools.digest_collect import _FORMATTERS

    doc = Document(
        doc_id="apple_mail:2",
        source="apple_mail",
        doc_type="email",
        content="Please approve draw #7 by Friday.",
        title="Draw request",
        author="Jane <j@example.org>",
        metadata={"read": False},
    )
    line = _FORMATTERS["apple_mail"](doc)
    assert "unread" in line
    assert "Please approve draw #7 by Friday." in line
    # Subject-only fallback must not repeat the subject as "email text".
    doc.content = "Draw request"
    assert "Email text" not in _FORMATTERS["apple_mail"](doc)


def test_own_mail_is_dropped_but_thread_replies_kept(darwin, monkeypatch):
    msgs = [
        {
            "id": 5,
            "age": 5,
            "sender": "Robert Taylor <robert@hope-ec.org>",
            "subject": "RE: Agreements",
            "read": "false",
        },
        {
            "id": 4,
            "age": 30,
            "sender": "Kim Williams <kim@example.org>",
            "subject": "RE: Agreements",
            "read": "true",
        },
        {
            "id": 3,
            "age": 60,
            "sender": "Robert Taylor",
            "subject": "FW: notes",
            "read": "true",
        },
    ]
    monkeypatch.setattr(am, "_run_osascript", _fake_mail(msgs, []))
    docs = list(AppleMailConnector().sync())
    assert [d.doc_id for d in docs] == ["apple_mail:4"]


def test_own_address_lookup_failure_is_not_fatal(darwin, monkeypatch):
    msgs = [
        {"id": 2, "age": 5, "sender": "Kim <kim@example.org>", "subject": "Hi"},
        {"id": 1, "age": 9, "sender": "Me <me@hope-ec.org>", "subject": "Mine"},
    ]
    inner = _fake_mail(msgs, [])

    def run(script, timeout=0):
        if "email addresses of acc" in script:
            raise am.AppleMailError("nope")
        return inner(script, timeout)

    monkeypatch.setattr(am, "_run_osascript", run)
    plain = list(AppleMailConnector().sync())
    assert len(plain) == 2  # nothing known to filter
    manual = list(AppleMailConnector(own_addresses=["ME@hope-ec.org"]).sync())
    assert [d.doc_id for d in manual] == ["apple_mail:2"]

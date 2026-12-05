"""Digest handling of the Apple Calendar connector."""

from __future__ import annotations

from datetime import datetime

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.core.registry import ConnectorRegistry
from openjarvis.tools.digest_collect import (
    _CONNECTOR_TO_SECTION,
    _FORMATTERS,
    DigestCollectTool,
    _format_apple_calendar_section,
)


def test_apple_calendar_is_in_the_calendar_section():
    assert _CONNECTOR_TO_SECTION["apple_calendar"] == "CALENDAR"


def test_event_shows_its_start_time_not_last_modified():
    doc = Document(
        doc_id="apple_calendar:1",
        source="apple_calendar",
        doc_type="calendar_event",
        content="",
        title="Credit Committee",
        timestamp=datetime(2020, 1, 1, 8, 0),  # last-modified, years ago
        metadata={
            "start": "2026-12-07T14:30:00",
            "calendar": "Work",
            "location": "Room 4",
            "all_day": False,
        },
    )
    line = _FORMATTERS["apple_calendar"](doc)
    assert "2:30 PM" in line
    assert "8:00 AM" not in line
    assert "Credit Committee" in line and "Work" in line and "Room 4" in line


def test_all_day_event():
    doc = Document(
        doc_id="apple_calendar:2",
        source="apple_calendar",
        doc_type="calendar_event",
        content="",
        title="Holiday",
        metadata={"start": "2026-12-25T00:00:00", "all_day": True},
    )
    assert "All day" in _FORMATTERS["apple_calendar"](doc)


def test_digest_does_not_filter_calendar_by_last_modified():
    seen: dict = {}

    class FakeCalendar(BaseConnector):
        connector_id = "apple_calendar"
        display_name = "Fake"
        auth_type = "local"

        def __init__(self, **kwargs):
            seen["ctor"] = kwargs

        def is_connected(self):
            return True

        def disconnect(self):
            pass

        def sync_status(self):
            return SyncStatus()

        def sync(self, *, since=None, cursor=None):
            seen["since"] = since
            yield Document(
                doc_id="apple_calendar:9",
                source="apple_calendar",
                doc_type="calendar_event",
                content="",
                title="Standup",
                metadata={"start": "2026-12-07T09:00:00"},
            )

    ConnectorRegistry.register_value("apple_calendar", FakeCalendar)
    result = DigestCollectTool().execute(sources=["apple_calendar"], hours_back=24)
    assert seen["since"] is None
    assert seen["ctor"] == {"days_ahead": 2, "days_behind": 0}
    assert "Standup" in result.content
    assert "=== CALENDAR ===" in result.content


def test_digest_tool_allows_slow_mail():
    assert DigestCollectTool().spec.timeout_seconds >= 170


def _ev(i, title, start, all_day=False):
    return Document(
        doc_id=f"apple_calendar:{i}",
        source="apple_calendar",
        doc_type="calendar_event",
        content="",
        title=title,
        metadata={"start": start, "all_day": all_day},
    )


def test_section_groups_by_day_and_separates_deadlines():
    now = datetime(2026, 12, 5, 9, 0)
    docs = [
        _ev(1, "Charter School Performance Alignment", "2026-12-13T10:00:00"),
        _ev(2, "Game", "2026-12-05T15:00:00"),
        _ev(3, "Annual Compliance Training due", "2026-12-15T00:00:00", True),
        _ev(4, "Text Lisa", "2026-12-13T21:00:00"),
        _ev(5, "Focus time", "2026-12-13T13:00:00"),
    ]
    lines = _format_apple_calendar_section(docs, now=now)
    text = "\n".join(lines)
    assert lines[0].startswith("[calendar] Today")
    # Timed events within a day are in time order.
    assert text.index("10:00 AM") < text.index("1:00 PM") < text.index("9:00 PM")
    # The deadline sits under its own date, labelled, not among Dec 13's events.
    assert "Tuesday, December 15" in text
    assert "All-day / deadlines (not timed events): Annual Compliance" in text
    dec13 = text.split("Sunday, December 13")[1].split("Tuesday")[0]
    assert "Annual Compliance" not in dec13

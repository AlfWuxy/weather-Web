import csv
import re
from datetime import date, timedelta
from pathlib import Path

from core.status_content import NO_GO, ONE_LINE_ZH, PROTOTYPE, UNVERIFIED, VERIFIED
from scripts import cooling_verify
from services import action_events, cooling_service
from utils.parsers import parse_date, safe_json_loads


ROOT = Path(__file__).resolve().parents[1]


def test_action_event_dictionary_is_frozen():
    stages = (
        "delivered", "seen", "understood", "action_selected", "self_reported",
        "help_requested", "help_acknowledged", "caregiver_verified", "closed",
    )
    assert action_events.STAGES == stages
    assert action_events.ALLOWED_ACTORS == {
        "delivered": {"system", "caregiver"},
        "seen": {"system"},
        "understood": {"elder"},
        "action_selected": {"elder"},
        "self_reported": {"elder"},
        "help_requested": {"elder"},
        "help_acknowledged": {"caregiver", "community"},
        "caregiver_verified": {"caregiver"},
        "closed": {"caregiver", "community"},
    }
    assert action_events.REQUIRED_PREDECESSORS == {
        "delivered": None,
        "seen": None,
        "understood": {"seen"},
        "action_selected": {"seen", "understood"},
        "self_reported": {"seen", "understood", "action_selected"},
        "help_requested": {"seen", "understood", "action_selected"},
        "help_acknowledged": {"help_requested"},
        "caregiver_verified": set(stages[:-1]),
        "closed": {"caregiver_verified", "help_acknowledged"},
    }
    assert action_events.ALLOWED_CHANNELS == {
        "web_shortcode", "web_token", "elder_mode", "miniprogram", "wxpusher", "manual",
    }
    assert action_events.META_WHITELIST == {
        "teachback_action_id", "verified_without_self_report", "misclick_suspect",
    }
    assert action_events.IDEMPOTENCY_WINDOW == action_events.MISCLICK_WINDOW == timedelta(seconds=60)


def test_cooling_codes_and_ledger_header_are_frozen():
    amenities = ("ac", "water", "seats", "toilet", "step_free", "shade")
    assert cooling_service.AMENITY_KEYS == amenities
    assert cooling_service.FEEDBACK_CODES == {"reachable", "need_ride", "closed", "not_found"}
    assert cooling_service.VERIFY_METHODS == {"phone", "onsite", "official_doc"}
    assert cooling_service.OPEN_DURING_ALERT_CODES == {"yes", "no", "unknown", "conditional"}
    assert cooling_service.ALERT_OPEN_NOTE_CODES == {"same_hours", "extended", "closed_on_alert", "staff_dependent"}
    assert cooling_service.TRANSPORT_CODES == {"walkable", "bus", "ride_needed", "unknown"}
    assert cooling_service.VERIFY_ROLES == {"student", "community", "admin"}
    assert cooling_verify.RESULT_CODES == {"verified", "unverified", "closed", "relocated"}
    assert cooling_verify.NOTE_CODES == {"ok", "no_answer", "wrong_number", "hours_changed", "relocated", "refused"}
    assert cooling_verify.LEDGER_HEADER == [
        "verified_at", "resource_id", "resource_type", "township", "method", "open_during_alert",
        "alert_open_note_code", *amenities, "transport_need", "result_code", "notes_code",
    ]


def test_research_csv_headers_and_heat_threshold():
    with (ROOT / "data/duchang_2024_heat_days.csv").open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        assert reader.fieldnames == ["date", "tmax", "tmin", "feels_like_max"]
        rows = list(reader)
    assert rows and all(float(row["tmax"]) >= 35.0 for row in rows)

    with (ROOT / "docs/research/usability_log_template.csv").open(encoding="utf-8", newline="") as stream:
        assert next(csv.reader(stream)) == [
            "session_id", "date", "volunteer_role", "script_version", "scenario", "channel",
            "task", "completed", "seconds", "teachback_correct", "misclick", "refusal_code", "revision_note_code",
        ]


def test_claim_limitations_have_chinese_copy():
    cjk = re.compile(r"[\u4e00-\u9fff]")
    assert cjk.search(ONE_LINE_ZH)
    assert cjk.search(action_events.LIMITATION_SENTENCE)
    for bucket in (VERIFIED, PROTOTYPE, UNVERIFIED, NO_GO):
        assert bucket
        assert all(cjk.search(f"{item['label']} {item['note']}") for item in bucket)


def test_parse_failures_preserve_missing_values():
    sentinel = object()
    assert safe_json_loads("{broken", sentinel) is sentinel
    assert all(parse_date(value) is None for value in (None, "", "2024/07/21", "2024-02-30"))
    assert parse_date("2024-07-21") == date(2024, 7, 21)

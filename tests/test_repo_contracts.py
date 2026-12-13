# -*- coding: utf-8 -*-
"""可机检仓库边界、冻结字典与契约测试（替代散文式规则）。"""
from __future__ import annotations

import csv
from datetime import date, timedelta
import json
from pathlib import Path
import re

from core.db_models import FamilyMember, Pair, User
from core.metric_explanations import METRIC_EXPLANATION_GROUPS
from core.security import hash_short_code
from core.status_content import (
    ENGLISH_SUMMARY,
    FORBIDDEN_TERMS,
    NO_GO,
    ONE_LINE_ZH,
    PROTOTYPE,
    STAGES,
    UNVERIFIED,
    VERIFIED,
)
from core.time_utils import today_local, utcnow
from scripts import cooling_verify, repo_lint
from services import action_events, cooling_service
from utils.parsers import parse_date, safe_json_loads

ROOT_DIR = Path(__file__).resolve().parents[1]


def test_repo_lint_ci_passes():
    assert repo_lint.run_ci_checks(ROOT_DIR) == []


def test_commit_msg_validator_rejects_vague_and_accepts_conventional():
    assert repo_lint.check_commit_message("feat: 新增避暑资源核验字段") == []
    assert repo_lint.check_commit_message("fix(mp_api): 校验待处理列表权限") == []
    assert repo_lint.check_commit_message("Merge branch 'main'") == []
    assert repo_lint.check_commit_message("update")
    assert repo_lint.check_commit_message("feat: update")
    assert repo_lint.check_commit_message("misc: test")
    assert repo_lint.check_commit_message("")


def test_action_event_dictionary_is_frozen():
    assert action_events.STAGES == (
        "delivered",
        "seen",
        "understood",
        "action_selected",
        "self_reported",
        "help_requested",
        "help_acknowledged",
        "caregiver_verified",
        "closed",
    )
    assert set(action_events.ALLOWED_ACTORS) == set(action_events.STAGES)
    assert set(action_events.REQUIRED_PREDECESSORS) == set(action_events.STAGES)
    assert action_events.ALLOWED_CHANNELS == frozenset({
        "web_shortcode",
        "web_token",
        "elder_mode",
        "miniprogram",
        "wxpusher",
        "manual",
    })
    assert action_events.META_WHITELIST == frozenset({
        "teachback_action_id",
        "verified_without_self_report",
        "misclick_suspect",
    })
    assert action_events.IDEMPOTENCY_WINDOW == timedelta(seconds=60)
    assert action_events.MISCLICK_WINDOW == timedelta(seconds=60)


def test_status_content_and_transparency_order_contract(client):
    assert len(ENGLISH_SUMMARY) == 3
    for line in ENGLISH_SUMMARY:
        assert 20 <= len(line) <= 160
    assert STAGES == ("basic", "feasibility", "efficacy", "effectiveness", "impact")
    assert len(FORBIDDEN_TERMS) >= 5
    assert METRIC_EXPLANATION_GROUPS[0]["id"] == "heat-action"

    body = client.get("/transparency").get_data(as_text=True)
    assert body.index('id="understood-rate"') < body.index('id="ml-attention-score"')
    assert body.index('id="self-report-rate"') < body.index('id="community-risk-index"')


def test_cooling_closed_code_sets_are_frozen():
    assert cooling_service.AMENITY_KEYS == ("ac", "water", "seats", "toilet", "step_free", "shade")
    assert cooling_service.FEEDBACK_CODES == frozenset({"reachable", "need_ride", "closed", "not_found"})
    assert cooling_service.VERIFY_METHODS == frozenset({"phone", "onsite", "official_doc"})
    assert cooling_service.OPEN_DURING_ALERT_CODES == frozenset({"yes", "no", "unknown", "conditional"})
    assert cooling_service.ALERT_OPEN_NOTE_CODES == frozenset({
        "same_hours",
        "extended",
        "closed_on_alert",
        "staff_dependent",
    })
    assert cooling_service.TRANSPORT_CODES == frozenset({"walkable", "bus", "ride_needed", "unknown"})
    assert cooling_service.VERIFY_ROLES == frozenset({"student", "community", "admin"})
    assert cooling_verify.RESULT_CODES == frozenset({"verified", "unverified", "closed", "relocated"})
    assert cooling_verify.NOTE_CODES == frozenset({
        "ok",
        "no_answer",
        "wrong_number",
        "hours_changed",
        "relocated",
        "refused",
    })


def test_structured_csv_schemas_are_valid():
    heat_days = ROOT_DIR / "data" / "duchang_2024_heat_days.csv"
    with heat_days.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) >= 20
    assert {"date", "tmax", "tmin"}.issubset(rows[0].keys())
    for row in rows:
        assert float(row["tmax"]) >= 35.0

    usability = ROOT_DIR / "docs" / "research" / "usability_log_template.csv"
    with usability.open("r", encoding="utf-8", newline="") as handle:
        header = next(csv.reader(handle))
    assert header == [
        "session_id",
        "date",
        "volunteer_role",
        "script_version",
        "scenario",
        "channel",
        "task",
        "completed",
        "seconds",
        "teachback_correct",
        "misclick",
        "refusal_code",
        "revision_note_code",
    ]


def test_repo_lint_catches_broken_metric_source_and_recurring_patterns(tmp_path):
    """验证 repo_lint 可阻断失效文档引用及复现型不良模式。"""
    # 1. core/metric_explanations.py 引用不存在的 docs/ 或 services/ 路径应报错
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "metric_explanations.py").write_text(
        'METRIC = {"source_file": "docs/gis/missing.md; services/missing.py"}\n',
        encoding="utf-8",
    )
    metric_errs = repo_lint.check_metric_source_files(tmp_path)
    assert any("docs/gis/missing.md" in err for err in metric_errs)
    assert any("services/missing.py" in err for err in metric_errs)

    # 2. 核心蓝图路由缺少 docstring 或私自过滤 Pair.is_test 应报错
    (tmp_path / "blueprints").mkdir()
    (tmp_path / "blueprints" / "analysis.py").write_text(
        "@bp.route('/x')\ndef no_doc():\n    return Pair.query.filter(Pair.is_test.is_(False))\n",
        encoding="utf-8",
    )
    route_errs = repo_lint.check_route_docstrings_and_filters(tmp_path)
    assert any("缺少 docstring" in err for err in route_errs)
    assert any("Pair.is_test" in err for err in route_errs)

    # 3. 禁止使用 .format_map() 或非白名单 .format(**kwargs)
    (tmp_path / "core" / "bad_fmt.py").write_text(
        'def r(t, c):\n    return t.format(**c), t.format_map(c)\n',
        encoding="utf-8",
    )
    fmt_errs = repo_lint.check_unsafe_string_formatting(tmp_path)
    assert len(fmt_errs) == 2


def test_empty_window_action_funnel_and_cooling_gaps_contract(app, db_session):
    """回归防线：空时间窗与零配对下漏斗及避暑缺口统计不崩溃且比例为空。"""
    with app.app_context():
        day = today_local()
        funnel = action_events.funnel(day - timedelta(days=6), day)
        assert funnel["denominator"] == 0
        assert funnel["unknown_count"] == 0
        assert funnel["event_count"] == 0

        gaps = cooling_service.resource_gaps(day)
        assert gaps["summary"]["verified_count"] == 0
        assert gaps["summary"]["verified_within_7d_ratio"] == 0.0
        assert gaps["summary"]["households_with_one_viable_option_ratio"] is None


def test_action_event_strips_extra_non_whitelist_meta_keys(app, db_session):
    """回归防线：ActionEvent 写入仅保留白名单 meta 键，剔除多余自由字段。"""
    with app.app_context():
        user = User(username="contract_meta_u", role="user")
        user.set_password("pw")
        db_session.add(user)
        db_session.flush()
        member = FamilyMember(user_id=user.id, name="测试姓名", relation="母亲", created_at=utcnow())
        db_session.add(member)
        db_session.flush()
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            member_id=member.id,
            elder_code="elder-meta-1",
            short_code="91000001",
            short_code_hash=hash_short_code("91000001"),
            status="active",
            is_test=False,
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db_session.add(pair)
        db_session.commit()

        action_events.record_event(pair, "seen", "system", "web_shortcode")
        event = action_events.record_event(
            pair,
            "action_selected",
            "elder",
            "web_shortcode",
            action_id="shade",
            meta={
                "teachback_action_id": "shade",
                "phone": "synthetic-contact",
                "elder_name": "测试姓名",
                "free_text": "不应保留",
            },
        )
        stored = json.loads(event.meta_json)
        assert set(stored.keys()).issubset(action_events.META_WHITELIST)
        assert "synthetic-contact" not in (event.meta_json or "")
        assert "测试姓名" not in (event.meta_json or "")


def test_active_pair_filter_and_safe_json_sentinel_contract(app, db_session):
    """回归防线：统一测试/停用配对过滤与损坏 JSON 哨兵保留契约。"""
    sentinel = object()
    assert safe_json_loads("{bad-json synthetic-invalid-contact", sentinel) is sentinel

    with app.app_context():
        u_prod = User(username="contract_prod_u", role="user")
        u_prod.set_password("pw")
        u_qa = User(username="QA_robot_u", role="user")
        u_qa.set_password("pw")
        db_session.add_all([u_prod, u_qa])
        db_session.flush()

        m = FamilyMember(user_id=u_prod.id, name="王某", relation="父亲", created_at=utcnow())
        db_session.add(m)
        db_session.flush()

        def _add_pair(user_obj, code, elder_code, *, status="active", is_test=False):
            p = Pair(
                caregiver_id=user_obj.id,
                community_code="都昌",
                location_query="都昌",
                member_id=m.id,
                elder_code=elder_code,
                short_code=code,
                short_code_hash=hash_short_code(code),
                status=status,
                is_test=is_test,
                created_at=utcnow(),
                last_active_at=utcnow(),
            )
            db_session.add(p)
            db_session.flush()
            return p

        p_ok = _add_pair(u_prod, "92000001", "elder-ok")
        p_test = _add_pair(u_prod, "92000002", "elder-test", is_test=True)
        p_qa_elder = _add_pair(u_prod, "92000003", "QA_sim_elder")
        p_qa_user = _add_pair(u_qa, "92000004", "elder-qa-user")
        p_inactive = _add_pair(u_prod, "92000005", "elder-archived", status="archived")
        db_session.commit()

        active_ids = action_events.active_analysis_pair_ids(include_test=False)
        assert p_ok.id in active_ids
        assert p_test.id not in active_ids
        assert p_qa_elder.id not in active_ids
        assert p_qa_user.id not in active_ids
        assert p_inactive.id not in active_ids


def test_claim_notices_contain_chinese_and_parse_date_contract():
    """回归防线：声明边界须含中文提示，日期解析对空/坏输入返回 None。"""
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    assert cjk_re.search(ONE_LINE_ZH)
    assert cjk_re.search(action_events.LIMITATION_SENTENCE)
    for bucket in (VERIFIED, PROTOTYPE, UNVERIFIED, NO_GO):
        assert bucket
        for item in bucket:
            assert cjk_re.search(json.dumps(item, ensure_ascii=False))

    assert parse_date("2026-07-15") == date(2026, 7, 15)
    assert parse_date("") is None
    assert parse_date(None) is None
    assert parse_date("2026/07/15") is None

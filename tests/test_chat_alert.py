"""แจ้งเตือน LINE / Telegram (core/chat_alert.py, core/chat_send.py)"""
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import core.chat_alert as ca
from core.chat_send import ChatError, LineQuotaFull, parse_telegram_chats
from core.db import Base
from core.models import Alert, AlertLevel, Setting

NOW = datetime(2026, 11, 16, 7, 0)  # 14:00 น. เวลาไทย


def make_db(routes=None, line=True, tg=True, status=None, **cfg):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = Session(engine)
    value = {
        "enabled": True, "delay_min": 5, "routes": routes or ca.ALL_BOTH, **cfg,
        "line": {"enabled": line, "token_enc": "enc", "to": "C123"},
        "telegram": {"enabled": tg, "token_enc": "enc", "chat_id": "-100"},
    }
    db.add(Setting(key=ca.CHAT_ALERT_KEY, value=value))
    if status:
        db.add(Setting(key=ca.CHAT_STATUS_KEY, value=status))
    db.flush()
    ca.reset_retry()
    return db


def alert(db, kind="connection", minutes_ago=10):
    a = Alert(level=AlertLevel.ERROR, source=f"camera:1:{kind}", message=f"กล้อง X {kind}", created_at=NOW - timedelta(minutes=minutes_ago))
    db.add(a)
    db.flush()
    return a


class Out:
    def __init__(self, line_error=None, tg_error=None, cost=15):
        self.line, self.tg = [], []
        self.line_error, self.tg_error, self.cost = line_error, tg_error, cost

    def senders(self):
        def line(text):
            if self.line_error:
                raise self.line_error
            self.line.append(text)

        def tg(text):
            if self.tg_error:
                raise self.tg_error
            self.tg.append(text)

        return {"line": line, "telegram": tg, "line_cost": lambda: self.cost}


def run(db, out):
    return ca.process_chat_alert(db, NOW, out.senders(), "https://x/admin/alerts")


# ---------- pure ----------

def test_plan_channels_routes_and_fallback():
    assert ca.plan_channels("both", True, True, False, True) == {"line", "telegram"}
    assert ca.plan_channels("line", True, True, False, True) == {"line"}
    assert ca.plan_channels("telegram", True, True, False, True) == {"telegram"}
    assert ca.plan_channels("off", True, True, False, True) == set()
    # LINE เต็มโควตา → Telegram แทน (ถ้าเปิด)
    assert ca.plan_channels("line", True, True, True, True) == {"telegram"}
    assert ca.plan_channels("line", True, True, True, False) == set()
    # ยังไม่ได้ตั้ง Telegram → ส่งได้แค่ LINE
    assert ca.plan_channels("both", True, False, False, True) == {"line"}


def test_build_text_and_limit_items():
    items = [{"kind_label": "กล้องขาดการเชื่อมต่อ", "message": f"กล้อง {i}", "started": "16/11/2569 14:00 น."} for i in range(20)]
    text = ca.build_text(items, [], "https://x/admin/alerts")
    assert text.startswith(ca.HEADER)
    assert "แจ้งเตือนใหม่ 20 เรื่อง" in text and "…และอีก 5 เรื่อง" in text
    assert text.endswith("ดูรายละเอียด: https://x/admin/alerts")


def test_roll_usage_moves_month():
    usage = {"month": "2026-10", "line": {"connection": 30}, "line_total": 30}
    rolled = ca.roll_usage(usage, "2026-11")
    assert rolled["line"] == {} and rolled["prev_line"] == {"connection": 30} and rolled["prev_line_total"] == 30
    assert ca.roll_usage(rolled, "2026-11")["prev_line_total"] == 30


def test_quota_warning_once_per_month():
    cfg = ca.load_chat_alert(make_db(warn_pct=80))
    assert ca.quota_warning(cfg, {"limit": 300, "used": 200}, "2026-11") is None
    assert "80%" in ca.quota_warning(cfg, {"limit": 300, "used": 240}, "2026-11")
    assert ca.quota_warning(cfg, {"limit": 300, "used": 299, "warned_month": "2026-11"}, "2026-11") is None
    assert ca.quota_warning(cfg, {"limit": None, "used": 999}, "2026-11") is None


def test_parse_telegram_chats_unique_latest_first():
    data = {"result": [
        {"message": {"chat": {"id": -100, "title": "ทีมลานจอด", "type": "group"}}},
        {"my_chat_member": {"chat": {"id": 55, "first_name": "สมชาย", "type": "private"}}},
        {"message": {"chat": {"id": -100, "title": "ทีมลานจอด", "type": "group"}}},
    ]}
    assert parse_telegram_chats(data) == [
        {"id": "-100", "name": "ทีมลานจอด", "type": "group"},
        {"id": "55", "name": "สมชาย", "type": "private"},
    ]


def test_load_defaults_and_bad_route():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = Session(engine)
    db.add(Setting(key=ca.CHAT_ALERT_KEY, value={"routes": {"connection": "xx"}}))
    cfg = ca.load_chat_alert(db)
    assert cfg["enabled"] is False and cfg["routes"] == ca.RECOMMENDED


# ---------- process ----------

def test_waits_delay_then_sends_both_once_and_counts_usage():
    db = make_db()
    a = alert(db, minutes_ago=2)
    out = Out()
    assert run(db, out)["reason"] == "nothing"
    a.created_at = NOW - timedelta(minutes=6)
    result = run(db, out)
    assert result["channels"] == ["line", "telegram"]
    assert len(out.line) == 1 and len(out.tg) == 1
    assert a.chat_sent_at == NOW
    usage = ca.load_usage(db, NOW)
    assert usage["line"] == {"connection": 15} and usage["line_total"] == 15 and usage["telegram"] == {"connection": 1}
    assert run(db, out)["reason"] == "nothing"  # ไม่ส่งซ้ำ


def test_route_per_kind_and_resolved():
    db = make_db(routes={**ca.RECOMMENDED})
    moved = alert(db, "moved")
    out = Out()
    run(db, out)
    assert out.line == [] and len(out.tg) == 1  # moved = Telegram อย่างเดียว
    moved.resolved_at = NOW
    run(db, out)
    assert len(out.tg) == 2 and "กลับมาปกติ 1 เรื่อง" in out.tg[1]
    assert moved.chat_resolved_sent_at == NOW


def test_acknowledged_by_staff_not_sent_as_resolved():
    db = make_db()
    a = alert(db)
    out = Out()
    run(db, out)
    a.resolved_at, a.resolved_by = NOW, 1
    assert run(db, out)["reason"] == "nothing"
    assert a.chat_resolved_sent_at == NOW and len(out.line) == 1


def test_line_full_from_status_goes_to_telegram_with_note():
    db = make_db(routes={**ca.ALL_BOTH, "connection": "line"}, status={"limit": 300, "used": 300})
    alert(db)
    out = Out()
    run(db, out)
    assert out.line == [] and "LINE เต็มโควตา" in out.tg[0]


def test_line_429_falls_back_to_telegram():
    db = make_db(routes={**ca.ALL_BOTH, "connection": "line"})
    a = alert(db)
    out = Out(line_error=LineQuotaFull("full", 429))
    result = run(db, out)
    assert result["channels"] == ["telegram"] and len(out.tg) == 1
    assert a.chat_sent_at == NOW


def test_all_channels_fail_retry_later_without_marking():
    db = make_db()
    a = alert(db)
    out = Out(line_error=ChatError("x"), tg_error=ChatError("y"))
    assert run(db, out)["reason"] == "error"
    assert a.chat_sent_at is None
    assert run(db, Out())["reason"] == "retry_wait"


def test_quota_warning_returned_once():
    db = make_db(status={"limit": 100, "used": 70}, warn_pct=80)
    alert(db)
    first = run(db, Out(cost=15))
    assert "quota_warning" in first
    alert(db, "no_parking")
    assert "quota_warning" not in run(db, Out(cost=15))


def test_mark_backlog_and_disabled():
    db = make_db()
    a = alert(db)
    assert ca.mark_backlog(db, NOW) == 1 and a.chat_sent_at == NOW
    db2 = make_db(enabled=False)
    alert(db2)
    assert run(db2, Out())["reason"] == "disabled"


def test_remember_line_source_keeps_latest_ten():
    db = make_db()
    for i in range(12):
        ca.remember_line_source(db, {"type": "group", "groupId": f"C{i}"}, NOW)
    ca.remember_line_source(db, {"type": "group", "groupId": "C5"}, NOW)
    items = db.get(Setting, ca.LINE_SEEN_KEY).value["items"]
    assert len(items) == 10 and items[0]["id"] == "C5" and len({i["id"] for i in items}) == 10


# ---------- API ตั้งค่า + webhook ----------

def _api_db(monkeypatch):
    from cryptography.fernet import Fernet

    from core.config import get_settings

    monkeypatch.setenv("FERNET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return Session(engine)


def test_api_saves_encrypted_tokens_and_never_returns_them(monkeypatch):
    import pytest
    from fastapi import HTTPException

    from core.models import AuditLog
    from web.deps import CurrentUser
    from web.routers import chat_alert as api

    db = _api_db(monkeypatch)
    admin = CurrentUser(id=1, username="admin", role="admin", permissions=[], site_ids=None)
    line_token, tg_token = "L" * 120, "123456:" + "T" * 35
    body = api.ChatAlertIn(enabled=True, line={"enabled": True, "to": "C" + "a" * 32, "token": line_token, "secret": "b" * 32},
                           telegram={"enabled": True, "chat_id": "-1001234", "token": tg_token})
    out = api.put_chat_alert(body, db=db, admin=admin)
    raw = str(db.get(Setting, ca.CHAT_ALERT_KEY).value) + str(out) + str([a.detail for a in db.query(AuditLog)])
    assert line_token not in raw and tg_token not in raw and "b" * 32 not in raw
    assert out["line"]["has_token"] and out["line"]["has_secret"] and out["telegram"]["has_token"]
    assert out["line_ready"] and out["telegram_ready"]
    assert ca._token(db.get(Setting, ca.CHAT_ALERT_KEY).value["line"]["token_enc"]) == line_token
    # บันทึกซ้ำโดยไม่ส่ง Token = คงของเดิม
    out = api.put_chat_alert(api.ChatAlertIn(enabled=True, line={"enabled": True, "to": "C" + "a" * 32}), db=db, admin=admin)
    assert out["line"]["has_token"]
    with pytest.raises(HTTPException):
        api.put_chat_alert(api.ChatAlertIn(line={"to": "group-1"}), db=db, admin=admin)


def test_line_webhook_signature():
    import base64
    import hashlib
    import hmac

    from web.routers.line_webhook import valid_signature

    body = b'{"events":[]}'
    sig = base64.b64encode(hmac.new(b"s" * 32, body, hashlib.sha256).digest()).decode()
    assert valid_signature("s" * 32, body, sig)
    assert not valid_signature("s" * 32, body + b" ", sig)
    assert not valid_signature("s" * 32, body, "")

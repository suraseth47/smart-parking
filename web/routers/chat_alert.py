"""ตั้งค่าระบบ → LINE / Telegram (core/chat_alert.py) — Admin เท่านั้น

Token / Channel secret ไม่ส่งกลับหน้าเว็บ (บอกแค่ว่ามีบันทึกไว้) และไม่ลงประวัติการใช้งาน
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core import chat_alert as ca
from core.chat_send import ChatError, telegram_recent_chats
from core.db import get_db
from core.models import AuditLog
from core.security import encrypt_camera_password
from web.deps import CurrentUser, require_admin, verify_csrf

router = APIRouter(prefix="/api/admin/settings/chat-alert", tags=["settings"])

LINE_ID_RE = re.compile(r"^[CRU][0-9a-f]{32}$")
TG_CHAT_RE = re.compile(r"^(-?\d{1,20}|@[A-Za-z0-9_]{5,32})$")
TOKEN_RE = re.compile(r"^\S{20,400}$")
Route = Literal["both", "line", "telegram", "off"]


class LineIn(BaseModel):
    enabled: bool = False
    to: str = ""
    token: str | None = None  # ว่าง = คงเดิม
    clear_token: bool = False
    secret: str | None = None
    clear_secret: bool = False


class TelegramIn(BaseModel):
    enabled: bool = False
    chat_id: str = ""
    token: str | None = None
    clear_token: bool = False


class ChatAlertIn(BaseModel):
    enabled: bool = False
    delay_min: int = Field(5, ge=0, le=120)
    routes: dict[str, Route] = {}
    fallback: bool = True
    warn_pct: int = Field(80, ge=1, le=100)
    warn_emails: str = ""
    line: LineIn = LineIn()
    telegram: TelegramIn = TelegramIn()


class TestIn(BaseModel):
    channel: Literal["line", "telegram"]


def _base_url(db: Session) -> str | None:
    from web.mail_config import get_invite_base_url

    base = get_invite_base_url(db)
    return base.rstrip("/") if base else None


def _out(db: Session) -> dict:
    from web.mail_config import smtp_source

    cfg = ca.load_chat_alert(db)
    status = ca._setting(db, ca.CHAT_STATUS_KEY)
    usage = ca.load_usage(db, datetime.utcnow())
    base = _base_url(db)
    return {
        "enabled": cfg["enabled"], "delay_min": cfg["delay_min"], "routes": cfg["routes"], "fallback": cfg["fallback"],
        "warn_pct": cfg["warn_pct"], "warn_emails": "\n".join(cfg["warn_emails"]),
        "kind_labels": ca.KINDS, "recommended": ca.RECOMMENDED,
        "line": {"enabled": bool(cfg["line"].get("enabled")), "to": cfg["line"].get("to") or "",
                 "has_token": bool(cfg["line"].get("token_enc")), "has_secret": bool(cfg["line"].get("secret_enc"))},
        "telegram": {"enabled": bool(cfg["telegram"].get("enabled")), "chat_id": cfg["telegram"].get("chat_id") or "",
                     "has_token": bool(cfg["telegram"].get("token_enc"))},
        "line_ready": ca.line_ready(cfg), "telegram_ready": ca.telegram_ready(cfg),
        "status": {"limit": status.get("limit"), "used": status.get("used"), "read_at": status.get("read_at"),
                   "members": status.get("members"), "pct": ca.quota_pct(status)},
        "usage": usage,
        "line_seen": (ca._setting(db, ca.LINE_SEEN_KEY).get("items") or []),
        "webhook_url": f"{base}/api/line/webhook" if base else None,
        "smtp_ready": smtp_source(db) != "none",
    }


def _new_secret(old: str | None, new: str | None, clear: bool, label: str) -> str | None:
    if clear:
        return None
    if new:
        new = new.strip()
        if not TOKEN_RE.match(new) and label != "secret":
            raise HTTPException(422, "Token ไม่ถูกต้อง (ต้องไม่มีช่องว่าง และยาวอย่างน้อย 20 ตัว)")
        if label == "secret" and not re.match(r"^[0-9a-f]{32}$", new):
            raise HTTPException(422, "Channel secret ต้องเป็นตัวอักษร 0-9 a-f จำนวน 32 ตัว")
        return encrypt_camera_password(new)  # เข้ารหัสด้วย FERNET_KEY เหมือนรหัสกล้อง
    return old


@router.get("")
def get_chat_alert(db: Session = Depends(get_db), _admin: CurrentUser = Depends(require_admin)) -> dict:
    return _out(db)


@router.put("")
def put_chat_alert(
    data: ChatAlertIn,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(require_admin),
    _csrf: None = Depends(verify_csrf),
) -> dict:
    line_to, chat_id = data.line.to.strip(), data.telegram.chat_id.strip()
    if line_to and not LINE_ID_RE.match(line_to):
        raise HTTPException(422, "Group ID / User ID ของ LINE ต้องขึ้นต้นด้วย C, R หรือ U ตามด้วยตัวอักษร 32 ตัว")
    if chat_id and not TG_CHAT_RE.match(chat_id):
        raise HTTPException(422, "Chat ID ของ Telegram ต้องเป็นตัวเลข (กลุ่มขึ้นต้นด้วย -) หรือ @ชื่อช่อง")
    try:
        warn_emails = ca.parse_emails(data.warn_emails)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    old = ca.load_chat_alert(db)
    value = {
        "enabled": data.enabled, "delay_min": data.delay_min, "fallback": data.fallback, "warn_pct": data.warn_pct,
        "warn_emails": warn_emails,
        "routes": {k: data.routes.get(k, old["routes"][k]) for k in ca.KINDS},
        "line": {"enabled": data.line.enabled, "to": line_to,
                 "token_enc": _new_secret(old["line"].get("token_enc"), data.line.token, data.line.clear_token, "token"),
                 "secret_enc": _new_secret(old["line"].get("secret_enc"), data.line.secret, data.line.clear_secret, "secret")},
        "telegram": {"enabled": data.telegram.enabled, "chat_id": chat_id,
                     "token_enc": _new_secret(old["telegram"].get("token_enc"), data.telegram.token, data.telegram.clear_token, "token")},
    }
    ca.save(db, ca.CHAT_ALERT_KEY, value)
    if data.enabled and not old["enabled"]:
        ca.mark_backlog(db, datetime.utcnow())
    if value["line"]["token_enc"] != old["line"].get("token_enc"):
        ca.save(db, ca.CHAT_STATUS_KEY, {})  # เปลี่ยนบัญชี LINE → ล้างโควตาที่อ่านไว้
    ca.reset_retry()
    db.add(AuditLog(
        user_id=admin.id, action="update_chat_alert", target="settings:chat_alert",
        # ไม่บันทึก Token / secret ลงประวัติ บอกแค่ว่าเปลี่ยนหรือไม่
        detail={"enabled": data.enabled, "routes": value["routes"], "fallback": data.fallback, "warn_pct": data.warn_pct,
                "line_enabled": data.line.enabled, "telegram_enabled": data.telegram.enabled,
                "line_token_changed": bool(data.line.token) or data.line.clear_token,
                "line_secret_changed": bool(data.line.secret) or data.line.clear_secret,
                "telegram_token_changed": bool(data.telegram.token) or data.telegram.clear_token},
    ))
    db.commit()
    return _out(db)


@router.post("/quota")
def read_quota_now(
    db: Session = Depends(get_db),
    _admin: CurrentUser = Depends(require_admin),
    _csrf: None = Depends(verify_csrf),
) -> dict:
    try:
        ca.refresh_quota(db, datetime.utcnow())
    except ChatError as exc:
        raise HTTPException(502, f"อ่านโควตา LINE ไม่ได้: {exc}")
    db.commit()
    return _out(db)


@router.post("/test")
def test_chat_alert(
    data: TestIn,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(require_admin),
    _csrf: None = Depends(verify_csrf),
) -> dict:
    """ส่งข้อความทดสอบ (ใช้ค่าที่บันทึกแล้ว) — ไม่ต้องเปิด "เปิดแจ้งเตือน" ก็ทดสอบได้"""
    cfg = ca.load_chat_alert(db)
    names = {"line": "LINE", "telegram": "Telegram"}
    has_target = (cfg["line"].get("to") if data.channel == "line" else cfg["telegram"].get("chat_id"))
    if not cfg[data.channel].get("token_enc") or not has_target:
        raise HTTPException(422, f"ใส่ Token และผู้รับของ {names[data.channel]} แล้วกดบันทึกก่อน")
    base = _base_url(db)
    text = ca.build_text(
        [{"kind_label": f"ทดสอบแจ้งเตือน {names[data.channel]}", "message": "ถ้าได้รับข้อความนี้ แปลว่าการแจ้งเตือนใช้งานได้",
          "started": ca.thai_time(datetime.utcnow())}], [], f"{base}/admin/alerts" if base else None)
    try:
        ca.make_senders(cfg)[data.channel](text)
    except ChatError as exc:
        raise HTTPException(502, f"ส่งไม่สำเร็จ: {exc}")
    db.add(AuditLog(user_id=admin.id, action="test_chat_alert", target="settings:chat_alert", detail={"channel": data.channel}))
    db.commit()
    return {"ok": True}


@router.post("/telegram-chats")
def find_telegram_chats(
    db: Session = Depends(get_db),
    _admin: CurrentUser = Depends(require_admin),
    _csrf: None = Depends(verify_csrf),
) -> dict:
    cfg = ca.load_chat_alert(db)
    token = ca._token(cfg["telegram"].get("token_enc"))
    if not token:
        raise HTTPException(422, "ใส่ Bot token แล้วกดบันทึกก่อน")
    try:
        chats = telegram_recent_chats(token)
    except ChatError as exc:
        raise HTTPException(502, str(exc))
    return {"chats": chats}

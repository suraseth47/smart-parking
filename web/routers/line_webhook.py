"""LINE webhook — ใช้หา Group ID / User ID สำหรับส่งแจ้งเตือน (ไม่ตอบกลับ ไม่เก็บข้อความ)

ตั้ง Webhook URL ใน LINE Developers = <URL ของระบบ>/api/line/webhook แล้วเพิ่มบอทเข้ากลุ่ม
ระบบจะจำ ID ล่าสุด 10 รายการ ให้กดเลือกที่ ตั้งค่าระบบ → LINE / Telegram
ตรวจลายเซ็น X-Line-Signature ด้วย Channel secret เสมอ (ไม่มี secret = ไม่รับข้อมูล แต่ตอบ 200 ให้ปุ่ม Verify ของ LINE ผ่าน)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from core.db import get_db

router = APIRouter(prefix="/api/line", tags=["line"])
MAX_BODY = 256 * 1024


def valid_signature(secret: str, body: bytes, signature: str) -> bool:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature or "")


@router.post("/webhook")
async def line_webhook(request: Request, db: Session = Depends(get_db)) -> dict:
    from core.chat_alert import _token, load_chat_alert, remember_line_source

    body = await request.body()
    if len(body) > MAX_BODY:
        return {}
    secret = _token(load_chat_alert(db)["line"].get("secret_enc"))
    if not secret or not valid_signature(secret, body, request.headers.get("x-line-signature", "")):
        return {}
    try:
        events = json.loads(body or b"{}").get("events") or []
    except ValueError:
        return {}
    now = datetime.utcnow()
    for event in events[:20]:
        if event.get("type") in ("join", "message", "follow", "memberJoined"):
            remember_line_source(db, event.get("source") or {}, now)
    db.commit()
    return {}

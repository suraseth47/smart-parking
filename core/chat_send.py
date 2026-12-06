"""ส่งข้อความ LINE (Messaging API) / Telegram (Bot API) ด้วย urllib ของ Python (ไม่เพิ่มไลบรารี)

- Token ส่งเข้ามาเป็นข้อความธรรมดา (ถอดรหัสแล้ว) ห้าม log / ห้ามคืนไปหน้าเว็บ
- ข้อความผิดพลาดตัด Token ออกเสมอ (Telegram ใส่ Token ใน URL)
- LINE Notify ปิดบริการแล้ว (มี.ค. 2568) จึงใช้ Messaging API (push) แทน
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

LINE_API = "https://api.line.me/v2/bot"
TELEGRAM_API = "https://api.telegram.org"
TIMEOUT = 15
LINE_TEXT_MAX = 5000
TELEGRAM_TEXT_MAX = 4096


class ChatError(Exception):
    """ส่งไม่สำเร็จ — ข้อความภาษาไทยที่แสดงผู้ดูแลได้ (ไม่มี Token)"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class LineQuotaFull(ChatError):
    """LINE ตอบว่าโควตาข้อความเดือนนี้หมดแล้ว (HTTP 429)"""


def _clean(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


def _request(url: str, secret: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 — URL คงที่ของ LINE/Telegram
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read() or b"{}")
            detail = payload.get("message") or payload.get("description") or ""
        except (ValueError, OSError):
            pass
        raise ChatError(_clean(f"HTTP {exc.code} {detail}".strip(), secret), exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ChatError(_clean(f"เชื่อมต่อไม่ได้: {reason}", secret)) from None
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {}


# ---------- LINE ----------

def _line_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def line_push(token: str, to: str, text: str) -> None:
    try:
        _request(f"{LINE_API}/message/push", token, "POST",
                 {"to": to, "messages": [{"type": "text", "text": text[:LINE_TEXT_MAX]}]}, _line_headers(token))
    except ChatError as exc:
        if exc.status == 429:
            raise LineQuotaFull("LINE เต็มโควตาข้อความเดือนนี้แล้ว", 429) from None
        if exc.status == 401:
            raise ChatError("LINE ไม่รับ Channel access token (ผิดหรือหมดอายุ)", 401) from None
        if exc.status == 400:
            raise ChatError(f"LINE ไม่รับข้อความ — ตรวจ Group ID / User ID ({exc})", 400) from None
        raise


def line_quota(token: str) -> dict:
    """{"limit": int | None (None = ไม่จำกัด), "used": int}"""
    quota = _request(f"{LINE_API}/message/quota", token, headers=_line_headers(token))
    used = _request(f"{LINE_API}/message/quota/consumption", token, headers=_line_headers(token))
    limit = quota.get("value") if quota.get("type") == "limited" else None
    return {"limit": int(limit) if limit is not None else None, "used": int(used.get("totalUsage") or 0)}


def line_member_count(token: str, to: str) -> int:
    """จำนวนผู้รับต่อ 1 ครั้ง (LINE นับโควตาตามจำนวนสมาชิก) — User ID = 1 คน"""
    kind = {"C": "group", "R": "room"}.get((to or "")[:1])
    if not kind:
        return 1
    try:
        data = _request(f"{LINE_API}/{kind}/{to}/members/count", token, headers=_line_headers(token))
        return max(1, int(data.get("count") or 1))
    except ChatError:
        return 1


# ---------- Telegram ----------

def telegram_send(token: str, chat_id: str, text: str) -> None:
    try:
        _request(f"{TELEGRAM_API}/bot{token}/sendMessage", token, "POST",
                 {"chat_id": chat_id, "text": text[:TELEGRAM_TEXT_MAX], "disable_web_page_preview": True})
    except ChatError as exc:
        if exc.status in (401, 404):
            raise ChatError("Telegram ไม่รับ Bot token (ผิดหรือถูกยกเลิก)", exc.status) from None
        if exc.status == 400:
            raise ChatError(f"Telegram ไม่รับข้อความ — ตรวจ Chat ID และเพิ่มบอทเข้ากลุ่มแล้ว ({exc})", 400) from None
        raise


def telegram_recent_chats(token: str) -> list[dict]:
    """แชตที่เพิ่งคุยกับบอท (ใช้หา Chat ID) — ต้องเพิ่มบอทเข้ากลุ่ม แล้วพิมพ์ข้อความในกลุ่ม 1 ครั้งก่อน"""
    try:
        data = _request(f"{TELEGRAM_API}/bot{token}/getUpdates", token)
    except ChatError as exc:
        if exc.status == 409:
            raise ChatError("บอทนี้ตั้ง webhook ไว้กับโปรแกรมอื่น — ใส่ Chat ID เอง หรือสร้างบอทแยกสำหรับ Smart Parking", 409) from None
        if exc.status in (401, 404):
            raise ChatError("Telegram ไม่รับ Bot token (ผิดหรือถูกยกเลิก)", exc.status) from None
        raise
    return parse_telegram_chats(data)


def parse_telegram_chats(data: dict) -> list[dict]:
    """แยกรายชื่อแชตจากผล getUpdates (pure function) — ไม่ซ้ำ ล่าสุดก่อน"""
    seen: dict[str, dict] = {}
    for update in reversed(data.get("result") or []):
        for key in ("message", "channel_post", "my_chat_member", "edited_message"):
            chat = (update.get(key) or {}).get("chat")
            if chat and str(chat.get("id")) not in seen:
                name = chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("username") or ""
                seen[str(chat["id"])] = {"id": str(chat["id"]), "name": name, "type": chat.get("type") or ""}
    return list(seen.values())

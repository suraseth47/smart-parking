"""แจ้งเตือนผ่าน LINE / Telegram — กล้องขาด / ถูกขยับ / รถในเขตห้ามจอด / กลับมาปกติ

ตั้งค่าที่ ตั้งค่าระบบ → LINE / Telegram (settings คีย์ "chat_alert")
- เลือกช่องทางแยกตามประเภท: LINE + Telegram / LINE อย่างเดียว / Telegram อย่างเดียว / ไม่ส่ง
- LINE นับโควตาตามจำนวนสมาชิกในกลุ่ม (กลุ่ม 15 คน ส่ง 1 ครั้ง = 15 ข้อความ) · Telegram ไม่จำกัด
- LINE เต็มโควตา → ส่งทาง Telegram แทน (ถ้าเปิด) · ใช้โควตาถึง N% → เตือนครั้งเดียวต่อเดือน
- Token เก็บเข้ารหัส (FERNET_KEY) ไม่ส่งกลับหน้าเว็บ ไม่ลงประวัติการใช้งาน

worker เรียก process_chat_alert ทุก 1 นาที — ตรรกะเลือกช่องทาง/รวมข้อความเป็น pure function (มี pytest)
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.alert_mail import KINDS as MAIL_KINDS
from core.alert_mail import alert_kind, duration_text, parse_extra, thai_time
from core.config import local_utc_offset_hours
from core.models import Alert, Setting

CHAT_ALERT_KEY = "chat_alert"
CHAT_STATUS_KEY = "chat_status"  # โควตา LINE ที่อ่านล่าสุด + เดือนที่เตือนโควตาแล้ว
CHAT_USAGE_KEY = "chat_usage"  # จำนวนที่ส่งแยกประเภท เดือนนี้ / เดือนก่อน
LINE_SEEN_KEY = "chat_line_seen"  # Group/User ID ที่ webhook เห็นล่าสุด (ช่วยหา ID)

KINDS = {**MAIL_KINDS, "resolved": "กลับมาปกติ (ปัญหาหายเอง)"}
ROUTES = ("both", "line", "telegram", "off")
RECOMMENDED = {"connection": "both", "no_parking": "both", "moved": "telegram", "resolved": "telegram"}
ALL_BOTH = {k: "both" for k in KINDS}
DEFAULTS = {
    "enabled": False,
    "delay_min": 5,
    "routes": RECOMMENDED,
    "fallback": True,
    "warn_pct": 80,
    "warn_emails": [],
    "line": {"enabled": False, "token_enc": None, "secret_enc": None, "to": ""},
    "telegram": {"enabled": False, "token_enc": None, "chat_id": ""},
}
RETRY_AFTER = timedelta(minutes=10)
MAX_ITEMS = 15
HEADER = "🅿️ Smart Parking"


# ---------- อ่าน / ตรวจค่า ----------

def _setting(db: Session, key: str) -> dict:
    row = db.get(Setting, key)
    return row.value if row and isinstance(row.value, dict) else {}


def save(db: Session, key: str, value: dict) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def load_chat_alert(db: Session) -> dict:
    saved = _setting(db, CHAT_ALERT_KEY)
    cfg = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}
    routes = saved.get("routes") or {}
    cfg["routes"] = {k: routes.get(k) if routes.get(k) in ROUTES else RECOMMENDED[k] for k in KINDS}
    cfg["line"] = {**DEFAULTS["line"], **(saved.get("line") or {})}
    cfg["telegram"] = {**DEFAULTS["telegram"], **(saved.get("telegram") or {})}
    try:
        cfg["delay_min"] = max(0, min(120, int(cfg["delay_min"])))
        cfg["warn_pct"] = max(1, min(100, int(cfg["warn_pct"])))
    except (TypeError, ValueError):
        cfg["delay_min"], cfg["warn_pct"] = DEFAULTS["delay_min"], DEFAULTS["warn_pct"]
    cfg["warn_emails"] = [e for e in (cfg.get("warn_emails") or []) if isinstance(e, str)][:20]
    return cfg


def line_ready(cfg: dict) -> bool:
    line = cfg["line"]
    return bool(line.get("enabled") and line.get("token_enc") and (line.get("to") or "").strip())


def telegram_ready(cfg: dict) -> bool:
    tg = cfg["telegram"]
    return bool(tg.get("enabled") and tg.get("token_enc") and (tg.get("chat_id") or "").strip())


def parse_emails(text: str) -> list[str]:
    return parse_extra(text)


# ---------- ตรรกะเลือกช่องทาง (pure) ----------

def plan_channels(route: str, line_ok: bool, tg_ok: bool, line_full: bool, fallback: bool) -> set[str]:
    """ช่องทางที่ส่งจริงของ 1 เรื่อง — LINE ใช้ไม่ได้/เต็มโควตา + เปิดส่งแทน → ย้ายไป Telegram"""
    channels: set[str] = set()
    if route in ("both", "telegram") and tg_ok:
        channels.add("telegram")
    if route in ("both", "line"):
        if line_ok and not line_full:
            channels.add("line")
        elif fallback and tg_ok:
            channels.add("telegram")
    return channels


def is_line_full(status: dict) -> bool:
    limit = status.get("limit")
    return limit is not None and int(status.get("used") or 0) >= int(limit)


def quota_pct(status: dict) -> float | None:
    limit = status.get("limit")
    if not limit:
        return None
    return round(100 * int(status.get("used") or 0) / int(limit), 1)


def build_text(new: list[dict], resolved: list[dict], link: str | None, note: str = "") -> str:
    """ข้อความเดียวรวมเรื่องใหม่ + กลับมาปกติ — item: {kind_label, message, started, ended?, duration?}"""
    lines = [HEADER]
    if note:
        lines.append(note)
    if new:
        lines += ["", f"⚠️ แจ้งเตือนใหม่ {len(new)} เรื่อง"]
        for i, item in enumerate(new[:MAX_ITEMS], 1):
            lines += [f"{i}) {item['kind_label']}", f"   {item['message']}", f"   เริ่ม {item['started']}"]
        if len(new) > MAX_ITEMS:
            lines.append(f"…และอีก {len(new) - MAX_ITEMS} เรื่อง")
    if resolved:
        lines += ["", f"✅ กลับมาปกติ {len(resolved)} เรื่อง"]
        for i, item in enumerate(resolved[:MAX_ITEMS], 1):
            lines += [f"{i}) {item['kind_label']}", f"   {item['message']}", f"   ปกติเมื่อ {item['ended']} · นาน {item['duration']}"]
        if len(resolved) > MAX_ITEMS:
            lines.append(f"…และอีก {len(resolved) - MAX_ITEMS} เรื่อง")
    if link:
        lines += ["", f"ดูรายละเอียด: {link}"]
    return "\n".join(lines)


def month_key(now_utc: datetime) -> str:
    local = now_utc + timedelta(hours=local_utc_offset_hours())
    return f"{local.year:04d}-{local.month:02d}"


def roll_usage(usage: dict, month: str) -> dict:
    """ขึ้นเดือนใหม่ → ย้ายยอดเดือนนี้ไปเป็นเดือนก่อน (pure)"""
    if usage.get("month") == month:
        return {"month": month, "line": dict(usage.get("line") or {}), "telegram": dict(usage.get("telegram") or {}),
                "line_total": int(usage.get("line_total") or 0), "prev_line": dict(usage.get("prev_line") or {}),
                "prev_line_total": int(usage.get("prev_line_total") or 0)}
    return {"month": month, "line": {}, "telegram": {}, "line_total": 0,
            "prev_line": dict(usage.get("line") or {}) if usage.get("month") else {},
            "prev_line_total": int(usage.get("line_total") or 0) if usage.get("month") else 0}


def load_usage(db: Session, now: datetime) -> dict:
    return roll_usage(_setting(db, CHAT_USAGE_KEY), month_key(now))


# ---------- ประมวลผลทุก 1 นาที ----------

def _item(alert: Alert, now: datetime, resolved: bool) -> dict:
    kind, _ = alert_kind(alert.source)
    item = {"kind": kind, "kind_label": KINDS.get(kind, "ระบบแจ้งเตือน"), "message": alert.message, "started": thai_time(alert.created_at)}
    if resolved:
        end = alert.resolved_at or now
        item.update(ended=thai_time(end), duration=duration_text(alert.created_at, end))
    return item


_retry_after: datetime | None = None


def reset_retry() -> None:
    global _retry_after
    _retry_after = None


def _pending(db: Session, cfg: dict, now: datetime) -> tuple[list[Alert], list[Alert]]:
    delay = timedelta(minutes=cfg["delay_min"])
    new_alerts = [
        a for a in db.scalars(select(Alert).where(Alert.resolved_at.is_(None), Alert.chat_sent_at.is_(None))).all()
        if cfg["routes"].get(alert_kind(a.source)[0] or "", "off") != "off" and a.created_at <= now - delay
    ]
    done = db.scalars(select(Alert).where(Alert.resolved_at.is_not(None), Alert.chat_sent_at.is_not(None),
                                          Alert.chat_resolved_sent_at.is_(None))).all()
    to_resolve = [a for a in done if cfg["routes"]["resolved"] != "off" and a.resolved_by is None]
    for a in done:  # เจ้าหน้าที่กดรับทราบเอง / ปิดการส่ง "กลับมาปกติ" → ทำเครื่องหมายเฉย ๆ
        if a not in to_resolve:
            a.chat_resolved_sent_at = now
    return new_alerts, to_resolve


def process_chat_alert(db: Session, now: datetime, senders: dict, link: str | None) -> dict:
    """senders = {"line": fn(text), "telegram": fn(text), "line_cost": fn() -> int} (fn โยน ChatError ถ้าส่งไม่ได้)"""
    from core.chat_send import ChatError, LineQuotaFull

    global _retry_after
    cfg = load_chat_alert(db)
    if not cfg["enabled"]:
        return {"sent": 0, "reason": "disabled"}
    if _retry_after is not None and now < _retry_after:
        return {"sent": 0, "reason": "retry_wait"}
    new_alerts, to_resolve = _pending(db, cfg, now)
    if not new_alerts and not to_resolve:
        return {"sent": 0, "reason": "nothing"}

    status = _setting(db, CHAT_STATUS_KEY)
    line_ok, tg_ok = line_ready(cfg), telegram_ready(cfg)
    line_full = is_line_full(status)
    buckets: dict[str, dict[str, list]] = {"line": {"new": [], "res": []}, "telegram": {"new": [], "res": []}}
    for alerts, part, resolved in ((new_alerts, "new", False), (to_resolve, "res", True)):
        for a in alerts:
            route = cfg["routes"]["resolved"] if resolved else cfg["routes"].get(alert_kind(a.source)[0] or "", "off")
            for ch in plan_channels(route, line_ok, tg_ok, line_full, cfg["fallback"]):
                buckets[ch][part].append(_item(a, now, resolved))

    usage = load_usage(db, now)
    errors: list[str] = []
    sent_channels: list[str] = []
    note_tg = "(LINE เต็มโควตา — ส่งทาง Telegram แทน)" if line_ok and line_full and cfg["fallback"] else ""
    if buckets["line"]["new"] or buckets["line"]["res"]:
        b = buckets["line"]
        try:
            cost = senders["line_cost"]()
            senders["line"](build_text(b["new"], b["res"], link))
            sent_channels.append("line")
            usage["line_total"] += cost
            status["used"] = int(status.get("used") or 0) + cost
            for kind in {i["kind"] or "other" for i in b["new"]} | ({"resolved"} if b["res"] else set()):
                usage["line"][kind] = usage["line"].get(kind, 0) + cost
        except LineQuotaFull:
            status["used"] = status.get("limit") or status.get("used")
            errors.append("LINE เต็มโควตา")
            if cfg["fallback"] and tg_ok:  # ย้ายเรื่องที่ยังไม่อยู่ในข้อความ Telegram ไปส่งแทน
                tb = buckets["telegram"]
                tb["new"] += [i for i in b["new"] if i not in tb["new"]]
                tb["res"] += [i for i in b["res"] if i not in tb["res"]]
                note_tg = "(LINE เต็มโควตา — ส่งทาง Telegram แทน)"
        except ChatError as exc:
            errors.append(f"LINE: {exc}")
    if buckets["telegram"]["new"] or buckets["telegram"]["res"]:
        b = buckets["telegram"]
        try:
            senders["telegram"](build_text(b["new"], b["res"], link, note_tg))
            sent_channels.append("telegram")
            for kind in {i["kind"] or "other" for i in b["new"]} | ({"resolved"} if b["res"] else set()):
                usage["telegram"][kind] = usage["telegram"].get(kind, 0) + 1
        except ChatError as exc:
            errors.append(f"Telegram: {exc}")

    attempted = any(buckets[c]["new"] or buckets[c]["res"] for c in buckets)
    if attempted and not sent_channels:
        _retry_after = now + RETRY_AFTER  # ทุกช่องทางส่งไม่ได้ → ไม่ทำเครื่องหมาย รอรอบหน้า
        save(db, CHAT_STATUS_KEY, status)
        return {"sent": 0, "reason": "error", "errors": errors}
    _retry_after = None
    for a in new_alerts:
        a.chat_sent_at = now
    for a in to_resolve:
        a.chat_resolved_sent_at = now
    save(db, CHAT_USAGE_KEY, usage)
    result = {"sent": len(sent_channels), "channels": sent_channels, "new": len(new_alerts), "resolved": len(to_resolve),
              "errors": errors, "reason": "ok" if attempted else "no_channel"}
    warn = quota_warning(cfg, status, usage["month"])
    if warn:
        status["warned_month"] = usage["month"]
        result["quota_warning"] = warn
    save(db, CHAT_STATUS_KEY, status)
    return result


def quota_warning(cfg: dict, status: dict, month: str) -> str | None:
    """ข้อความเตือนโควตา LINE (เดือนละครั้ง) — None = ยังไม่ถึงเกณฑ์ / เตือนไปแล้ว"""
    pct = quota_pct(status)
    if pct is None or pct < cfg["warn_pct"] or status.get("warned_month") == month:
        return None
    return (f"{HEADER}\n⚠️ โควตาข้อความ LINE เดือนนี้ใช้ไปแล้ว {pct:g}% "
            f"({status.get('used')} / {status.get('limit')} ข้อความ)\n"
            + ("เมื่อเต็มโควตา ระบบจะส่งทาง Telegram แทน" if cfg["fallback"] else "เมื่อเต็มโควตา LINE จะส่งไม่ได้จนถึงเดือนหน้า"))


def mark_backlog(db: Session, now: datetime) -> int:
    """เพิ่งเปิดใช้: เรื่องที่ค้างอยู่ก่อนหน้าไม่ต้องส่ง (ส่งเฉพาะเรื่องที่เกิดหลังเปิด)"""
    rows = db.scalars(select(Alert).where(Alert.resolved_at.is_(None), Alert.chat_sent_at.is_(None))).all()
    for a in rows:
        a.chat_sent_at = now
        a.chat_resolved_sent_at = now
    return len(rows)


def remember_line_source(db: Session, source: dict, now: datetime) -> None:
    """webhook: จำ Group/User ID ล่าสุด 10 รายการ ให้ผู้ดูแลกดเลือกในหน้าตั้งค่า"""
    sid = source.get("groupId") or source.get("roomId") or source.get("userId")
    if not sid:
        return
    items = [i for i in (_setting(db, LINE_SEEN_KEY).get("items") or []) if i.get("id") != sid]
    items.insert(0, {"id": sid, "type": source.get("type") or "", "at": now.isoformat(timespec="seconds")})
    save(db, LINE_SEEN_KEY, {"items": items[:10]})


# ---------- ต่อกับบริการจริง (ถอดรหัส Token แล้วส่ง) — ใช้ทั้ง worker และหน้าตั้งค่า ----------

def _token(enc: str | None) -> str:
    from core.security import decrypt_camera_password

    return decrypt_camera_password(enc) if enc else ""


def make_senders(cfg: dict) -> dict:
    from core import chat_send

    line_token, tg_token = _token(cfg["line"].get("token_enc")), _token(cfg["telegram"].get("token_enc"))
    line_to, chat_id = (cfg["line"].get("to") or "").strip(), (cfg["telegram"].get("chat_id") or "").strip()
    return {
        "line": lambda text: chat_send.line_push(line_token, line_to, text),
        "telegram": lambda text: chat_send.telegram_send(tg_token, chat_id, text),
        "line_cost": lambda: chat_send.line_member_count(line_token, line_to),
    }


def refresh_quota(db: Session, now: datetime) -> dict:
    """อ่านโควตา LINE เดือนนี้จาก LINE แล้วเก็บไว้ (โยน ChatError ถ้าอ่านไม่ได้)"""
    from core import chat_send

    cfg = load_chat_alert(db)
    token = _token(cfg["line"].get("token_enc"))
    if not token:
        raise chat_send.ChatError("ยังไม่ได้ใส่ Channel access token ของ LINE")
    quota = chat_send.line_quota(token)
    status = _setting(db, CHAT_STATUS_KEY)
    to = (cfg["line"].get("to") or "").strip()
    status.update(quota, read_at=now.isoformat(timespec="seconds"),
                  members=chat_send.line_member_count(token, to) if to else None)
    save(db, CHAT_STATUS_KEY, status)
    return status

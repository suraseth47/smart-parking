"""ตรวจจับความเร็วรถจากวิดีโอ (ค่าประมาณ) — ตรรกะคำนวณล้วน ไม่ยุ่งกับ DB / กล้อง

หลักการ
1. ผู้ใช้คลิก 4 มุมของ "สี่เหลี่ยมบนพื้นถนน" ในภาพ (ซ้ายบน → ขวาบน → ขวาล่าง → ซ้ายล่าง)
   แล้วใส่ระยะจริง: กว้าง (ขวางถนน) และ ยาว (ตามแนวถนน) เป็นเมตร
2. สร้าง homography แปลงพิกเซลบนภาพ → เมตรบนพื้นถนน (มองจากด้านบน)
3. รถแต่ละคันใช้ "จุดกึ่งกลางขอบล่างของกรอบ" (ล้อแตะพื้น) เป็นตำแหน่ง
4. ติดตามรถคันเดิมข้ามภาพ (IoU / ระยะห่าง) → ระยะทางที่วิ่งในกรอบ ÷ เวลา = ความเร็ว

ข้อจำกัด: เป็นค่าประมาณสำหรับสถิติจราจร ไม่ใช่เครื่องวัดความเร็วตามกฎหมาย
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import cv2
import numpy as np

BoxXYXY = tuple[float, float, float, float]

VEHICLE_KINDS = ("car", "motorcycle", "bus", "truck")
KIND_LABELS = {"car": "รถยนต์", "motorcycle": "จักรยานยนต์", "bus": "รถบัส", "truck": "รถบรรทุก"}

TRACK_MATCH_IOU = 0.2        # กรอบรอบนี้ทับรอบก่อนเท่านี้ = คันเดิม (รถวิ่งเร็ว กรอบเลื่อนมาก จึงตั้งต่ำ)
TRACK_MATCH_DIST = 1.0       # หรือจุดกลางห่างไม่เกิน 1 เท่าของด้านยาวของกรอบ
TRACK_MAX_GAP_S = 1.0        # หายไปเกินกี่วินาทีถือว่าจบ track
MIN_SAMPLES = 3              # ต้องเห็นในกรอบอ้างอิงอย่างน้อยกี่ภาพจึงคำนวณความเร็ว
MIN_DISTANCE_M = 2.0         # ต้องวิ่งในกรอบอย่างน้อยกี่เมตร (กันรถจอดนิ่ง / กรอบสั่น)
MIN_SPEED_KMH = 3.0          # ต่ำกว่านี้ถือว่าจอด / ติดไฟแดง ไม่นับ
MAX_SPEED_KMH = 250.0        # สูงกว่านี้ถือว่าจับคู่ผิดคัน ไม่นับ


# ---------- การตั้งค่า ----------
DEFAULT_CONFIG = {
    "enabled": False,       # วัดเป็นรอบอัตโนมัติ (เฉพาะกล้อง)
    "points": [],           # 4 จุด [[x, y], ...] สัดส่วน 0-1 ของภาพ: ซ้ายบน ขวาบน ขวาล่าง ซ้ายล่าง
    "width_m": 7.0,         # ระยะจริง ซ้าย ↔ ขวา (ขวางถนน) เช่น 2 ช่องจราจร × 3.5 ม.
    "length_m": 20.0,       # ระยะจริง บน ↔ ล่าง (ตามแนวถนน)
    "limit_kmh": 60,        # ความเร็วที่กำหนด (นับว่ารถคันไหน "เกิน")
    "interval_min": 15,     # วัดทุกกี่นาที (เฉพาะกล้อง)
    "clip_s": 8,            # ความยาวคลิปต่อรอบ (เฉพาะกล้อง)
    "fps": 8,               # จำนวนภาพต่อวินาทีที่วิเคราะห์
}


def validate_config(raw: dict) -> dict:
    """ตรวจค่าที่ส่งมาจากหน้าเว็บ คืน config ที่ใช้ได้ หรือโยน ValueError (ข้อความไทย)"""
    cfg = {**DEFAULT_CONFIG, **{k: v for k, v in (raw or {}).items() if k in DEFAULT_CONFIG}}
    points = cfg["points"] or []
    if len(points) != 4:
        raise ValueError("ต้องวางจุดอ้างอิงบนถนนให้ครบ 4 จุด")
    clean = []
    for p in points:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise ValueError("รูปแบบจุดอ้างอิงไม่ถูกต้อง")
        x, y = float(p[0]), float(p[1])
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise ValueError("จุดอ้างอิงต้องอยู่ในภาพ")
        clean.append([round(x, 5), round(y, 5)])
    if not _is_convex(clean):
        raise ValueError("กรอบอ้างอิงไขว้กัน — วางตามลำดับ ซ้ายบน → ขวาบน → ขวาล่าง → ซ้ายล่าง")
    if _quad_area(clean) < 0.002:
        raise ValueError("กรอบอ้างอิงเล็กเกินไป หรือวางจุดซ้อนกัน")
    out = {
        "enabled": bool(cfg["enabled"]),
        "points": clean,
        "width_m": _num(cfg["width_m"], 0.5, 100, "ความกว้าง (เมตร)"),
        "length_m": _num(cfg["length_m"], 1, 300, "ความยาว (เมตร)"),
        "limit_kmh": int(_num(cfg["limit_kmh"], 5, 200, "ความเร็วที่กำหนด")),
        "interval_min": int(_num(cfg["interval_min"], 5, 1440, "รอบการวัด (นาที)")),
        "clip_s": int(_num(cfg["clip_s"], 3, 30, "ความยาวคลิป (วินาที)")),
        "fps": int(_num(cfg["fps"], 2, 15, "จำนวนภาพต่อวินาที")),
    }
    return out


def _num(value, lo: float, hi: float, label: str) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} ต้องเป็นตัวเลข") from exc
    if not (lo <= v <= hi) or math.isnan(v):
        raise ValueError(f"{label} ต้องอยู่ระหว่าง {lo:g} – {hi:g}")
    return v


def _quad_area(pts: list[list[float]]) -> float:
    area = 0.0
    for i in range(4):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % 4]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2


def _is_convex(pts: list[list[float]]) -> bool:
    signs = []
    for i in range(4):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % 4]
        cx, cy = pts[(i + 2) % 4]
        cross = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        signs.append(cross > 0)
    return all(signs) or not any(signs)


# ---------- พิกเซล → เมตร ----------
def ground_homography(points_norm: list[list[float]], frame_w: int, frame_h: int, width_m: float, length_m: float) -> np.ndarray:
    """เมทริกซ์แปลงพิกเซล → เมตร (x = ขวางถนน, y = ตามแนวถนน)"""
    src = np.float32([[x * frame_w, y * frame_h] for x, y in points_norm])
    dst = np.float32([[0, 0], [width_m, 0], [width_m, length_m], [0, length_m]])
    return cv2.getPerspectiveTransform(src, dst)


def to_ground(h: np.ndarray, x: float, y: float) -> tuple[float, float]:
    p = h @ np.array([x, y, 1.0])
    return float(p[0] / p[2]), float(p[1] / p[2])


def ground_point(box: BoxXYXY) -> tuple[float, float]:
    """จุดที่ล้อแตะพื้น = กึ่งกลางขอบล่างของกรอบ"""
    return ((box[0] + box[2]) / 2, box[3])


def point_in_quad(px: float, py: float, quad_px: list[tuple[float, float]]) -> bool:
    contour = np.array(quad_px, dtype=np.float32).reshape(-1, 1, 2)
    return cv2.pointPolygonTest(contour, (float(px), float(py)), False) >= 0


# ---------- ติดตามรถ ----------
@dataclass
class Track:
    id: int
    box: BoxXYXY
    last_t: float
    kinds: dict = field(default_factory=dict)          # นับคลาสที่โมเดลทายในแต่ละภาพ
    samples: list = field(default_factory=list)         # [(t, x_m, y_m)] เฉพาะตอนอยู่ในกรอบอ้างอิง
    boxes: list = field(default_factory=list)           # [(t, box)] ทุกภาพ (ใช้วาดภาพผล)

    @property
    def kind(self) -> str:
        return max(self.kinds.items(), key=lambda kv: kv[1])[0] if self.kinds else "car"


def iou(a: BoxXYXY, b: BoxXYXY) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _match_score(track_box: BoxXYXY, box: BoxXYXY) -> float:
    """คะแนนจับคู่ (มาก = น่าจะคันเดิม) · 0 = ไม่ใช่คันเดิม"""
    overlap = iou(track_box, box)
    if overlap >= TRACK_MATCH_IOU:
        return 1.0 + overlap
    tw = max(track_box[2] - track_box[0], track_box[3] - track_box[1], 1.0)  # ขนาดด้านยาว (จักรยานยนต์กรอบแคบแต่สูง)
    dx = (track_box[0] + track_box[2]) / 2 - (box[0] + box[2]) / 2
    dy = (track_box[1] + track_box[3]) / 2 - (box[1] + box[3]) / 2
    dist = math.hypot(dx, dy) / tw
    return 1.0 - dist / TRACK_MATCH_DIST if dist < TRACK_MATCH_DIST else 0.0


def update_tracks(
    tracks: list[Track], detections: list[tuple[str, BoxXYXY]], t: float, next_id: int
) -> tuple[list[Track], list[Track], int]:
    """จับคู่ผลตรวจจับภาพนี้กับ track เดิมแบบโลภ (คะแนนสูงสุดก่อน)

    คืน (track ที่ยังวิ่งอยู่, track ที่จบแล้ว, next_id ใหม่)
    """
    alive = [tr for tr in tracks if t - tr.last_t <= TRACK_MAX_GAP_S]
    finished = [tr for tr in tracks if t - tr.last_t > TRACK_MAX_GAP_S]
    pairs = []
    for ti, tr in enumerate(alive):
        for di, (_, box) in enumerate(detections):
            score = _match_score(tr.box, box)
            if score > 0:
                pairs.append((score, ti, di))
    used_t, used_d = set(), set()
    for _, ti, di in sorted(pairs, reverse=True):
        if ti in used_t or di in used_d:
            continue
        used_t.add(ti)
        used_d.add(di)
        kind, box = detections[di]
        tr = alive[ti]
        tr.box, tr.last_t = box, t
        tr.kinds[kind] = tr.kinds.get(kind, 0) + 1
        tr.boxes.append((t, box))
    for di, (kind, box) in enumerate(detections):
        if di in used_d:
            continue
        alive.append(Track(id=next_id, box=box, last_t=t, kinds={kind: 1}, boxes=[(t, box)]))
        next_id += 1
    return alive, finished, next_id


def add_ground_samples(tracks: list[Track], t: float, h: np.ndarray, quad_px: list[tuple[float, float]]) -> None:
    """track ที่อัปเดตในภาพนี้และล้ออยู่ในกรอบอ้างอิง → เก็บตำแหน่งเป็นเมตร"""
    for tr in tracks:
        if tr.last_t != t:
            continue
        gx, gy = ground_point(tr.box)
        if point_in_quad(gx, gy, quad_px):
            tr.samples.append((t, *to_ground(h, gx, gy)))


def track_speed_kmh(samples: list[tuple[float, float, float]]) -> float | None:
    """ความเร็วของ 1 คันจากตำแหน่งบนพื้น — ใช้เส้นตรงที่พอดีที่สุดของระยะทางสะสม ÷ เวลา (ทนกรอบสั่น)

    คืน None ถ้าข้อมูลไม่พอหรือค่าผิดปกติ
    """
    if len(samples) < MIN_SAMPLES:
        return None
    ts = np.array([s[0] for s in samples], dtype=float)
    xs = np.array([s[1] for s in samples], dtype=float)
    ys = np.array([s[2] for s in samples], dtype=float)
    if ts[-1] - ts[0] <= 0:
        return None
    total = math.hypot(xs[-1] - xs[0], ys[-1] - ys[0])
    if total < MIN_DISTANCE_M:
        return None
    # ระยะตามทิศทางการวิ่ง (โปรเจกต์ลงเส้นจากจุดแรกไปจุดสุดท้าย) แล้ว fit เส้นตรงกับเวลา
    ux, uy = (xs[-1] - xs[0]) / total, (ys[-1] - ys[0]) / total
    dist = (xs - xs[0]) * ux + (ys - ys[0]) * uy
    slope = float(np.polyfit(ts - ts[0], dist, 1)[0])  # เมตร/วินาที
    kmh = abs(slope) * 3.6
    if kmh < MIN_SPEED_KMH or kmh > MAX_SPEED_KMH:
        return None
    return round(kmh, 1)


def track_direction(samples: list[tuple[float, float, float]]) -> str:
    """ทิศทางตามแนวถนน: "in" = วิ่งจากบนลงล่างของภาพ (เข้าหากล้อง) · "out" = ล่างขึ้นบน"""
    return "in" if samples[-1][2] >= samples[0][2] else "out"


# ---------- สรุปผล ----------
def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    return round(float(np.percentile(np.array(values, dtype=float), pct)), 1)


def summarize(events: list[dict], limit_kmh: int) -> dict:
    """events: [{"kind", "speed_kmh"}] → สถิติสำหรับหน้าเว็บ"""
    speeds = [e["speed_kmh"] for e in events]
    by_kind = {k: 0 for k in VEHICLE_KINDS}
    for e in events:
        by_kind[e["kind"]] = by_kind.get(e["kind"], 0) + 1
    return {
        "count": len(events),
        "avg_kmh": round(sum(speeds) / len(speeds), 1) if speeds else None,
        "p85_kmh": percentile(speeds, 85),
        "max_kmh": round(max(speeds), 1) if speeds else None,
        "over_limit": sum(1 for s in speeds if s > limit_kmh),
        "limit_kmh": limit_kmh,
        "by_kind": by_kind,
    }

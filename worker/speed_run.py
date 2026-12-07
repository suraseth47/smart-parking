"""วิเคราะห์ความเร็วจากคลิป 1 งาน: อ่านภาพ → ตรวจจับ → ติดตาม → คำนวณ → วาดภาพผล

แยกจาก worker/speed.py (สูตรล้วน) เพราะส่วนนี้แตะกล้อง / ไฟล์ / โมเดล AI
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import cv2
import numpy as np

from worker.speed import (
    KIND_LABELS,
    add_ground_samples,
    ground_homography,
    ground_point,
    point_in_quad,
    summarize,
    track_direction,
    track_speed_kmh,
    update_tracks,
)

MAX_UPLOAD_SECONDS = 120     # ไฟล์ทดสอบวิเคราะห์ไม่เกิน 2 นาทีแรก
OTHER_CLASS_MIN_SCORE = 0.3  # จักรยานยนต์มาจากกลุ่ม "คลาสอื่น" ของตัวตรวจจับ
KIND_COLORS = {"car": (60, 200, 60), "motorcycle": (0, 180, 255), "bus": (255, 160, 0), "truck": (200, 80, 255)}


@dataclass
class ClipResult:
    events: list[dict] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    image: np.ndarray | None = None
    frame_w: int = 0
    frame_h: int = 0


def read_frames(source: str, live: bool, seconds: float, fps: float) -> Iterator[tuple[float, np.ndarray]]:
    """คืน (เวลาเป็นวินาทีนับจากภาพแรก, ภาพ) ตามจำนวนภาพต่อวินาทีที่ต้องการ

    live = กล้อง (นับเวลาจริง) · ไฟล์ = ใช้เวลาของวิดีโอ (วิเคราะห์ได้เร็วกว่าเวลาจริง)
    """
    if source.startswith("rtsp://"):
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        raise RuntimeError("เปิดแหล่งภาพไม่ได้ (ตรวจการเชื่อมต่อกล้อง หรือรูปแบบไฟล์วิดีโอ)")
    try:
        step = 1.0 / fps
        if live:
            start = time.monotonic()
            next_t = 0.0
            while True:
                ok, frame = cap.read()
                now = time.monotonic() - start
                if not ok or frame is None:
                    if now > 5:
                        break
                    continue
                if now > seconds:
                    break
                if now >= next_t:
                    next_t = now + step
                    yield now, frame
        else:
            native = cap.get(cv2.CAP_PROP_FPS) or 25.0
            native = native if 1 <= native <= 240 else 25.0
            idx, next_t = 0, 0.0
            while True:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                t = idx / native
                idx += 1
                if t > seconds:
                    break
                if t + 1e-6 >= next_t:
                    next_t += step
                    yield t, frame
    finally:
        cap.release()


def detect_vehicles(detector, frame: np.ndarray, conf: float | None = None) -> list[tuple[str, tuple]]:
    """รถยนต์ / รถบัส / รถบรรทุก จากตัวตรวจจับหลัก + จักรยานยนต์จากกลุ่มคลาสอื่น"""
    out = []
    for d in detector.detect(frame, other_classes_min_score=OTHER_CLASS_MIN_SCORE):
        if d.class_name in ("car", "bus", "truck"):
            if conf is None or d.score >= conf:
                out.append((d.class_name, d.box))
        elif d.class_name == "motorcycle":
            out.append(("motorcycle", d.box))
    return out


def analyze_clip(frames: Iterator[tuple[float, np.ndarray]], config: dict, detector) -> ClipResult:
    """วิเคราะห์ทั้งคลิป คืนรายการรถที่วัดความเร็วได้ + สรุป + ภาพผล"""
    tracks, finished, next_id = [], [], 1
    h = quad = None
    best = (-1, None, 0.0)  # (จำนวนรถในกรอบ, ภาพ, เวลา) ภาพที่มีรถมากที่สุด ใช้ทำภาพผล
    n_frames, infer_total, t_last = 0, 0.0, 0.0
    fw = fh = 0
    for t, frame in frames:
        if h is None:
            fh, fw = frame.shape[:2]
            h = ground_homography(config["points"], fw, fh, config["width_m"], config["length_m"])
            quad = [(x * fw, y * fh) for x, y in config["points"]]
        started = time.perf_counter()
        dets = detect_vehicles(detector, frame)
        infer_total += time.perf_counter() - started
        tracks, done, next_id = update_tracks(tracks, dets, t, next_id)
        finished += done
        add_ground_samples(tracks, t, h, quad)
        in_quad = sum(1 for tr in tracks if tr.samples and tr.samples[-1][0] == t)
        if in_quad > best[0]:
            best = (in_quad, frame.copy(), t)
        n_frames += 1
        t_last = t
    if n_frames == 0:
        raise RuntimeError("อ่านภาพจากแหล่งนี้ไม่ได้เลย")

    all_tracks = finished + tracks
    events = []
    for tr in all_tracks:
        speed = track_speed_kmh(tr.samples)
        if speed is None:
            continue
        events.append({
            "track_no": tr.id, "kind": tr.kind, "speed_kmh": speed,
            "direction": track_direction(tr.samples), "t": round(tr.samples[0][0], 2),
            "over_limit": speed > config["limit_kmh"],
        })
    events.sort(key=lambda e: e["t"])
    summary = summarize(events, config["limit_kmh"])
    summary.update({
        "frames": n_frames,
        "duration_s": round(t_last, 1),
        "fps": round(n_frames / t_last, 1) if t_last > 0 else None,
        "infer_ms": round(infer_total / n_frames * 1000),
        "tracked": len(all_tracks),
        "dir_in": sum(1 for e in events if e["direction"] == "in"),
        "dir_out": sum(1 for e in events if e["direction"] == "out"),
    })
    image = draw_result(best[1], best[2], all_tracks, events, quad, config)
    return ClipResult(events=events, summary=summary, image=image, frame_w=fw, frame_h=fh)


def draw_result(frame: np.ndarray | None, t: float, tracks, events: list[dict], quad, config: dict) -> np.ndarray | None:
    """ภาพผล: กรอบอ้างอิง + เส้นทางรถ + กรอบรถในภาพที่มีรถมากที่สุด พร้อมป้ายความเร็ว"""
    if frame is None:
        return None
    img = frame.copy()
    scale = max(img.shape[1] / 1280, 0.6)
    thick = max(2, int(2 * scale))
    overlay = img.copy()
    cv2.fillPoly(overlay, [np.array(quad, dtype=np.int32)], (255, 200, 0))
    img = cv2.addWeighted(overlay, 0.15, img, 0.85, 0)
    cv2.polylines(img, [np.array(quad, dtype=np.int32)], True, (255, 200, 0), thick)
    speed_of = {e["track_no"]: e for e in events}
    for tr in tracks:
        ev = speed_of.get(tr.id)
        if ev is None:
            continue
        color = (0, 0, 255) if ev["over_limit"] else KIND_COLORS.get(tr.kind, (60, 200, 60))
        pts = [tuple(int(v) for v in ground_point(b)) for _, b in tr.boxes if point_in_quad(*ground_point(b), quad)]
        if len(pts) > 1:
            cv2.polylines(img, [np.array(pts, dtype=np.int32)], False, color, max(1, thick - 1))
        box = next((b for bt, b in tr.boxes if abs(bt - t) < 1e-6), None)
        if box is None:
            continue
        x1, y1, x2, y2 = (int(v) for v in box)
        cv2.rectangle(img, (x1, y1), (x2, y2), color, thick)
        label = f"#{tr.id} {ev['speed_kmh']:.0f} km/h"
        fs = 0.55 * scale
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, fs, 1)
        ty = max(y1 - 6, th + 6)
        cv2.rectangle(img, (x1, ty - th - 6), (x1 + tw + 8, ty + 2), color, -1)
        cv2.putText(img, label, (x1 + 4, ty - 3), cv2.FONT_HERSHEY_SIMPLEX, fs, (255, 255, 255), max(1, int(scale)), cv2.LINE_AA)
    return img


def save_image(img: np.ndarray, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tofile(str(path))


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)

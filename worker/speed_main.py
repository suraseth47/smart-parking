"""ตัวประมวลผลตรวจจับความเร็ว (แยกจาก worker หลัก ไม่ให้งานตรวจช่องจอดช้าลง)

รันด้วย `python -m worker.speed_main` (บริการ speed ใน docker-compose.yml)
ทุก 3 วินาที: ทำงานที่รอคิว (กดวัดเอง / ไฟล์อัปโหลด) ก่อน แล้วสร้างงานวัดเป็นรอบของกล้องที่เปิดไว้
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from core.camera_utils import build_camera_url
from core.config import get_detector_model_path
from core.db import SessionLocal
from core.models import Camera, SpeedEvent, SpeedJob
from core.speed_files import find_upload, remove_job_files, result_image_path
from worker.detector import OnnxYoloxDetector
from worker.speed_run import MAX_UPLOAD_SECONDS, analyze_clip, read_frames, save_image

TICK_SECONDS = 3
AUTO_JOB_KEEP_DAYS = 90      # งานวัดอัตโนมัติ + รายการรถ เก็บ 90 วัน
UPLOAD_KEEP_DAYS = 7         # ไฟล์วิดีโอที่อัปโหลด ลบหลัง 7 วัน (ผลวิเคราะห์ยังอยู่)

_last_prune: datetime | None = None


def run_forever() -> None:
    model_path = get_detector_model_path()
    print(f"[speed] ใช้โมเดล {model_path.name}", flush=True)
    detector = OnnxYoloxDetector(model_path)
    _recover_stuck_jobs()
    while True:
        try:
            run_cycle(detector)
        except Exception as exc:  # งานหนึ่งพังไม่ให้ทั้งบริการหยุด
            print(f"[speed] ผิดพลาด: {exc}", flush=True)
        time.sleep(TICK_SECONDS)


def _recover_stuck_jobs() -> None:
    """เริ่มบริการใหม่ระหว่างวิเคราะห์ (เช่น อัปเดตเวอร์ชัน) → งานที่ค้าง running กลับเข้าคิว"""
    db = SessionLocal()
    try:
        for job in db.scalars(select(SpeedJob).where(SpeedJob.status == "running")):
            job.status = "queued"
        db.commit()
    finally:
        db.close()


def run_cycle(detector: OnnxYoloxDetector) -> None:
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        _schedule_auto_jobs(db, now)
        job = db.scalars(select(SpeedJob).where(SpeedJob.status == "queued").order_by(SpeedJob.id)).first()
        if job is not None:
            run_job(db, job, detector)
        _maybe_prune(db, now)
    finally:
        db.close()


def _schedule_auto_jobs(db: Session, now: datetime) -> None:
    """กล้องที่เปิด "วัดเป็นรอบ" และครบรอบแล้ว → สร้างงานเข้าคิว (ไม่ซ้อนถ้ายังมีงานค้าง)"""
    cameras = db.scalars(select(Camera).where(Camera.enabled.is_(True), Camera.speed_config.is_not(None))).all()
    for camera in cameras:
        cfg = camera.speed_config or {}
        if not cfg.get("enabled") or len(cfg.get("points") or []) != 4:
            continue
        pending = db.scalar(select(func.count()).select_from(SpeedJob).where(
            SpeedJob.camera_id == camera.id, SpeedJob.status.in_(("queued", "running"))))
        if pending:
            continue
        last = db.scalar(select(func.max(SpeedJob.created_at)).where(
            SpeedJob.camera_id == camera.id, SpeedJob.trigger == "auto"))
        if last is not None and now - last < timedelta(minutes=int(cfg.get("interval_min", 15))):
            continue
        db.add(SpeedJob(camera_id=camera.id, source="camera", trigger="auto", status="queued", config=dict(cfg)))
    db.commit()


def run_job(db: Session, job: SpeedJob, detector: OnnxYoloxDetector) -> None:
    job.status, job.started_at, job.error = "running", datetime.utcnow(), None
    db.commit()
    cfg = job.config or {}
    try:
        if job.source == "camera":
            camera = db.get(Camera, job.camera_id) if job.camera_id else None
            if camera is None:
                raise RuntimeError("ไม่พบกล้องของงานนี้")
            url = build_camera_url(camera)
            live = url.lower().startswith(("rtsp://", "rtsps://", "http://", "https://"))  # ไฟล์วิดีโอ (ทดสอบ) อ่านตามเวลาของคลิป
            frames = read_frames(url, live=live, seconds=cfg.get("clip_s", 8), fps=cfg.get("fps", 8))
        else:
            path = find_upload(job.id)
            if path is None:
                raise RuntimeError("ไม่พบไฟล์วิดีโอ (ไฟล์ถูกลบหลัง 7 วัน — อัปโหลดใหม่)")
            frames = read_frames(str(path), live=False, seconds=MAX_UPLOAD_SECONDS, fps=cfg.get("fps", 8))
        result = analyze_clip(frames, cfg, detector)
    except Exception as exc:
        job.status, job.error, job.finished_at = "error", str(exc)[:250], datetime.utcnow()
        db.commit()
        return

    db.execute(delete(SpeedEvent).where(SpeedEvent.job_id == job.id))  # วิเคราะห์ซ้ำ → ล้างผลเดิม
    for e in result.events:
        db.add(SpeedEvent(
            job_id=job.id, camera_id=job.camera_id, at=job.started_at + timedelta(seconds=e["t"]),
            track_no=e["track_no"], kind=e["kind"], speed_kmh=e["speed_kmh"],
            direction=e["direction"], over_limit=e["over_limit"],
        ))
    if result.image is not None:
        save_image(result.image, result_image_path(job.id))
    job.summary, job.frame_w, job.frame_h = result.summary, result.frame_w, result.frame_h
    job.status, job.finished_at = "done", datetime.utcnow()
    db.commit()
    print(f"[speed] งาน #{job.id} เสร็จ: {result.summary['count']} คัน", flush=True)


def _maybe_prune(db: Session, now: datetime) -> None:
    """ทุกชั่วโมง: ลบงานอัตโนมัติเก่า และไฟล์วิดีโออัปโหลดเก่า"""
    global _last_prune
    if _last_prune is not None and now - _last_prune < timedelta(hours=1):
        return
    _last_prune = now
    old_auto = db.scalars(select(SpeedJob).where(
        SpeedJob.trigger == "auto", SpeedJob.created_at < now - timedelta(days=AUTO_JOB_KEEP_DAYS))).all()
    for job in old_auto:
        remove_job_files(job.id)
        db.delete(job)
    for job in db.scalars(select(SpeedJob).where(
            SpeedJob.source == "upload", SpeedJob.created_at < now - timedelta(days=UPLOAD_KEEP_DAYS))):
        path = find_upload(job.id)
        if path is not None:
            path.unlink()
    db.commit()


if __name__ == "__main__":
    run_forever()

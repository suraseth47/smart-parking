"""API เมนูตรวจจับความเร็ว — ตั้งกรอบอ้างอิงต่อกล้อง, สั่งวัด, อัปโหลดคลิปทดสอบ, ดูผล

งานหนัก (อ่านวิดีโอ + AI) ทำที่บริการ speed (worker/speed_main.py) — API แค่สร้างงานเข้าคิว
ไม่เก็บภาพรายคัน และไม่อ่านป้ายทะเบียน (PDPA)
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import cv2
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.camera_utils import build_camera_url, snapshot_path
from core.db import get_db
from core.models import AuditLog, Camera, SpeedEvent, SpeedJob
from core.speed_files import (
    VIDEO_SUFFIXES,
    first_frame_path,
    remove_job_files,
    result_image_path,
    upload_path,
)
from web.deps import CurrentUser, require_permission, verify_csrf
from web.site_access import ensure_camera, restrict
from worker.capture import grab_frame
from worker.speed import DEFAULT_CONFIG, summarize, validate_config

router = APIRouter(prefix="/api/admin/speed", tags=["speed"])
need_speed = require_permission("speed")

MAX_UPLOAD_MB = 300
CHUNK = 1024 * 1024


class ConfigIn(BaseModel):
    enabled: bool = False
    points: list[list[float]]
    width_m: float
    length_m: float
    limit_kmh: int = 60
    interval_min: int = 15
    clip_s: int = 8
    fps: int = 8


# ---------- แปลงเป็น JSON ----------
def _job_out(job: SpeedJob, camera_name: str | None = None) -> dict:
    return {
        "id": job.id, "camera_id": job.camera_id, "camera_name": camera_name,
        "source": job.source, "trigger": job.trigger, "file_name": job.file_name,
        "status": job.status, "error": job.error, "config": job.config, "summary": job.summary,
        "frame_w": job.frame_w, "frame_h": job.frame_h,
        "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at,
        "first_frame_url": f"/api/admin/speed/jobs/{job.id}/image?kind=first" if job.source == "upload" else None,
        "image_url": f"/api/admin/speed/jobs/{job.id}/image" if job.status == "done" else None,
    }


def _visible_cameras(db: Session, user: CurrentUser) -> list[Camera]:
    q = select(Camera).order_by(Camera.sort_order, Camera.id)
    return list(db.scalars(restrict(q, Camera.site_id, user)))


def _ensure_job(db: Session, user: CurrentUser, job_id: int) -> SpeedJob:
    job = db.get(SpeedJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ไม่พบงานนี้")
    if job.camera_id is not None:
        ensure_camera(user, db.get(Camera, job.camera_id))
    return job


def _clean_config(data: ConfigIn) -> dict:
    try:
        return validate_config(data.model_dump())
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


# ---------- ภาพรวม ----------
@router.get("/overview")
def overview(db: Session = Depends(get_db), user: CurrentUser = Depends(need_speed)):
    cameras = _visible_cameras(db, user)
    names = {c.id: c.name for c in cameras}
    jobs_q = select(SpeedJob).order_by(SpeedJob.id.desc()).limit(30)
    if user.site_ids is not None:
        jobs_q = jobs_q.where((SpeedJob.camera_id.in_(list(names) or [-1])) | SpeedJob.camera_id.is_(None))
    jobs = db.scalars(jobs_q).all()
    return {
        "defaults": DEFAULT_CONFIG,
        "cameras": [
            {"id": c.id, "name": c.name, "enabled": c.enabled, "config": c.speed_config,
             "snapshot_url": f"/api/admin/speed/cameras/{c.id}/frame"}
            for c in cameras
        ],
        "jobs": [_job_out(j, names.get(j.camera_id)) for j in jobs],
    }


@router.get("/cameras/{camera_id}/frame")
def camera_frame(camera_id: int, fresh: bool = False, db: Session = Depends(get_db), user: CurrentUser = Depends(need_speed)):
    """ภาพล่าสุดของกล้องสำหรับวางกรอบอ้างอิง (fresh=1 ดึงภาพใหม่จากกล้อง)"""
    camera = ensure_camera(user, db.get(Camera, camera_id))
    path = snapshot_path(camera.id)
    if fresh or not path.exists():
        try:
            frame = grab_frame(build_camera_url(camera))
        except RuntimeError as exc:
            if not path.exists():
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, "ดึงภาพจากกล้องไม่ได้") from exc
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            cv2.imencode(".jpg", frame)[1].tofile(str(path))
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@router.put("/cameras/{camera_id}")
def save_camera_config(
    camera_id: int, data: ConfigIn, db: Session = Depends(get_db),
    user: CurrentUser = Depends(need_speed), _csrf: None = Depends(verify_csrf),
):
    camera = ensure_camera(user, db.get(Camera, camera_id))
    camera.speed_config = _clean_config(data)
    db.add(AuditLog(user_id=user.id, action="update_speed_config", target=camera.name[:100],
                    detail={"limit_kmh": camera.speed_config["limit_kmh"], "enabled": camera.speed_config["enabled"]}))
    db.commit()
    return {"ok": True, "config": camera.speed_config}


@router.post("/cameras/{camera_id}/run")
def run_camera(
    camera_id: int, db: Session = Depends(get_db),
    user: CurrentUser = Depends(need_speed), _csrf: None = Depends(verify_csrf),
):
    camera = ensure_camera(user, db.get(Camera, camera_id))
    if not camera.speed_config or len(camera.speed_config.get("points") or []) != 4:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "กรุณาวางกรอบอ้างอิงและบันทึกก่อน")
    busy = db.scalar(select(func.count()).select_from(SpeedJob).where(
        SpeedJob.camera_id == camera.id, SpeedJob.status.in_(("queued", "running"))))
    if busy:
        raise HTTPException(status.HTTP_409_CONFLICT, "กล้องนี้มีงานวัดค้างอยู่ รอให้เสร็จก่อน")
    job = SpeedJob(camera_id=camera.id, source="camera", trigger="manual", status="queued",
                   config=dict(camera.speed_config), created_by=user.id)
    db.add(job)
    db.add(AuditLog(user_id=user.id, action="run_speed_job", target=camera.name[:100]))
    db.commit()
    return _job_out(job, camera.name)


# ---------- อัปโหลดคลิปทดสอบ ----------
@router.post("/upload")
async def upload_video(
    file: UploadFile = File(...), db: Session = Depends(get_db),
    user: CurrentUser = Depends(need_speed), _csrf: None = Depends(verify_csrf),
):
    name = Path(file.filename or "video.mp4").name
    suffix = Path(name).suffix.lower()
    if suffix not in VIDEO_SUFFIXES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "รองรับไฟล์ .mp4 .avi .mov .mkv .m4v .ts")
    job = SpeedJob(source="upload", trigger="manual", status="draft", file_name=name[:200], created_by=user.id)
    db.add(job)
    db.flush()
    dest = upload_path(job.id, suffix)
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    with dest.open("wb") as out:
        while chunk := await file.read(CHUNK):
            size += len(chunk)
            if size > MAX_UPLOAD_MB * CHUNK:
                out.close()
                dest.unlink(missing_ok=True)
                db.rollback()
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, f"ไฟล์ใหญ่เกิน {MAX_UPLOAD_MB} MB")
            out.write(chunk)
    cap = cv2.VideoCapture(str(dest))
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        dest.unlink(missing_ok=True)
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "อ่านไฟล์วิดีโอนี้ไม่ได้ ลองแปลงเป็น .mp4 (H.264)")
    first = first_frame_path(job.id)
    first.parent.mkdir(parents=True, exist_ok=True)
    cv2.imencode(".jpg", frame)[1].tofile(str(first))
    job.frame_h, job.frame_w = frame.shape[:2]
    db.add(AuditLog(user_id=user.id, action="upload_speed_video", target=name[:100], detail={"size_mb": round(size / CHUNK, 1)}))
    db.commit()
    return _job_out(job)


@router.put("/jobs/{job_id}/run")
def run_upload(
    job_id: int, data: ConfigIn, db: Session = Depends(get_db),
    user: CurrentUser = Depends(need_speed), _csrf: None = Depends(verify_csrf),
):
    """ไฟล์อัปโหลด: ตั้งกรอบอ้างอิงแล้วเข้าคิววิเคราะห์ (วิเคราะห์ซ้ำด้วยกรอบใหม่ได้)"""
    job = _ensure_job(db, user, job_id)
    if job.source != "upload":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "งานจากกล้องให้กดวัดใหม่ที่กล้อง")
    if job.status in ("queued", "running"):
        raise HTTPException(status.HTTP_409_CONFLICT, "งานนี้กำลังวิเคราะห์อยู่")
    job.config = _clean_config(data)
    job.status, job.summary, job.error, job.finished_at = "queued", None, None, None
    db.commit()
    return _job_out(job)


# ---------- ผลลัพธ์ ----------
@router.get("/jobs/{job_id}")
def get_job(job_id: int, db: Session = Depends(get_db), user: CurrentUser = Depends(need_speed)):
    job = _ensure_job(db, user, job_id)
    camera = db.get(Camera, job.camera_id) if job.camera_id else None
    events = db.scalars(select(SpeedEvent).where(SpeedEvent.job_id == job.id).order_by(SpeedEvent.at)).all()
    out = _job_out(job, camera.name if camera else None)
    out["events"] = [
        {"track_no": e.track_no, "kind": e.kind, "speed_kmh": e.speed_kmh, "direction": e.direction,
         "over_limit": e.over_limit, "at": e.at}
        for e in events
    ]
    return out


@router.get("/jobs/{job_id}/image")
def job_image(job_id: int, kind: str = "result", db: Session = Depends(get_db), user: CurrentUser = Depends(need_speed)):
    job = _ensure_job(db, user, job_id)
    path = first_frame_path(job.id) if kind == "first" else result_image_path(job.id)
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ยังไม่มีภาพ")
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_job(
    job_id: int, db: Session = Depends(get_db),
    user: CurrentUser = Depends(need_speed), _csrf: None = Depends(verify_csrf),
):
    job = _ensure_job(db, user, job_id)
    if job.status == "running":
        raise HTTPException(status.HTTP_409_CONFLICT, "งานนี้กำลังวิเคราะห์อยู่ ลบไม่ได้")
    remove_job_files(job.id)
    db.add(AuditLog(user_id=user.id, action="delete_speed_job", target=f"#{job.id} {job.file_name or ''}"[:100]))
    db.delete(job)
    db.commit()


@router.get("/stats")
def stats(camera_id: int, days: int = 7, db: Session = Depends(get_db), user: CurrentUser = Depends(need_speed)):
    """สรุปความเร็วของกล้องย้อนหลัง N วัน (จากทุกงาน) + รายชั่วโมง (เวลาไทย)"""
    camera = ensure_camera(user, db.get(Camera, camera_id))
    days = max(1, min(days, 90))
    since = datetime.utcnow() - timedelta(days=days)
    events = db.scalars(select(SpeedEvent).where(SpeedEvent.camera_id == camera.id, SpeedEvent.at >= since)).all()
    limit = int((camera.speed_config or {}).get("limit_kmh", 60))
    rows = [{"kind": e.kind, "speed_kmh": e.speed_kmh} for e in events]
    hourly: dict[int, list[float]] = {}
    for e in events:
        hour = (e.at + timedelta(hours=7)).hour
        hourly.setdefault(hour, []).append(e.speed_kmh)
    return {
        "days": days,
        "summary": summarize(rows, limit),
        "hourly": [
            {"hour": h, "count": len(v), "avg_kmh": round(sum(v) / len(v), 1)}
            for h, v in sorted(hourly.items())
        ],
    }

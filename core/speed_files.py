"""ตำแหน่งไฟล์ของเมนูตรวจจับความเร็ว (web และ worker ใช้ร่วมกัน) — ทั้งหมดอยู่ใต้ data/speed/"""
from __future__ import annotations

from pathlib import Path

from core.config import get_settings

VIDEO_SUFFIXES = (".mp4", ".avi", ".mov", ".mkv", ".m4v", ".ts")


def speed_dir() -> Path:
    return get_settings().data_dir / "speed"


def upload_path(job_id: int, suffix: str) -> Path:
    """ไฟล์วิดีโอที่อัปโหลดมาทดสอบ (ลบอัตโนมัติหลัง 7 วัน)"""
    return speed_dir() / "uploads" / f"job_{job_id}{suffix}"


def find_upload(job_id: int) -> Path | None:
    folder = speed_dir() / "uploads"
    for suffix in VIDEO_SUFFIXES:
        path = folder / f"job_{job_id}{suffix}"
        if path.exists():
            return path
    return None


def first_frame_path(job_id: int) -> Path:
    """ภาพแรกของคลิป ใช้วางกรอบอ้างอิง"""
    return speed_dir() / f"job_{job_id}_first.jpg"


def result_image_path(job_id: int) -> Path:
    """ภาพผลพร้อมกรอบรถและป้ายความเร็ว"""
    return speed_dir() / f"job_{job_id}.jpg"


def remove_job_files(job_id: int) -> None:
    for path in (first_frame_path(job_id), result_image_path(job_id), find_upload(job_id)):
        if path is not None and path.exists():
            path.unlink()

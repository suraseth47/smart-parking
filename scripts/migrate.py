"""อัปเดตฐานข้อมูล (alembic upgrade head) ทีละโปรเซส — ใช้ตอนเริ่ม container ของ web และ worker

สองตัวเริ่มพร้อมกัน ถ้ามี migration ใหม่จะชนกันได้ (worker ล้มแล้ว restart 1 รอบ)
จึงล็อกไฟล์ data/.migrate.lock ก่อน ตัวที่มาทีหลังจะรอจนตัวแรกเสร็จ แล้วพบว่าเป็นรุ่นล่าสุดแล้ว
"""
from __future__ import annotations

import fcntl
from pathlib import Path

from alembic.config import main as alembic_main

LOCK = Path(__file__).resolve().parent.parent / "data" / ".migrate.lock"


def run() -> None:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        alembic_main(argv=["upgrade", "head"])


if __name__ == "__main__":
    run()

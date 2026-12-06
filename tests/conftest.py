"""ตั้งค่าร่วมของ pytest — สร้างภาพตัวอย่างเองถ้ายังไม่มี (โฟลเดอร์ data/ ไม่ขึ้น GitHub)"""
from pathlib import Path

import cv2
import numpy as np
import pytest

SAMPLE_FRAME = Path("data/samples/sample_frame.jpg")


def _synthetic_frame() -> np.ndarray:
    """ภาพลานจอดจำลอง 1280x720 มีลวดลายพอให้จับจุดเด่น (ใช้ทดสอบกล้องถูกขยับ)"""
    rng = np.random.default_rng(7)
    img = np.full((720, 1280, 3), 90, np.uint8)
    for _ in range(160):
        x, y = int(rng.integers(0, 1230)), int(rng.integers(0, 680))
        w, h = int(rng.integers(20, 140)), int(rng.integers(15, 90))
        color = tuple(int(c) for c in rng.integers(0, 255, 3))
        cv2.rectangle(img, (x, y), (x + w, y + h), color, -1)
        cv2.circle(img, (x + w // 2, y), int(rng.integers(4, 18)), tuple(255 - c for c in color), -1)
    for i in range(0, 1280, 90):
        cv2.line(img, (i, 360), (i + 60, 719), (240, 240, 240), 3)
    return img


@pytest.fixture(scope="session", autouse=True)
def sample_frame() -> Path:
    if not SAMPLE_FRAME.exists():
        SAMPLE_FRAME.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(SAMPLE_FRAME), _synthetic_frame())
    return SAMPLE_FRAME

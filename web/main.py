"""จุดเริ่มต้นของ web service (FastAPI)"""
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from web.ip_allowlist import IPAllowlistMiddleware
from web.routers import (
    admin_pages,
    audit,
    auth,
    calibration,
    cameras,
    chat_alert,
    cctv,
    showcase,
    export,
    health,
    line_webhook,
    sites,
    live,
    override,
    public,
    reports,
    settings,
    slots,
    speed,
    users,
    validation,
    zones,
)

app = FastAPI(title="Smart Parking")
app.add_middleware(IPAllowlistMiddleware)  # NFR-12: จำกัด IP เข้าหลังบ้าน (ตั้งค่าได้ผ่าน UI)
app.include_router(auth.router)
app.include_router(cameras.router)
app.include_router(zones.router)
app.include_router(sites.router)
app.include_router(slots.router)
app.include_router(health.router)
app.include_router(live.router)
app.include_router(cctv.router)
app.include_router(showcase.router)
app.include_router(override.router)
app.include_router(reports.router)
app.include_router(audit.router)
app.include_router(export.router)
app.include_router(validation.router)
app.include_router(speed.router)
app.include_router(calibration.router)
app.include_router(settings.router)
app.include_router(chat_alert.router)
app.include_router(line_webhook.router)
app.include_router(users.admin_router)
app.include_router(users.public_router)
app.include_router(users.page_router)
app.include_router(admin_pages.router)
app.include_router(public.router)

app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    """บังคับให้เบราว์เซอร์ revalidate ไฟล์ static ทุกครั้ง (เช็ค ETag ถูกๆ) แทนที่จะ
    cache ไว้เฉยๆ โดยไม่ถามเลย — บาง browser (เช่น Safari บนมือถือ) cache CSS/JS
    ค้างนานผิดปกติถ้าไม่มี Cache-Control กำกับไว้ชัดเจน ทำให้เห็นหน้าเว็บเก่าแม้ deploy
    โค้ดใหม่ไปแล้ว
    """
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

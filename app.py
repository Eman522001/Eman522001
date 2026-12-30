from pathlib import Path
import ipaddress
import socket
import uuid
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
import yt_dlp

BASE = Path(__file__).resolve().parent
DOWNLOADS = BASE / "downloads"
DOWNLOADS.mkdir(exist_ok=True)

app = FastAPI(title="My Video Downloader")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

class InspectRequest(BaseModel):
    url: HttpUrl

class DownloadRequest(BaseModel):
    url: HttpUrl
    format_id: str | None = None

def validate_url(url: str):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "يرجى إدخال رابط HTTP أو HTTPS صالح.")
    try:
        addresses = socket.getaddrinfo(parsed.hostname, None)
        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])
            if not ip.is_global:
                raise HTTPException(400, "هذا العنوان غير مسموح.")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "تعذر التحقق من عنوان الموقع.")

@app.get("/", response_class=HTMLResponse)
def home():
    return (BASE / "static" / "index.html").read_text(encoding="utf-8")

@app.post("/api/inspect")
def inspect(req: InspectRequest):
    url = str(req.url)
    validate_url(url)
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        formats = []
        for f in info.get("formats", []):
            if f.get("vcodec") == "none":
                continue
            formats.append({
                "format_id": str(f.get("format_id", "")),
                "label": f.get("format_note") or (f'{f.get("height")}p' if f.get("height") else f.get("ext", "متاح")),
                "ext": f.get("ext", ""),
                "height": f.get("height") or 0,
                "has_audio": f.get("acodec") != "none",
            })
        formats.sort(key=lambda x: (x["height"], x["has_audio"]), reverse=True)
        return {"title": info.get("title") or "فيديو", "formats": formats[:60]}
    except Exception as e:
        raise HTTPException(422, f"تعذر تحليل الرابط: {str(e)[:350]}")

@app.post("/api/download")
def download(req: DownloadRequest):
    url = str(req.url)
    validate_url(url)
    job = uuid.uuid4().hex
    outtmpl = str(DOWNLOADS / f"{job}_%(title).70s.%(ext)s")
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "outtmpl": outtmpl, "format": req.format_id or "bv*+ba/b",
            "merge_output_format": "mp4", "restrictfilenames": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        matches = sorted(DOWNLOADS.glob(f"{job}_*"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not matches:
            raise RuntimeError("لم يتم العثور على الملف الناتج.")
        return {"filename": matches[0].name, "download_url": f"/api/file/{matches[0].name}"}
    except Exception as e:
        raise HTTPException(422, f"فشل التنزيل: {str(e)[:350]}")

@app.get("/api/file/{filename}")
def get_file(filename: str):
    if Path(filename).name != filename:
        raise HTTPException(400, "اسم ملف غير صالح.")
    p = DOWNLOADS / filename
    if not p.is_file():
        raise HTTPException(404, "الملف غير موجود.")
    return FileResponse(p, filename=p.name, media_type="application/octet-stream")

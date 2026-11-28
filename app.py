import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Liquid Music Server", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Simple in-memory TTL cache for extracted audio stream URLs (15 minutes)
_STREAM_CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 900


def _clean_cache() -> None:
    now = time.time()
    expired = [k for k, v in _STREAM_CACHE.items() if now - v["ts"] > CACHE_TTL_SECONDS]
    for k in expired:
        _STREAM_CACHE.pop(k, None)


def _extract_audio_info(video_id: str) -> Dict[str, Any]:
    _clean_cache()
    cached = _STREAM_CACHE.get(video_id)
    if cached and (time.time() - cached["ts"] < CACHE_TTL_SECONDS):
        return cached

    url = f"https://www.youtube.com/watch?v={video_id}"
    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info or not info.get("url"):
        raise HTTPException(status_code=404, detail="تعذر استخراج الصوت لهذا المقطع")

    entry = {
        "ts": time.time(),
        "url": info["url"],
        "mime": "audio/mp4" if info.get("ext") in ("m4a", "mp4") else "audio/webm",
        "headers": info.get("http_headers") or {},
        "duration": info.get("duration") or 0,
        "title": info.get("title") or video_id,
        "artist": info.get("uploader") or info.get("channel") or "YouTube",
    }
    _STREAM_CACHE[video_id] = entry
    return entry


@app.get("/")
def serve_index() -> FileResponse:
    root_index = BASE_DIR / "index.html"
    if root_index.exists():
        return FileResponse(root_index)
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/api/search")
def search_tracks(
    q: str = Query(..., min_length=1, description="اسم الأغنية أو الفنان"),
    limit: int = Query(15, ge=1, le=25),
) -> Dict[str, List[Dict[str, Any]]]:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
    }
    search_query = f"ytsearch{limit}:{q}"
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            result = ydl.extract_info(search_query, download=False)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"فشل البحث: {exc}")

    entries = (result or {}).get("entries") or []
    tracks: List[Dict[str, Any]] = []
    for item in entries:
        if not item or not item.get("id"):
            continue
        vid = item["id"]
        tracks.append(
            {
                "id": vid,
                "title": item.get("title") or "مقطع بدون عنوان",
                "artist": item.get("channel") or item.get("uploader") or "YouTube Audio",
                "duration": int(item.get("duration") or 0),
                "artwork": f"/api/artwork/{vid}",
                "audioUrl": f"/api/stream/{vid}",
                "sourceUrl": f"https://www.youtube.com/watch?v={vid}",
            }
        )
    return {"results": tracks}


@app.get("/api/artwork/{video_id}")
async def proxy_artwork(video_id: str) -> Response:
    candidates = [
        f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
    ]
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        for img_url in candidates:
            try:
                r = await client.get(img_url)
                if r.status_code == 200 and r.content:
                    return Response(
                        content=r.content,
                        media_type=r.headers.get("content-type", "image/jpeg"),
                        headers={
                            "Cache-Control": "public, max-age=86400",
                            "Access-Control-Allow-Origin": "*",
                        },
                    )
            except Exception:
                continue
    raise HTTPException(status_code=404, detail="Artwork not found")


@app.get("/api/stream/{video_id}")
async def stream_audio(video_id: str, request: Request) -> StreamingResponse:
    info = _extract_audio_info(video_id)
    upstream_url: str = info["url"]
    req_headers: Dict[str, str] = {
        "User-Agent": info["headers"].get(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        )
    }
    range_header: Optional[str] = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    upstream_req = client.build_request("GET", upstream_url, headers=req_headers)
    upstream_resp = await client.send(upstream_req, stream=True)

    if upstream_resp.status_code not in (200, 206):
        await upstream_resp.aclose()
        await client.aclose()
        # Invalidate cache and retry once
        _STREAM_CACHE.pop(video_id, None)
        raise HTTPException(status_code=502, detail="تعذر بث الصوت حالياً")

    resp_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
    }
    for h in ("content-length", "content-range", "content-type"):
        if h in upstream_resp.headers:
            resp_headers[h.title()] = upstream_resp.headers[h]

    async def body_iter():
        try:
            async for chunk in upstream_resp.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream_resp.aclose()
            await client.aclose()

    return StreamingResponse(
        body_iter(),
        status_code=upstream_resp.status_code,
        media_type=upstream_resp.headers.get("content-type", info["mime"]),
        headers=resp_headers,
    )

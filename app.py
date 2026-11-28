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

app = FastAPI(title="Liquid Music Server", version="1.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

_STREAM_CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 900

YDL_EXTRACTOR_ARGS = {
    "youtube": {
        "player_client": ["ios", "android_vr", "android", "tv_embedded"],
    }
}


def _clean_cache() -> None:
    now = time.time()
    expired = [k for k, v in _STREAM_CACHE.items() if now - v["ts"] > CACHE_TTL_SECONDS]
    for k in expired:
        _STREAM_CACHE.pop(k, None)


def _pick_progressive_audio(info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    formats = (info or {}).get("formats") or []
    # Strictly prefer direct progressive HTTP/HTTPS audio (never m3u8/HLS) so HTML5 <audio> plays everywhere
    progressive = [
        f for f in formats
        if f.get("url")
        and f.get("acodec") not in (None, "none")
        and str(f.get("protocol", "")).startswith("http")
        and "m3u8" not in str(f.get("protocol", ""))
        and "m3u8" not in str(f.get("url", ""))
    ]
    if progressive:
        # Prefer mp3 or m4a
        mp3_or_m4a = [f for f in progressive if f.get("ext") in ("mp3", "m4a", "mp4")]
        return (mp3_or_m4a[-1] if mp3_or_m4a else progressive[-1])

    top_url = (info or {}).get("url")
    if top_url and "m3u8" not in top_url:
        return {
            "url": top_url,
            "ext": (info or {}).get("ext", "mp3"),
            "http_headers": (info or {}).get("http_headers") or {},
        }
    return None


def _extract_audio_info(track_id: str, force_refresh: bool = False) -> Dict[str, Any]:
    _clean_cache()
    if not force_refresh:
        cached = _STREAM_CACHE.get(track_id)
        if cached and (time.time() - cached["ts"] < CACHE_TTL_SECONDS):
            return cached

    if track_id.startswith("sc_"):
        cached_meta = _STREAM_CACHE.get("meta_" + track_id)
        if not cached_meta or not cached_meta.get("webpage_url"):
            raise HTTPException(status_code=404, detail="رابط المقطع غير متوفر، أعد البحث")
        target_url = cached_meta["webpage_url"]
    elif track_id.startswith("http"):
        target_url = track_id
    else:
        target_url = f"https://www.youtube.com/watch?v={track_id}"

    ydl_opts = {
        "format": "http_mp3_128/bestaudio[protocol^=http][ext=mp3]/bestaudio[protocol^=http][ext=m4a]/bestaudio[protocol^=http]/bestaudio",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "extractor_args": YDL_EXTRACTOR_ARGS,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"تعذر استخراج الصوت: {exc}")

    chosen = _pick_progressive_audio(info)
    if not chosen or not chosen.get("url"):
        raise HTTPException(status_code=404, detail="تعذر إيجاد صيغة صوت مباشرة")

    ext = chosen.get("ext", "mp3")
    mime = "audio/mpeg" if ext == "mp3" else ("audio/webm" if ext == "webm" else "audio/mp4")
    entry = {
        "ts": time.time(),
        "url": chosen["url"],
        "mime": mime,
        "headers": chosen.get("http_headers") or (info or {}).get("http_headers") or {},
        "duration": (info or {}).get("duration") or 0,
        "title": (info or {}).get("title") or track_id,
        "artist": (info or {}).get("uploader") or (info or {}).get("channel") or "Audio",
    }
    _STREAM_CACHE[track_id] = entry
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
        "extractor_args": YDL_EXTRACTOR_ARGS,
    }

    tracks: List[Dict[str, Any]] = []

    # Prioritize SoundCloud FIRST (never blocked on cloud IPs, full Arabic catalog), then YouTube
    for prefix, is_sc in ((f"scsearch{limit}:{q}", True), (f"ytsearch{min(limit, 8)}:{q}", False)):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                result = ydl.extract_info(prefix, download=False)
            entries = (result or {}).get("entries") or []
            for item in entries:
                if not item or not item.get("id"):
                    continue
                raw_id = str(item["id"])
                if is_sc:
                    webpage_url = item.get("url") or item.get("webpage_url") or ""
                    if not webpage_url:
                        continue
                    tid = "sc_" + raw_id
                    _STREAM_CACHE["meta_" + tid] = {"ts": time.time(), "webpage_url": webpage_url}
                    art = item.get("thumbnail") or ""
                    src_url = webpage_url
                else:
                    tid = raw_id
                    art = f"/api/artwork/{tid}"
                    src_url = f"https://www.youtube.com/watch?v={tid}"
                tracks.append(
                    {
                        "id": tid,
                        "title": item.get("title") or "مقطع بدون عنوان",
                        "artist": item.get("channel") or item.get("uploader") or ("SoundCloud" if is_sc else "YouTube Audio"),
                        "duration": int(item.get("duration") or 0),
                        "artwork": art,
                        "audioUrl": f"/api/stream/{tid}",
                        "sourceUrl": src_url,
                    }
                )
        except Exception:
            continue
        if len(tracks) >= limit:
            break

    if not tracks:
        raise HTTPException(status_code=502, detail="لم يتم العثور على نتائج")
    return {"results": tracks[:limit]}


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


@app.get("/api/stream/{track_id}")
async def stream_audio(track_id: str, request: Request) -> StreamingResponse:
    info = _extract_audio_info(track_id)
    req_headers: Dict[str, str] = dict(info.get("headers") or {})
    if "User-Agent" not in req_headers:
        req_headers["User-Agent"] = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"

    range_header: Optional[str] = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    upstream_req = client.build_request("GET", info["url"], headers=req_headers)
    upstream_resp = await client.send(upstream_req, stream=True)

    if upstream_resp.status_code not in (200, 206):
        await upstream_resp.aclose()
        info = _extract_audio_info(track_id, force_refresh=True)
        req_headers = dict(info.get("headers") or {})
        if range_header:
            req_headers["Range"] = range_header
        upstream_req = client.build_request("GET", info["url"], headers=req_headers)
        upstream_resp = await client.send(upstream_req, stream=True)

    if upstream_resp.status_code not in (200, 206):
        await upstream_resp.aclose()
        await client.aclose()
        _STREAM_CACHE.pop(track_id, None)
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

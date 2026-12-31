"""
Lightweight LiveView Streamer Backend.
Manages RTSP camera records in SQLite and syncs stream paths with MediaMTX.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from analytics import AnalyticsManager, SNAPSHOTS_DIR

load_dotenv(Path(__file__).parent / ".env")

logger = logging.getLogger("streamer")
MEDIAMTX_API = os.environ.get("MEDIAMTX_API_URL", "http://127.0.0.1:9997").rstrip("/")
MEDIAMTX_RTSP_PORT = os.environ.get("MEDIAMTX_RTSP_PORT", "8554")
DB_PATH = Path(os.environ.get("DB_PATH", str(Path(__file__).parent / "cameras.db")))
analytics_manager = AnalyticsManager(rtsp_port=MEDIAMTX_RTSP_PORT, db_path=DB_PATH)
_registration_errors: dict[str, str] = {}


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------
def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cameras (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                stream_name TEXT NOT NULL UNIQUE,
                rtsp_url TEXT NOT NULL,
                sub_stream_rtsp TEXT DEFAULT '',
                rtsp_transport TEXT DEFAULT 'automatic',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                track_id INTEGER,
                label TEXT NOT NULL,
                confidence REAL NOT NULL,
                zone TEXT DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_cam_time ON detections(camera_id, detected_at DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                stream_name TEXT NOT NULL,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                image_url TEXT DEFAULT ''
            )
            """
        )
        try:
            conn.execute("ALTER TABLE alerts ADD COLUMN image_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_state (
                camera_id INTEGER PRIMARY KEY,
                running INTEGER NOT NULL DEFAULT 0,
                features_json TEXT NOT NULL,
                ped_entering INTEGER NOT NULL DEFAULT 0,
                ped_leaving INTEGER NOT NULL DEFAULT 0,
                ltr INTEGER NOT NULL DEFAULT 0,
                rtl INTEGER NOT NULL DEFAULT 0,
                diagonal INTEGER NOT NULL DEFAULT 0,
                travel_times_json TEXT NOT NULL DEFAULT '[]',
                wait_times_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.commit()


def row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    return d


def slugify_stream_name(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_")
    return slug or "cam"


def make_unique_stream_name(conn: sqlite3.Connection, base: str, exclude_id: Optional[int] = None) -> str:
    candidate = base
    idx = 2
    while True:
        if exclude_id is None:
            exists = conn.execute(
                "SELECT 1 FROM cameras WHERE stream_name = ?", (candidate,)
            ).fetchone()
        else:
            exists = conn.execute(
                "SELECT 1 FROM cameras WHERE stream_name = ? AND id != ?",
                (candidate, exclude_id),
            ).fetchone()
        if not exists:
            return candidate
        candidate = f"{base}_{idx}"
        idx += 1


# ---------------------------------------------------------------------------
# MediaMTX integration
# ---------------------------------------------------------------------------
def _get_ffmpeg_bin() -> str:
    local_ffmpeg = Path(__file__).parent.parent / "ffmpeg.exe"
    if local_ffmpeg.exists():
        return str(local_ffmpeg)
    return "ffmpeg"


def _build_path_payload(source_url: str, rtsp_transport: str) -> dict:
    if source_url.startswith(("http://", "https://")):
        ffmpeg_bin = _get_ffmpeg_bin()
        return {
            "source": "publisher",
            "runOnInit": (
                f'"{ffmpeg_bin}" -re -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 '
                f'-i "{source_url}" -c:v copy -c:a libopus -rtsp_transport tcp '
                f'-f rtsp rtsp://127.0.0.1:{MEDIAMTX_RTSP_PORT}/$MTX_PATH'
            ),
            "runOnInitRestart": True,
            "maxReaders": 0,
        }
    return {
        "source": source_url,
        "sourceOnDemand": False,
        "rtspTransport": rtsp_transport or "automatic",
        "maxReaders": 0,
    }


def _upsert_mediamtx_path(path_name: str, payload: dict) -> dict:
    try:
        res = requests.post(
            f"{MEDIAMTX_API}/v3/config/paths/add/{path_name}",
            json=payload,
            timeout=5,
        )
        if res.status_code == 400 and "already exists" in res.text.lower():
            res = requests.patch(
                f"{MEDIAMTX_API}/v3/config/paths/patch/{path_name}",
                json=payload,
                timeout=5,
            )
        if res.status_code in (200, 201):
            return {"ok": True, "status_code": res.status_code}
        return {"ok": False, "status_code": res.status_code, "error": res.text}
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)}


def _delete_mediamtx_path(path_name: str) -> None:
    try:
        requests.delete(
            f"{MEDIAMTX_API}/v3/config/paths/delete/{path_name}",
            timeout=5,
        )
    except Exception:
        pass


def is_youtube_url(url: str) -> bool:
    u = (url or "").lower()
    return any(host in u for host in ("youtube.com/", "youtu.be/", "youtube-nocookie.com/"))


def resolve_youtube_stream_url(youtube_url: str) -> str:
    """Resolve a YouTube watch/live URL to a direct playable stream URL using yt-dlp."""
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError("yt-dlp is not installed. Run: pip install yt-dlp") from exc

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "best[protocol^=m3u8]/best[ext=mp4]/best",
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(youtube_url, download=False)
        if not info or not info.get("url"):
            raise RuntimeError("Could not extract playable stream URL from YouTube")
        return info["url"]


def register_camera_in_mediamtx(cam: dict) -> dict:
    stream_name = cam["stream_name"]
    source_url = cam["rtsp_url"]
    if is_youtube_url(source_url):
        try:
            source_url = resolve_youtube_stream_url(source_url)
        except Exception as exc:
            err = str(exc)
            logger.warning("Failed to resolve YouTube URL for '%s': %s", stream_name, err)
            _registration_errors[stream_name] = err
            return {"ok": False, "status_code": 0, "error": err}

    main_payload = _build_path_payload(source_url, cam.get("rtsp_transport", "automatic"))
    result = _upsert_mediamtx_path(stream_name, main_payload)
    if result.get("ok"):
        _registration_errors.pop(stream_name, None)
    else:
        err = result.get("error") or f"MediaMTX HTTP {result.get('status_code', 0)}"
        logger.warning("Failed to register '%s' in MediaMTX: %s", stream_name, err)
        _registration_errors[stream_name] = err

    if cam.get("sub_stream_rtsp"):
        sub_payload = _build_path_payload(cam["sub_stream_rtsp"], cam.get("rtsp_transport", "automatic"))
        _upsert_mediamtx_path(f"{stream_name}_sub", sub_payload)
    return result


def unregister_camera_from_mediamtx(stream_name: str) -> None:
    _registration_errors.pop(stream_name, None)
    _delete_mediamtx_path(stream_name)
    _delete_mediamtx_path(f"{stream_name}_sub")


def fetch_mediamtx_active_paths() -> Optional[dict[str, bool]]:
    """Returns {path_name: ready_bool} from MediaMTX runtime API, or None if unreachable."""
    try:
        res = requests.get(f"{MEDIAMTX_API}/v3/paths/list", timeout=3)
        if res.status_code != 200:
            return None
        items = res.json().get("items") or []
        return {item["name"]: bool(item.get("ready")) for item in items if "name" in item}
    except Exception:
        return None


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    analytics_manager.load_from_db()
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM cameras WHERE enabled = 1").fetchall()
        for row in rows:
            cam = row_to_dict(row)
            register_camera_in_mediamtx(cam)
            if analytics_manager.was_running(cam["id"]):
                analytics_manager.start(cam["id"], cam["stream_name"], target_fps=12.0)
    yield
    analytics_manager.stop_all()


app = FastAPI(title="Streamer LiveView API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class CameraCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    rtsp_url: str = Field(..., min_length=1)
    sub_stream_rtsp: Optional[str] = ""
    rtsp_transport: Literal["automatic", "tcp", "udp", "multicast"] = "automatic"


class CameraUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    rtsp_url: Optional[str] = Field(None, min_length=1)
    sub_stream_rtsp: Optional[str] = None
    rtsp_transport: Optional[Literal["automatic", "tcp", "udp", "multicast"]] = None


@app.get("/api/health")
def health():
    mtx_paths = fetch_mediamtx_active_paths()
    return {
        "status": "ok",
        "mediamtx_reachable": mtx_paths is not None,
        "active_paths": len(mtx_paths) if mtx_paths is not None else 0,
    }


@app.get("/api/cameras")
def list_cameras():
    active_paths = fetch_mediamtx_active_paths() or {}
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM cameras ORDER BY id DESC").fetchall()
    result = []
    for row in rows:
        cam = row_to_dict(row)
        cam["online"] = bool(active_paths.get(cam["stream_name"], False)) if cam["enabled"] else False
        cam["error"] = _registration_errors.get(cam["stream_name"], "") if cam["enabled"] else ""
        cam["has_sub_stream"] = bool(cam.get("sub_stream_rtsp"))
        cam["mediamtx_rtsp_url"] = f"rtsp://127.0.0.1:{MEDIAMTX_RTSP_PORT}/{cam['stream_name']}"
        cam["analytics"] = analytics_manager.status(cam["id"])
        result.append(cam)
    return result


@app.post("/api/cameras", status_code=201)
def create_camera(body: CameraCreate):
    rtsp_url = body.rtsp_url.strip()
    sub_url = (body.sub_stream_rtsp or "").strip()
    if not rtsp_url.startswith(("rtsp://", "rtsps://", "http://", "https://")):
        raise HTTPException(status_code=400, detail="Stream URL must start with rtsp://, rtsps://, http://, or https://")

    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        stream_name = make_unique_stream_name(conn, slugify_stream_name(body.name))
        cur = conn.execute(
            """
            INSERT INTO cameras (name, stream_name, rtsp_url, sub_stream_rtsp, rtsp_transport, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (body.name.strip(), stream_name, rtsp_url, sub_url, body.rtsp_transport, now),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                track_id INTEGER,
                label TEXT NOT NULL,
                confidence REAL NOT NULL,
                zone TEXT DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_cam_time ON detections(camera_id, detected_at DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                stream_name TEXT NOT NULL,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                image_url TEXT DEFAULT ''
            )
            """
        )
        try:
            conn.execute("ALTER TABLE alerts ADD COLUMN image_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_state (
                camera_id INTEGER PRIMARY KEY,
                running INTEGER NOT NULL DEFAULT 0,
                features_json TEXT NOT NULL,
                ped_entering INTEGER NOT NULL DEFAULT 0,
                ped_leaving INTEGER NOT NULL DEFAULT 0,
                ltr INTEGER NOT NULL DEFAULT 0,
                rtl INTEGER NOT NULL DEFAULT 0,
                diagonal INTEGER NOT NULL DEFAULT 0,
                travel_times_json TEXT NOT NULL DEFAULT '[]',
                wait_times_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.commit()
        row = conn.execute("SELECT * FROM cameras WHERE id = ?", (cur.lastrowid,)).fetchone()

    cam = row_to_dict(row)
    mtx = register_camera_in_mediamtx(cam)
    cam["mediamtx"] = mtx
    cam["has_sub_stream"] = bool(cam.get("sub_stream_rtsp"))
    return cam


@app.put("/api/cameras/{camera_id}")
def update_camera(camera_id: int, body: CameraUpdate):
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Camera not found")
        cur_data = row_to_dict(existing)

        new_name = body.name.strip() if body.name is not None else cur_data["name"]
        new_rtsp = body.rtsp_url.strip() if body.rtsp_url is not None else cur_data["rtsp_url"]
        new_sub = body.sub_stream_rtsp.strip() if body.sub_stream_rtsp is not None else cur_data["sub_stream_rtsp"]
        new_transport = body.rtsp_transport if body.rtsp_transport is not None else cur_data["rtsp_transport"]

        conn.execute(
            """
            UPDATE cameras
            SET name = ?, rtsp_url = ?, sub_stream_rtsp = ?, rtsp_transport = ?
            WHERE id = ?
            """,
            (new_name, new_rtsp, new_sub, new_transport, camera_id),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                track_id INTEGER,
                label TEXT NOT NULL,
                confidence REAL NOT NULL,
                zone TEXT DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_cam_time ON detections(camera_id, detected_at DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                stream_name TEXT NOT NULL,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                image_url TEXT DEFAULT ''
            )
            """
        )
        try:
            conn.execute("ALTER TABLE alerts ADD COLUMN image_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_state (
                camera_id INTEGER PRIMARY KEY,
                running INTEGER NOT NULL DEFAULT 0,
                features_json TEXT NOT NULL,
                ped_entering INTEGER NOT NULL DEFAULT 0,
                ped_leaving INTEGER NOT NULL DEFAULT 0,
                ltr INTEGER NOT NULL DEFAULT 0,
                rtl INTEGER NOT NULL DEFAULT 0,
                diagonal INTEGER NOT NULL DEFAULT 0,
                travel_times_json TEXT NOT NULL DEFAULT '[]',
                wait_times_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.commit()
        updated = row_to_dict(conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone())

    if updated["enabled"]:
        if not updated["sub_stream_rtsp"] and cur_data.get("sub_stream_rtsp"):
            _delete_mediamtx_path(f"{updated['stream_name']}_sub")
        updated["mediamtx"] = register_camera_in_mediamtx(updated)
    updated["has_sub_stream"] = bool(updated.get("sub_stream_rtsp"))
    return updated


@app.post("/api/cameras/{camera_id}/enable")
def enable_camera(camera_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Camera not found")
        conn.execute("UPDATE cameras SET enabled = 1 WHERE id = ?", (camera_id,))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                track_id INTEGER,
                label TEXT NOT NULL,
                confidence REAL NOT NULL,
                zone TEXT DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_cam_time ON detections(camera_id, detected_at DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                stream_name TEXT NOT NULL,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                image_url TEXT DEFAULT ''
            )
            """
        )
        try:
            conn.execute("ALTER TABLE alerts ADD COLUMN image_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_state (
                camera_id INTEGER PRIMARY KEY,
                running INTEGER NOT NULL DEFAULT 0,
                features_json TEXT NOT NULL,
                ped_entering INTEGER NOT NULL DEFAULT 0,
                ped_leaving INTEGER NOT NULL DEFAULT 0,
                ltr INTEGER NOT NULL DEFAULT 0,
                rtl INTEGER NOT NULL DEFAULT 0,
                diagonal INTEGER NOT NULL DEFAULT 0,
                travel_times_json TEXT NOT NULL DEFAULT '[]',
                wait_times_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.commit()
        cam = row_to_dict(conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone())
    cam["mediamtx"] = register_camera_in_mediamtx(cam)
    cam["has_sub_stream"] = bool(cam.get("sub_stream_rtsp"))
    return cam


@app.post("/api/cameras/{camera_id}/disable")
def disable_camera(camera_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Camera not found")
        conn.execute("UPDATE cameras SET enabled = 0 WHERE id = ?", (camera_id,))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                track_id INTEGER,
                label TEXT NOT NULL,
                confidence REAL NOT NULL,
                zone TEXT DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_cam_time ON detections(camera_id, detected_at DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                stream_name TEXT NOT NULL,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                image_url TEXT DEFAULT ''
            )
            """
        )
        try:
            conn.execute("ALTER TABLE alerts ADD COLUMN image_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_state (
                camera_id INTEGER PRIMARY KEY,
                running INTEGER NOT NULL DEFAULT 0,
                features_json TEXT NOT NULL,
                ped_entering INTEGER NOT NULL DEFAULT 0,
                ped_leaving INTEGER NOT NULL DEFAULT 0,
                ltr INTEGER NOT NULL DEFAULT 0,
                rtl INTEGER NOT NULL DEFAULT 0,
                diagonal INTEGER NOT NULL DEFAULT 0,
                travel_times_json TEXT NOT NULL DEFAULT '[]',
                wait_times_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.commit()
        cam = row_to_dict(conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone())
    analytics_manager.stop(camera_id)
    unregister_camera_from_mediamtx(cam["stream_name"])
    _delete_mediamtx_path(f"{cam['stream_name']}_analytics")
    cam["has_sub_stream"] = bool(cam.get("sub_stream_rtsp"))
    return cam


@app.delete("/api/cameras/{camera_id}")
def delete_camera(camera_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Camera not found")
        cam = row_to_dict(row)
        conn.execute("DELETE FROM cameras WHERE id = ?", (camera_id,))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                track_id INTEGER,
                label TEXT NOT NULL,
                confidence REAL NOT NULL,
                zone TEXT DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_cam_time ON detections(camera_id, detected_at DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                stream_name TEXT NOT NULL,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                image_url TEXT DEFAULT ''
            )
            """
        )
        try:
            conn.execute("ALTER TABLE alerts ADD COLUMN image_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_state (
                camera_id INTEGER PRIMARY KEY,
                running INTEGER NOT NULL DEFAULT 0,
                features_json TEXT NOT NULL,
                ped_entering INTEGER NOT NULL DEFAULT 0,
                ped_leaving INTEGER NOT NULL DEFAULT 0,
                ltr INTEGER NOT NULL DEFAULT 0,
                rtl INTEGER NOT NULL DEFAULT 0,
                diagonal INTEGER NOT NULL DEFAULT 0,
                travel_times_json TEXT NOT NULL DEFAULT '[]',
                wait_times_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.commit()
    analytics_manager.stop(camera_id)
    unregister_camera_from_mediamtx(cam["stream_name"])
    _delete_mediamtx_path(f"{cam['stream_name']}_analytics")
    return {"status": "deleted", "id": camera_id}


@app.post("/api/cameras/{camera_id}/analytics/start")
def start_analytics(camera_id: int, fps: float = 12.0):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Camera not found")
        cam = row_to_dict(row)
    if not cam["enabled"]:
        raise HTTPException(status_code=400, detail="Enable the camera before starting analytics")

    _upsert_mediamtx_path(
        f"{cam['stream_name']}_analytics",
        {"source": "publisher", "maxReaders": 0},
    )
    return analytics_manager.start(camera_id, cam["stream_name"], target_fps=fps)


@app.post("/api/cameras/{camera_id}/analytics/stop")
def stop_analytics(camera_id: int):
    return analytics_manager.stop(camera_id)


@app.post("/api/cameras/{camera_id}/analytics/reset")
def reset_analytics(camera_id: int):
    return analytics_manager.reset(camera_id)


class AnalyticsFeaturesUpdate(BaseModel):
    detection: Optional[bool] = None
    zones: Optional[bool] = None
    zone_alerts: Optional[bool] = None
    crowd_alert: Optional[bool] = None
    signal_violations: Optional[bool] = None
    bike_lane_safety: Optional[bool] = None
    dwell_stalled: Optional[bool] = None
    heatmap: Optional[bool] = None
    ped_crossing: Optional[bool] = None
    ped_direction: Optional[bool] = None
    ped_waiting: Optional[bool] = None
    crowd_density: Optional[bool] = None


@app.post("/api/cameras/{camera_id}/analytics/features")
def update_analytics_features(camera_id: int, body: AnalyticsFeaturesUpdate):
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    return analytics_manager.update_features(camera_id, updates)


@app.delete("/api/alerts")
def clear_alerts():
    analytics_manager.clear_alerts()
    return {"status": "cleared"}


@app.get("/api/alerts/snapshots/{filename}")
def get_alert_snapshot(filename: str):
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name.endswith(".jpg"):
        raise HTTPException(status_code=400, detail="Invalid snapshot filename")
    target = SNAPSHOTS_DIR / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return FileResponse(target, media_type="image/jpeg")


@app.websocket("/api/ws/alerts")
async def ws_alerts(websocket: WebSocket):
    await websocket.accept()
    last_id = 0
    try:
        seq, initial = analytics_manager.get_alerts(after_id=0)
        last_id = seq
        await websocket.send_json({"type": "snapshot", "alerts": initial})
        while True:
            seq, fresh = analytics_manager.get_alerts(after_id=last_id)
            if fresh:
                last_id = seq
                await websocket.send_json({"type": "alerts", "alerts": fresh})
            await asyncio.sleep(0.25)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass


@app.get("/api/cameras/{camera_id}/analytics")
def get_analytics(camera_id: int):
    return analytics_manager.status(camera_id)


@app.get("/api/cameras/{camera_id}/analytics/mjpeg")
def stream_analytics_mjpeg(camera_id: int):
    worker = analytics_manager.get_worker(camera_id)
    if not worker or not worker.running:
        raise HTTPException(status_code=404, detail="Analytics not running for this camera")

    def frame_generator():
        last_seq = -1
        while worker.running:
            seq, jpg = worker.wait_for_jpeg(last_seq, timeout=2.0)
            if jpg is not None and seq != last_seq:
                last_seq = seq
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
                )

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@app.websocket("/api/ws/analytics/{camera_id}")
async def ws_analytics_overlay(websocket: WebSocket, camera_id: int):
    await websocket.accept()
    last_seq = -1
    try:
        while True:
            payload = analytics_manager.overlay(camera_id)
            if payload.get("seq", 0) != last_seq or not payload.get("running"):
                last_seq = payload.get("seq", 0)
                await websocket.send_json(payload)
            await asyncio.sleep(0.05)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass


@app.get("/api/cameras/{camera_id}/detections")
def list_detections(camera_id: int, limit: int = 50):
    safe_limit = max(1, min(limit, 500))
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, camera_id, track_id, label, confidence, zone, detected_at
            FROM detections
            WHERE camera_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (camera_id, safe_limit),
        ).fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/cameras/{camera_id}/detections")
def clear_detections(camera_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM detections WHERE camera_id = ?", (camera_id,))
        conn.commit()
    return {"status": "cleared", "camera_id": camera_id}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("BACKEND_PORT", "8000"))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=True)

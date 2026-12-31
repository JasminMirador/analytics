"""
Lightweight YOLO + ByteTrack Analytics Worker for Streamer.
Reads RTSP from MediaMTX, tracks vehicles/cyclists/pedestrians, counts unique IDs
per class and per zone, and publishes an annotated stream back to MediaMTX.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import cv2
import numpy as np
from ultralytics import YOLO

TARGET_CLASSES: Dict[int, str] = {
    0: "person",
    1: "bicycle",
    2: "car",
    3: "motorcycle",
    5: "bus",
    7: "truck",
}

CLASS_COLORS: Dict[str, Tuple[int, int, int]] = {
    "person": (80, 220, 100),
    "bicycle": (255, 200, 50),
    "car": (240, 160, 40),
    "motorcycle": (255, 120, 180),
    "bus": (60, 140, 255),
    "truck": (60, 90, 255),
}

# Default normalized zones (0..1) for intersection view: crosswalk, bike_lane, road
DEFAULT_ZONES: Dict[str, List[List[float]]] = {
    "crosswalk": [[0.0, 0.35], [0.64, 0.40], [0.40, 1.0], [0.0, 1.0]],
    "bike_lane": [[0.64, 0.40], [0.71, 0.41], [0.49, 1.0], [0.40, 1.0]],
    "road": [[0.71, 0.41], [1.0, 0.45], [1.0, 1.0], [0.49, 1.0]],
}

ZONE_COLORS: Dict[str, Tuple[int, int, int]] = {
    "crosswalk": (255, 210, 60),
    "bike_lane": (80, 80, 255),
    "road": (200, 200, 200),
}

DEFAULT_FEATURES: Dict[str, bool] = {
    "detection": True,
    "zones": True,
    "zone_alerts": True,
    "crowd_alert": True,
    "signal_violations": True,
    "bike_lane_safety": True,
    "dwell_stalled": True,
    "heatmap": False,
    "ped_crossing": True,
    "ped_direction": True,
    "ped_waiting": True,
    "crowd_density": True,
}

# Curb LED strip ROI (normalized 0..1) for pedestrian signal state
PED_LED_ROI = (0.30, 0.31, 0.60, 0.38)
SIDEWALK_WAIT_POLY = [[0.25, 0.22], [0.92, 0.22], [0.92, 0.39], [0.25, 0.39]]

# Calibrated zone areas in square metres (m2) for crowd density calculation
ZONE_AREAS_M2: Dict[str, float] = {
    "crosswalk": 65.0,
    "sidewalk": 35.0,
}
DENSITY_ALERT_THRESHOLD_PER_M2 = 0.15
SNAPSHOTS_DIR = Path(__file__).parent / "alert_snapshots"
MAX_SNAPSHOTS = 2000


def _get_ffmpeg_bin() -> str:
    local_ffmpeg = Path(__file__).parent.parent / "ffmpeg.exe"
    if local_ffmpeg.exists():
        return str(local_ffmpeg)
    return "ffmpeg"


class CameraAnalyticsWorker:
    def __init__(
        self,
        camera_id: int,
        stream_name: str,
        rtsp_port: str = "8554",
        target_fps: float = 12.0,
        model_name: Optional[str] = None,
        zones: Optional[Dict[str, List[List[float]]]] = None,
        db_path: Optional[Path] = None,
        publish_stream: bool = False,
    ) -> None:
        self.camera_id = camera_id
        self.stream_name = stream_name
        self.input_rtsp = f"rtsp://127.0.0.1:{rtsp_port}/{stream_name}"
        self.output_stream = f"{stream_name}_analytics"
        self.output_rtsp = f"rtsp://127.0.0.1:{rtsp_port}/{self.output_stream}"
        self.target_fps = max(1.0, min(float(target_fps), 30.0))
        self.imgsz = int(os.environ.get("YOLO_IMGSZ", "960"))
        self.conf_thresh = float(os.environ.get("YOLO_CONF", "0.20"))
        if model_name:
            self.model_name = model_name
        else:
            onnx_path = Path(__file__).parent / "yolo11n.onnx"
            pt_path = Path(__file__).parent / "yolo11n.pt"
            self.model_name = str(onnx_path if onnx_path.exists() else pt_path)
        self.zones = zones if zones is not None else DEFAULT_ZONES
        self.db_path = db_path
        self.publish_stream = publish_stream

        self._stop_event = threading.Event()
        self._frame_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._latest_frame: Optional[np.ndarray] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._reader_proc: Optional[subprocess.Popen] = None
        self._ffmpeg_proc: Optional[subprocess.Popen] = None

        self.running = False
        self.error: Optional[str] = None
        self.processing_fps: float = 0.0
        self.active_counts: Dict[str, int] = {name: 0 for name in TARGET_CLASSES.values()}
        self._seen_ids: Dict[str, Set[int]] = {name: set() for name in TARGET_CLASSES.values()}
        self._zone_seen_ids: Dict[str, Set[int]] = {z: set() for z in self.zones}
        self._base_counts: Dict[str, int] = {name: 0 for name in TARGET_CLASSES.values()}
        self._base_zone_counts: Dict[str, int] = {z: 0 for z in self.zones}
        self._load_saved_counts()
        self.features: Dict[str, bool] = dict(DEFAULT_FEATURES)
        self._on_alert = None
        self._last_crowd_alert_ts: float = 0.0
        self._ped_signal: str = "UNKNOWN"
        self._waiting_crowd: int = 0
        self._crowd_level: str = "LOW"
        self._track_motion: Dict[int, Tuple[float, float, float]] = {}
        self._alerted_pairs: Dict[Tuple[int, int], float] = {}
        self._alerted_violation_ids: Set[Tuple[str, int]] = set()
        self._heatmap: Optional[np.ndarray] = None
        # Pedestrian-specific analytics state
        self._ped_in_crosswalk: Dict[int, Tuple[float, float, float]] = {}  # tid -> (x_in, y_in, t_in)
        self._track_hits: Dict[int, int] = {}
        self._ped_entering: int = 0
        self._ped_leaving: int = 0
        self._ped_directions: Dict[str, int] = {"ltr": 0, "rtl": 0, "diagonal": 0}
        self._ped_travel_times: List[float] = []
        self._ped_wait_start: Dict[int, float] = {}  # tid -> t_enter_sidewalk
        self._ped_completed_waits: List[float] = []
        self._avg_wait_sec: float = 0.0
        self._max_wait_sec: float = 0.0
        self._density_per_m2: Dict[str, float] = {"crosswalk": 0.0, "sidewalk": 0.0}
        self._prev_waiting_crowd: int = 0
        self._crowd_accumulating: bool = False
        self._last_density_alert_ts: float = 0.0
        self._overlay_seq: int = 0
        self._latest_boxes: List[dict] = []
        self._latest_jpeg: Optional[bytes] = None
        self._jpeg_cond = threading.Condition()

    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self.error = None
        self.running = True
        self._reader_thread = threading.Thread(
            target=self._read_loop, daemon=True, name=f"reader-{self.stream_name}"
        )
        self._worker_thread = threading.Thread(
            target=self._process_loop, daemon=True, name=f"yolo-{self.stream_name}"
        )
        self._reader_thread.start()
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.running = False
        if self._reader_proc and self._reader_proc.poll() is None:
            try:
                self._reader_proc.terminate()
            except Exception:
                pass
        self._reader_proc = None
        if self._ffmpeg_proc and self._ffmpeg_proc.poll() is None:
            try:
                self._ffmpeg_proc.stdin.close()
            except Exception:
                pass
            try:
                self._ffmpeg_proc.terminate()
            except Exception:
                pass
        self._ffmpeg_proc = None

    def _load_saved_counts(self) -> None:
        if self.db_path is None:
            return
        try:
            with sqlite3.connect(self.db_path, timeout=5) as conn:
                for label, cnt in conn.execute(
                    "SELECT label, COUNT(*) FROM detections WHERE camera_id = ? AND zone = '' GROUP BY label",
                    (self.camera_id,),
                ):
                    if label in self._base_counts:
                        self._base_counts[label] = int(cnt)
                for zone, cnt in conn.execute(
                    "SELECT zone, COUNT(*) FROM detections WHERE camera_id = ? AND zone != '' GROUP BY zone",
                    (self.camera_id,),
                ):
                    if zone in self._base_zone_counts:
                        self._base_zone_counts[zone] = int(cnt)
                st = conn.execute(
                    """
                    SELECT features_json, ped_entering, ped_leaving, ltr, rtl, diagonal,
                           travel_times_json, wait_times_json
                    FROM analytics_state WHERE camera_id = ?
                    """,
                    (self.camera_id,),
                ).fetchone()
                if st:
                    try:
                        saved_feat = json.loads(st[0])
                        for k, v in saved_feat.items():
                            if k in self.features:
                                self.features[k] = bool(v)
                    except Exception:
                        pass
                    self._ped_entering = int(st[1] or 0)
                    self._ped_leaving = int(st[2] or 0)
                    self._ped_directions = {
                        "ltr": int(st[3] or 0),
                        "rtl": int(st[4] or 0),
                        "diagonal": int(st[5] or 0),
                    }
                    try:
                        self._ped_travel_times = [float(x) for x in json.loads(st[6] or "[]")][-100:]
                    except Exception:
                        pass
                    try:
                        self._ped_completed_waits = [float(x) for x in json.loads(st[7] or "[]")][-100:]
                        if self._ped_completed_waits:
                            self._avg_wait_sec = sum(self._ped_completed_waits) / len(self._ped_completed_waits)
                            self._max_wait_sec = max(self._ped_completed_waits)
                    except Exception:
                        pass
        except Exception:
            pass

    def save_state(self, running_override: Optional[bool] = None) -> None:
        if self.db_path is None:
            return
        with self._stats_lock:
            is_run = int(self.running if running_override is None else running_override)
            payload = (
                self.camera_id,
                is_run,
                json.dumps(self.features),
                self._ped_entering,
                self._ped_leaving,
                self._ped_directions["ltr"],
                self._ped_directions["rtl"],
                self._ped_directions["diagonal"],
                json.dumps(self._ped_travel_times[-100:]),
                json.dumps(self._ped_completed_waits[-100:]),
            )
        try:
            with sqlite3.connect(self.db_path, timeout=5) as conn:
                conn.execute(
                    """
                    INSERT INTO analytics_state (
                        camera_id, running, features_json, ped_entering, ped_leaving,
                        ltr, rtl, diagonal, travel_times_json, wait_times_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(camera_id) DO UPDATE SET
                        running=excluded.running,
                        features_json=excluded.features_json,
                        ped_entering=excluded.ped_entering,
                        ped_leaving=excluded.ped_leaving,
                        ltr=excluded.ltr,
                        rtl=excluded.rtl,
                        diagonal=excluded.diagonal,
                        travel_times_json=excluded.travel_times_json,
                        wait_times_json=excluded.wait_times_json
                    """,
                    payload,
                )
                conn.commit()
        except Exception:
            pass

    def update_features(self, features: Dict[str, bool]) -> dict:
        with self._stats_lock:
            for k, v in features.items():
                if k in self.features:
                    self.features[k] = bool(v)
            return dict(self.features)

    def get_stats(self) -> dict:
        with self._stats_lock:
            return {
                "camera_id": self.camera_id,
                "stream_name": self.stream_name,
                "analytics_stream": self.output_stream,
                "running": self.running,
                "target_fps": self.target_fps,
                "processing_fps": round(self.processing_fps, 1),
                "error": self.error,
                "features": dict(self.features),
                "ped_signal": self._ped_signal,
                "waiting_crowd": self._waiting_crowd,
                "crowd_level": self._crowd_level,
                "is_crowd": self.active_counts.get("person", 0) >= 5,
                "ped_crossing": {
                    "entering": self._ped_entering,
                    "leaving": self._ped_leaving,
                },
                "ped_direction": {
                    **self._ped_directions,
                    "avg_travel_sec": round(
                        sum(self._ped_travel_times) / len(self._ped_travel_times), 1
                    ) if self._ped_travel_times else 0.0,
                },
                "ped_waiting": {
                    "avg_wait_sec": round(self._avg_wait_sec, 1),
                    "max_wait_sec": round(self._max_wait_sec, 1),
                },
                "crowd_density": {
                    "crosswalk_per_m2": round(self._density_per_m2["crosswalk"], 3),
                    "sidewalk_per_m2": round(self._density_per_m2["sidewalk"], 3),
                    "accumulating": self._crowd_accumulating,
                },
                "active_counts": dict(self.active_counts),
                "total_counts": {k: self._base_counts[k] + len(v) for k, v in self._seen_ids.items()},
                "zone_counts": {k: self._base_zone_counts[k] + len(v) for k, v in self._zone_seen_ids.items()},
            }

    def get_overlay(self) -> dict:
        with self._stats_lock:
            return {
                "running": self.running,
                "seq": self._overlay_seq,
                "processing_fps": round(self.processing_fps, 1),
                "boxes": list(self._latest_boxes),
                "zones": self.zones,
            }

    def wait_for_jpeg(self, last_seq: int, timeout: float = 2.0) -> Tuple[int, Optional[bytes]]:
        with self._jpeg_cond:
            if self._overlay_seq == last_seq and self.running:
                self._jpeg_cond.wait(timeout=timeout)
            return self._overlay_seq, self._latest_jpeg

    def reset_counts(self) -> None:
        with self._stats_lock:
            self._seen_ids = {name: set() for name in TARGET_CLASSES.values()}
            self._zone_seen_ids = {z: set() for z in self.zones}
            self._base_counts = {name: 0 for name in TARGET_CLASSES.values()}
            self._base_zone_counts = {z: 0 for z in self.zones}
            self._ped_entering = 0
            self._ped_leaving = 0
            self._ped_directions = {"ltr": 0, "rtl": 0, "diagonal": 0}
            self._ped_travel_times.clear()
            self._ped_wait_start.clear()
            self._ped_completed_waits.clear()
            self._avg_wait_sec = 0.0
            self._max_wait_sec = 0.0
        if self.db_path is not None:
            try:
                with sqlite3.connect(self.db_path, timeout=5) as conn:
                    conn.execute("DELETE FROM detections WHERE camera_id = ?", (self.camera_id,))
                    conn.commit()
            except Exception:
                pass
        self.save_state()

    def _read_loop(self) -> None:
        ffmpeg_bin = _get_ffmpeg_bin()
        w, h = 960, 540
        frame_bytes = w * h * 3
        decode_fps = max(int(round(self.target_fps)), 10)

        while not self._stop_event.is_set():
            cmd = [
                ffmpeg_bin,
                "-rtsp_transport", "tcp",
                "-fflags", "+genpts+discardcorrupt",
                "-err_detect", "ignore_err",
                "-i", self.input_rtsp,
                "-vf", f"fps={decode_fps},scale={w}:{h}",
                "-f", "rawvideo",
                "-pix_fmt", "bgr24",
                "-",
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=frame_bytes * 2,
            )
            self._reader_proc = proc

            while not self._stop_event.is_set():
                chunks = []
                remaining = frame_bytes
                while remaining > 0 and not self._stop_event.is_set():
                    chunk = proc.stdout.read(remaining)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                if remaining > 0:
                    self.error = f"Waiting for RTSP stream {self.input_rtsp}"
                    break
                self.error = None
                raw = b"".join(chunks)
                frame = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3)).copy()
                with self._frame_lock:
                    self._latest_frame = frame

            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            self._reader_proc = None
            time.sleep(1.0)

    def _ensure_ffmpeg(self, width: int, height: int) -> None:
        if self._ffmpeg_proc is not None and self._ffmpeg_proc.poll() is None:
            return
        ffmpeg_bin = _get_ffmpeg_bin()
        gop = max(2, int(self.target_fps * 2))
        cmd = [
            ffmpeg_bin,
            "-y",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{width}x{height}",
            "-r", str(self.target_fps),
            "-i", "-",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-pix_fmt", "yuv420p",
            "-g", str(gop),
            "-an",
            "-f", "rtsp",
            "-rtsp_transport", "tcp",
            self.output_rtsp,
        ]
        self._ffmpeg_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _process_loop(self) -> None:
        try:
            model = YOLO(self.model_name, task="detect")
        except Exception as exc:
            self.error = f"Failed to load YOLO model: {exc}"
            self.running = False
            return

        interval = 1.0 / self.target_fps
        out_w, out_h = 960, 540
        class_ids = list(TARGET_CLASSES.keys())

        while not self._stop_event.is_set():
            t0 = time.perf_counter()

            with self._frame_lock:
                frame = None if self._latest_frame is None else self._latest_frame.copy()

            if frame is None:
                time.sleep(0.05)
                continue

            if frame.shape[1] != out_w or frame.shape[0] != out_h:
                frame = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_LINEAR)

            # Build pixel polygons for zones
            zone_polys: Dict[str, np.ndarray] = {}
            for zname, pts in self.zones.items():
                arr = np.array(
                    [[int(p[0] * out_w), int(p[1] * out_h)] for p in pts],
                    dtype=np.int32,
                )
                zone_polys[zname] = arr

            with self._stats_lock:
                feat = dict(self.features)

            # 1. Pedestrian LED curb strip signal detection
            ped_signal = "UNKNOWN"
            if feat["signal_violations"]:
                x1r, y1r = int(PED_LED_ROI[0] * out_w), int(PED_LED_ROI[1] * out_h)
                x2r, y2r = int(PED_LED_ROI[2] * out_w), int(PED_LED_ROI[3] * out_h)
                roi = frame[y1r:y2r, x1r:x2r]
                if roi.size > 0:
                    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
                    m1 = cv2.inRange(hsv, (0, 120, 140), (12, 255, 255))
                    m2 = cv2.inRange(hsv, (165, 120, 140), (180, 255, 255))
                    red_ratio = float(cv2.countNonZero(m1 | m2)) / float(roi.shape[0] * roi.shape[1])
                    ped_signal = "RED" if red_ratio > 0.025 else "GREEN"

            active_now = {name: 0 for name in TARGET_CLASSES.values()}
            frame_boxes: List[dict] = []
            wait_poly = np.array(
                [[int(p[0] * out_w), int(p[1] * out_h)] for p in SIDEWALK_WAIT_POLY],
                dtype=np.int32,
            )

            if self._heatmap is None or self._heatmap.shape != (out_h, out_w):
                self._heatmap = np.zeros((out_h, out_w), dtype=np.float32)
            self._heatmap *= 0.985

            if feat["zones"]:
                for zname, poly in zone_polys.items():
                    color = ZONE_COLORS.get(zname, (180, 180, 180))
                    cv2.polylines(frame, [poly], isClosed=True, color=color, thickness=1)
                    zx, zy = int(poly[0][0]) + 6, max(20, int(poly[0][1]) + 18)
                    cv2.putText(
                        frame, zname.upper(), (zx, zy),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.48, color, 1, cv2.LINE_AA
                    )

            needs_yolo = any([
                feat["detection"],
                feat["zones"],
                feat["zone_alerts"],
                feat["crowd_alert"],
                feat["signal_violations"],
                feat["bike_lane_safety"],
                feat["dwell_stalled"],
                feat["heatmap"],
                feat["ped_crossing"],
                feat["ped_direction"],
                feat["ped_waiting"],
                feat["crowd_density"],
            ])
            results = None
            if needs_yolo:
                results = model.track(
                    frame,
                    persist=True,
                    tracker="bytetrack.yaml",
                    classes=class_ids,
                    imgsz=self.imgsz,
                    conf=self.conf_thresh,
                    iou=0.65,
                    max_det=300,
                    verbose=False,
                )

            now_ts = time.time()
            waiting_count = 0
            crosswalk_peds_now = 0
            current_crosswalk_ped_ids: Dict[int, Tuple[float, float]] = {}
            current_wait_ped_ids: Set[int] = set()
            vehicles_in_frame: List[Tuple[int, str, float, float, Tuple[int, int, int, int]]] = []
            vulnerable_in_frame: List[Tuple[int, str, float, float, Tuple[int, int, int, int]]] = []
            pending_alerts: List[dict] = []
            clean_frame = frame.copy()

            if results and results[0].boxes is not None and len(results[0].boxes) > 0:
                boxes = results[0].boxes
                xyxys = boxes.xyxy.cpu().numpy()
                clss = boxes.cls.cpu().numpy().astype(int)
                confs = boxes.conf.cpu().numpy()
                ids = (
                    boxes.id.cpu().numpy().astype(int)
                    if boxes.id is not None
                    else [None] * len(xyxys)
                )

                for box, cls_id, conf, track_id in zip(xyxys, clss, confs, ids):
                    label = TARGET_CLASSES.get(int(cls_id))
                    if not label:
                        continue
                    active_now[label] += 1

                    x1, y1, x2, y2 = map(int, box)
                    cx, cy = (x1 + x2) // 2, y2  # bottom-center anchor
                    mcx, mcy = (x1 + x2) // 2, (y1 + y2) // 2

                    if feat["heatmap"] and 0 <= mcy < out_h and 0 <= mcx < out_w:
                        cv2.circle(self._heatmap, (mcx, mcy), 18, 1.0, -1)

                    frame_boxes.append({
                        "x1": round(x1 / out_w, 4),
                        "y1": round(y1 / out_h, 4),
                        "x2": round(x2 / out_w, 4),
                        "y2": round(y2 / out_h, 4),
                        "label": label,
                        "track_id": int(track_id) if track_id is not None else None,
                        "conf": round(float(conf), 2),
                    })

                    color = CLASS_COLORS.get(label, (0, 255, 0))
                    tag = f"{label} #{track_id}" if track_id is not None else f"{label} {conf:.2f}"
                    focus_box = (x1, y1, x2, y2, tag, color)
                    if feat["detection"]:
                        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
                        cv2.putText(
                            frame, tag, (x1, max(16, y1 - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2, cv2.LINE_AA
                        )

                    if track_id is not None:
                        tid = int(track_id)
                        self._track_hits[tid] = self._track_hits.get(tid, 0) + 1
                        is_confirmed = self._track_hits[tid] >= 3
                        # Require higher confidence for 2-wheelers near frame edges
                        if label in ("motorcycle", "bicycle") and float(conf) < 0.55:
                            is_confirmed = False

                        new_events: List[Tuple[int, str, float, str]] = []
                        entered_zones: List[str] = []
                        in_zones: Set[str] = set()

                        if is_confirmed:
                            with self._stats_lock:
                                if tid not in self._seen_ids[label]:
                                    self._seen_ids[label].add(tid)
                                    new_events.append((tid, label, float(conf), ""))
                                if feat["zones"]:
                                    for zname, poly in zone_polys.items():
                                        if cv2.pointPolygonTest(poly, (float(cx), float(cy)), False) >= 0:
                                            in_zones.add(zname)
                                            if tid not in self._zone_seen_ids[zname]:
                                                self._zone_seen_ids[zname].add(tid)
                                                new_events.append((tid, label, float(conf), zname))
                                                entered_zones.append(zname)
                            if new_events and self.db_path is not None:
                                self._save_detections(new_events)

                        # Motion / dwell tracking
                        prev_m = self._track_motion.get(tid)
                        if prev_m is None:
                            self._track_motion[tid] = (float(cx), float(cy), now_ts)
                            dwell_sec = 0.0
                        else:
                            dist_moved = ((cx - prev_m[0]) ** 2 + (cy - prev_m[1]) ** 2) ** 0.5
                            if dist_moved > 12.0:
                                self._track_motion[tid] = (float(cx), float(cy), now_ts)
                                dwell_sec = 0.0
                            else:
                                dwell_sec = now_ts - prev_m[2]

                        # Waiting crowd on sidewalk
                        in_wait = cv2.pointPolygonTest(wait_poly, (float(cx), float(cy)), False) >= 0
                        if label == "person" and in_wait:
                            if feat["dwell_stalled"] or feat["ped_waiting"] or feat["crowd_density"]:
                                waiting_count += 1
                            if feat["ped_waiting"]:
                                current_wait_ped_ids.add(tid)
                                if tid not in self._ped_wait_start:
                                    self._ped_wait_start[tid] = now_ts

                        # Pedestrian crosswalk entry / direction / travel time prep
                        if label == "person" and (feat["ped_crossing"] or feat["ped_direction"] or feat["crowd_density"]):
                            in_cw = "crosswalk" in in_zones
                            if not in_cw and "crosswalk" in zone_polys:
                                in_cw = cv2.pointPolygonTest(zone_polys["crosswalk"], (float(cx), float(cy)), False) >= 0
                            if in_cw:
                                crosswalk_peds_now += 1
                                current_crosswalk_ped_ids[tid] = (float(cx), float(cy))
                                if tid not in self._ped_in_crosswalk:
                                    self._ped_in_crosswalk[tid] = (float(cx), float(cy), now_ts)
                                    if feat["ped_crossing"]:
                                        self._ped_entering += 1

                        # Stalled vehicle (>= 8s stationary while traffic light is green, or >= 25s anytime)
                        if feat["dwell_stalled"] and label in ("car", "bus", "truck"):
                            is_stalled = (dwell_sec >= 8.0 and ped_signal == "RED") or (dwell_sec >= 25.0)
                            if is_stalled and ("road" in in_zones or "bike_lane" in in_zones) and ("stalled", tid) not in self._alerted_violation_ids:
                                self._alerted_violation_ids.add(("stalled", tid))
                                pending_alerts.append({
                                    "camera_id": self.camera_id,
                                    "stream_name": self.stream_name,
                                    "type": "stalled_vehicle",
                                    "severity": "warning",
                                    "message": f"Stalled {label} #{tid} stationary for {int(dwell_sec)}s",
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                    "_focus_boxes": [focus_box],
                                })

                        # Traffic signal violations
                        if feat["signal_violations"]:
                            if label == "person" and ped_signal == "RED" and "crosswalk" in in_zones:
                                if ("jaywalk", tid) not in self._alerted_violation_ids:
                                    self._alerted_violation_ids.add(("jaywalk", tid))
                                    pending_alerts.append({
                                        "camera_id": self.camera_id,
                                        "stream_name": self.stream_name,
                                        "type": "jaywalking",
                                        "severity": "warning",
                                        "message": f"Jaywalking: Person #{tid} on crosswalk during RED signal",
                                        "timestamp": datetime.now(timezone.utc).isoformat(),
                                        "_focus_boxes": [focus_box],
                                    })
                            if label in ("car", "bus", "truck", "motorcycle") and ped_signal == "GREEN" and "crosswalk" in in_zones:
                                if ("red_light", tid) not in self._alerted_violation_ids:
                                    self._alerted_violation_ids.add(("red_light", tid))
                                    pending_alerts.append({
                                        "camera_id": self.camera_id,
                                        "stream_name": self.stream_name,
                                        "type": "red_light",
                                        "severity": "warning",
                                        "message": f"Red-light / crosswalk violation: {label.capitalize()} #{tid}",
                                        "timestamp": datetime.now(timezone.utc).isoformat(),
                                        "_focus_boxes": [focus_box],
                                    })
                            if label in ("car", "bus", "truck") and "crosswalk" in in_zones and dwell_sec >= 2.5:
                                if ("stop_line", tid) not in self._alerted_violation_ids:
                                    self._alerted_violation_ids.add(("stop_line", tid))
                                    pending_alerts.append({
                                        "camera_id": self.camera_id,
                                        "stream_name": self.stream_name,
                                        "type": "stop_line",
                                        "severity": "warning",
                                        "message": f"Stop-line encroachment: {label.capitalize()} #{tid} stopped in crosswalk",
                                        "timestamp": datetime.now(timezone.utc).isoformat(),
                                        "_focus_boxes": [focus_box],
                                    })

                        # Bike lane intrusion (stopped >= 2s in bike_lane, or entering on vehicle red)
                        if feat["bike_lane_safety"]:
                            if label in ("car", "bus", "truck", "motorcycle") and "bike_lane" in in_zones:
                                if (dwell_sec >= 2.0 or ped_signal == "GREEN") and ("bike_intrusion", tid) not in self._alerted_violation_ids:
                                    self._alerted_violation_ids.add(("bike_intrusion", tid))
                                    pending_alerts.append({
                                        "camera_id": self.camera_id,
                                        "stream_name": self.stream_name,
                                        "type": "bike_lane_intrusion",
                                        "severity": "warning",
                                        "message": f"Bike lane intrusion: {label.capitalize()} #{tid} in bike lane",
                                        "timestamp": datetime.now(timezone.utc).isoformat(),
                                        "_focus_boxes": [focus_box],
                                    })
                            if label in ("car", "bus", "truck", "motorcycle"):
                                vehicles_in_frame.append((tid, label, float(mcx), float(mcy), (x1, y1, x2, y2)))
                            elif label in ("person", "bicycle"):
                                vulnerable_in_frame.append((tid, label, float(mcx), float(mcy), (x1, y1, x2, y2)))

                        if feat["zone_alerts"] and entered_zones:
                            for zname in entered_zones:
                                is_intrusion = (
                                    (zname == "bike_lane" and ped_signal == "GREEN" and label in ("car", "bus", "truck", "motorcycle"))
                                    or (zname == "crosswalk" and ped_signal == "GREEN" and label in ("car", "bus", "truck"))
                                )
                                pending_alerts.append({
                                    "camera_id": self.camera_id,
                                    "stream_name": self.stream_name,
                                    "type": "zone_entry",
                                    "severity": "warning" if is_intrusion else "info",
                                    "label": label,
                                    "track_id": tid,
                                    "zone": zname,
                                    "message": f"{label.capitalize()} #{tid} entered {zname.replace('_', ' ')}",
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                    "_focus_boxes": [focus_box],
                                })

            # Pedestrian crosswalk exit -> direction + travel time
            if feat["ped_crossing"] or feat["ped_direction"]:
                exited = [tid for tid in list(self._ped_in_crosswalk.keys()) if tid not in current_crosswalk_ped_ids]
                for tid in exited:
                    x_in, y_in, t_in = self._ped_in_crosswalk.pop(tid)
                    travel_sec = now_ts - t_in
                    if travel_sec >= 0.8:
                        if feat["ped_crossing"]:
                            self._ped_leaving += 1
                        if feat["ped_direction"]:
                            last_pos = self._track_motion.get(tid)
                            if last_pos:
                                dx = last_pos[0] - x_in
                                dy = last_pos[1] - y_in
                                if abs(dx) > 25 or abs(dy) > 25:
                                    if abs(dy) > 0.45 * max(abs(dx), 1.0) and abs(dx) > 20:
                                        self._ped_directions["diagonal"] += 1
                                    elif dx >= 0:
                                        self._ped_directions["ltr"] += 1
                                    else:
                                        self._ped_directions["rtl"] += 1
                            self._ped_travel_times.append(travel_sec)
                            if len(self._ped_travel_times) > 100:
                                self._ped_travel_times = self._ped_travel_times[-100:]

            # Pedestrian waiting-time analytics
            if feat["ped_waiting"]:
                left_wait = [tid for tid in list(self._ped_wait_start.keys()) if tid not in current_wait_ped_ids]
                for tid in left_wait:
                    w_sec = now_ts - self._ped_wait_start.pop(tid)
                    if w_sec >= 1.0:
                        self._ped_completed_waits.append(w_sec)
                        if len(self._ped_completed_waits) > 100:
                            self._ped_completed_waits = self._ped_completed_waits[-100:]
                active_waits = [now_ts - t0 for t0 in self._ped_wait_start.values()]
                all_waits = self._ped_completed_waits + active_waits
                if all_waits:
                    self._avg_wait_sec = sum(all_waits) / len(all_waits)
                    self._max_wait_sec = max(all_waits)

            # Calibrated m2 crowd density + accumulation + threshold alert
            if feat["crowd_density"]:
                cw_density = crosswalk_peds_now / max(ZONE_AREAS_M2["crosswalk"], 1.0)
                sw_density = waiting_count / max(ZONE_AREAS_M2["sidewalk"], 1.0)
                self._density_per_m2 = {"crosswalk": cw_density, "sidewalk": sw_density}
                self._crowd_accumulating = waiting_count > self._prev_waiting_crowd and waiting_count >= 2
                self._prev_waiting_crowd = waiting_count
                peak_d = max(cw_density, sw_density)
                if peak_d >= DENSITY_ALERT_THRESHOLD_PER_M2:
                    if now_ts - self._last_density_alert_ts >= 15.0:
                        self._last_density_alert_ts = now_ts
                        pending_alerts.append({
                            "camera_id": self.camera_id,
                            "stream_name": self.stream_name,
                            "type": "crowd_density",
                            "severity": "warning",
                            "message": f"High pedestrian density: {peak_d:.2f} people/m²",
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        })

            # Near-miss proximity check
            if feat["bike_lane_safety"] and vehicles_in_frame and vulnerable_in_frame:
                for vid, vlabel, vx, vy, vbox in vehicles_in_frame:
                    for pid, plabel, px, py, pbox in vulnerable_in_frame:
                        dist = ((vx - px) ** 2 + (vy - py) ** 2) ** 0.5
                        if dist < 68.0:
                            pair = (vid, pid)
                            if now_ts - self._alerted_pairs.get(pair, 0.0) >= 10.0:
                                self._alerted_pairs[pair] = now_ts
                                pending_alerts.append({
                                    "camera_id": self.camera_id,
                                    "stream_name": self.stream_name,
                                    "type": "near_miss",
                                    "severity": "warning",
                                    "message": f"Near-miss risk: {vlabel.capitalize()} #{vid} close to {plabel} #{pid}",
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                    "_focus_boxes": [
                                        (*vbox, f"{vlabel} #{vid}", (0, 140, 255)),
                                        (*pbox, f"{plabel} #{pid}", (80, 220, 100)),
                                    ],
                                })

            # Blend heatmap overlay if enabled
            if feat["heatmap"] and self._heatmap is not None:
                hm_norm = np.clip(self._heatmap * 40.0, 0, 255).astype(np.uint8)
                hm_color = cv2.applyColorMap(hm_norm, cv2.COLORMAP_JET)
                mask = hm_norm > 12
                if np.any(mask):
                    blended = cv2.addWeighted(frame, 0.65, hm_color, 0.35, 0)
                    frame[mask] = blended[mask]

            ped_now = active_now["person"]
            veh_count = active_now["car"] + active_now["bus"] + active_now["truck"]
            crowd_level = "HIGH" if ped_now >= 15 else "MODERATE" if ped_now >= 8 else "LOW"
            is_crowd = ped_now >= 5

            if feat["crowd_alert"]:
                if (is_crowd or veh_count >= 5) and (now_ts - self._last_crowd_alert_ts >= 15.0):
                    self._last_crowd_alert_ts = now_ts
                    if is_crowd:
                        alert_msg = f"Crowd detected ({crowd_level}): {ped_now} pedestrians, {veh_count} vehicles in frame"
                    else:
                        alert_msg = f"High traffic: {veh_count} vehicles, {ped_now} pedestrians in frame"
                    pending_alerts.append({
                        "camera_id": self.camera_id,
                        "stream_name": self.stream_name,
                        "type": "traffic_spike",
                        "severity": "warning",
                        "message": alert_msg,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    })

            dt = time.perf_counter() - t0
            inst_fps = 1.0 / max(dt, 1e-4)
            fps_val = inst_fps if self.processing_fps == 0.0 else (0.7 * self.processing_fps + 0.3 * inst_fps)

            sig_txt = f" | SIG:{ped_signal}" if feat["signal_violations"] else ""
            wait_txt = f" WAIT:{waiting_count}" if feat["dwell_stalled"] else ""
            crowd_txt = f" | CROWD:{crowd_level}({ped_now})" if is_crowd else ""
            hud = (
                f"YOLO+ByteTrack | {fps_val:.1f} FPS | "
                f"P:{ped_now} C:{active_now['car']} "
                f"B:{active_now['bicycle']} M:{active_now['motorcycle']}{sig_txt}{wait_txt}{crowd_txt}"
            )
            cv2.rectangle(frame, (8, 8), (min(out_w - 8, 820), 34), (15, 20, 30), -1)
            hud_color = (0, 180, 255) if is_crowd else (20, 230, 190)
            cv2.putText(
                frame, hud, (14, 26),
                cv2.FONT_HERSHEY_SIMPLEX, 0.48, hud_color, 1, cv2.LINE_AA
            )

            ok_jpg, jpg_buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 72])
            jpg_bytes = jpg_buf.tobytes() if ok_jpg else None

            if pending_alerts and self._on_alert:
                for idx, al in enumerate(pending_alerts):
                    focus_boxes = al.pop("_focus_boxes", None)
                    if focus_boxes:
                        snap = clean_frame.copy()
                        for bx1, by1, bx2, by2, btag, bcolor in focus_boxes:
                            cv2.rectangle(snap, (bx1, by1), (bx2, by2), bcolor, 2)
                            cv2.putText(
                                snap, btag, (bx1, max(16, by1 - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.55, bcolor, 2, cv2.LINE_AA
                            )
                        cv2.rectangle(snap, (8, 8), (min(950, 18 + len(al["message"]) * 10), 34), (15, 20, 30), -1)
                        cv2.putText(
                            snap, al["message"], (14, 26),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.52, (20, 230, 190), 1, cv2.LINE_AA
                        )
                        ok_s, buf_s = cv2.imencode(".jpg", snap, [cv2.IMWRITE_JPEG_QUALITY, 80])
                        al["image_url"] = self._save_snapshot(buf_s.tobytes(), suffix=f"_{idx}") if ok_s else ""
                    else:
                        al["image_url"] = self._save_snapshot(jpg_bytes, suffix=f"_{idx}") if jpg_bytes is not None else ""
                    self._on_alert(al)

            with self._stats_lock:
                self.active_counts = active_now
                self._latest_boxes = frame_boxes
                self.processing_fps = fps_val
                self._ped_signal = ped_signal
                self._waiting_crowd = waiting_count
                self._crowd_level = crowd_level

            with self._jpeg_cond:
                self._overlay_seq += 1
                if jpg_bytes is not None:
                    self._latest_jpeg = jpg_bytes
                self._jpeg_cond.notify_all()

            if self._overlay_seq % 25 == 0:
                self.save_state()

            if self.publish_stream:

                try:
                    self._ensure_ffmpeg(out_w, out_h)
                    if self._ffmpeg_proc and self._ffmpeg_proc.stdin:
                        self._ffmpeg_proc.stdin.write(frame.tobytes())
                except Exception:
                    if self._ffmpeg_proc:
                        try:
                            self._ffmpeg_proc.terminate()
                        except Exception:
                            pass
                        self._ffmpeg_proc = None

            elapsed = time.perf_counter() - t0
            if elapsed < interval:
                time.sleep(interval - elapsed)

        self.running = False

    def _save_snapshot(self, jpg_bytes: bytes, suffix: str = "") -> str:
        try:
            SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            fname = f"cam{self.camera_id}_{ts}{suffix}.jpg"
            (SNAPSHOTS_DIR / fname).write_bytes(jpg_bytes)
            files = sorted(SNAPSHOTS_DIR.glob("*.jpg"), key=lambda p: p.stat().st_mtime)
            if len(files) > MAX_SNAPSHOTS:
                for old in files[: len(files) - MAX_SNAPSHOTS]:
                    try:
                        old.unlink()
                    except Exception:
                        pass
            return f"/api/alerts/snapshots/{fname}"
        except Exception:
            return ""

    def _save_detections(self, events: List[Tuple[int, str, float, str]]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        try:
            with sqlite3.connect(self.db_path, timeout=5) as conn:
                conn.executemany(
                    """
                    INSERT INTO detections (camera_id, track_id, label, confidence, zone, detected_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [(self.camera_id, tid, lbl, round(conf, 3), zone, now) for tid, lbl, conf, zone in events],
                )
                conn.commit()
        except Exception:
            pass


class AnalyticsManager:
    def __init__(self, rtsp_port: str = "8554", db_path: Optional[Path] = None) -> None:
        self.rtsp_port = rtsp_port
        self.db_path = db_path
        self._workers: Dict[int, CameraAnalyticsWorker] = {}
        self._lock = threading.Lock()
        self._alerts: List[dict] = []
        self._alert_seq: int = 0
        self._alert_lock = threading.Lock()

    def load_from_db(self) -> None:
        if self.db_path is None:
            return
        try:
            with sqlite3.connect(self.db_path, timeout=5) as conn:
                rows = conn.execute(
                    """
                    SELECT id, camera_id, stream_name, type, severity, message, timestamp, COALESCE(image_url, '')
                    FROM alerts ORDER BY id DESC LIMIT 100
                    """
                ).fetchall()
                with self._alert_lock:
                    self._alerts = [
                        {
                            "id": r[0],
                            "camera_id": r[1],
                            "stream_name": r[2],
                            "type": r[3],
                            "severity": r[4],
                            "message": r[5],
                            "timestamp": r[6],
                            "image_url": r[7],
                        }
                        for r in rows
                    ]
                    self._alert_seq = rows[0][0] if rows else 0
        except Exception:
            pass

    def was_running(self, camera_id: int) -> bool:
        if self.db_path is None:
            return False
        try:
            with sqlite3.connect(self.db_path, timeout=5) as conn:
                row = conn.execute(
                    "SELECT running FROM analytics_state WHERE camera_id = ?",
                    (camera_id,),
                ).fetchone()
                return bool(row and row[0])
        except Exception:
            return False

    def _push_alert(self, alert: dict) -> None:
        new_id = None
        if self.db_path is not None:
            try:
                with sqlite3.connect(self.db_path, timeout=5) as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO alerts (camera_id, stream_name, type, severity, message, timestamp, image_url)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            alert.get("camera_id", 0),
                            alert.get("stream_name", ""),
                            alert.get("type", "info"),
                            alert.get("severity", "info"),
                            alert.get("message", ""),
                            alert.get("timestamp", datetime.now(timezone.utc).isoformat()),
                            alert.get("image_url", ""),
                        ),
                    )
                    conn.commit()
                    new_id = cur.lastrowid
            except Exception:
                pass
        with self._alert_lock:
            self._alert_seq = new_id if new_id is not None else (self._alert_seq + 1)
            alert["id"] = self._alert_seq
            self._alerts.insert(0, alert)
            if len(self._alerts) > 100:
                self._alerts = self._alerts[:100]

    def get_alerts(self, after_id: int = 0) -> Tuple[int, List[dict]]:
        with self._alert_lock:
            if after_id <= 0:
                return self._alert_seq, list(self._alerts[:100])
            fresh = [a for a in self._alerts if a["id"] > after_id]
            return self._alert_seq, fresh

    def clear_alerts(self) -> None:
        with self._alert_lock:
            self._alerts.clear()
        if self.db_path is not None:
            try:
                with sqlite3.connect(self.db_path, timeout=5) as conn:
                    conn.execute("DELETE FROM alerts")
                    conn.commit()
            except Exception:
                pass
        if SNAPSHOTS_DIR.exists():
            for f in SNAPSHOTS_DIR.glob("*.jpg"):
                try:
                    f.unlink()
                except Exception:
                    pass

    def start(
        self,
        camera_id: int,
        stream_name: str,
        target_fps: float = 12.0,
        features: Optional[Dict[str, bool]] = None,
    ) -> dict:
        with self._lock:
            existing = self._workers.get(camera_id)
            if existing and existing.running:
                if features:
                    existing.update_features(features)
                return existing.get_stats()
            worker = CameraAnalyticsWorker(
                camera_id=camera_id,
                stream_name=stream_name,
                rtsp_port=self.rtsp_port,
                target_fps=target_fps,
                db_path=self.db_path,
            )
            if features:
                worker.update_features(features)
            worker._on_alert = self._push_alert
            self._workers[camera_id] = worker
            worker.start()
            worker.save_state(running_override=True)
            return worker.get_stats()

    def update_features(self, camera_id: int, features: Dict[str, bool]) -> dict:
        with self._lock:
            worker = self._workers.get(camera_id)
            if not worker:
                return dict(DEFAULT_FEATURES)
            res = worker.update_features(features)
            worker.save_state()
            return res

    def stop(self, camera_id: int) -> dict:
        with self._lock:
            worker = self._workers.get(camera_id)
            if not worker:
                return {"camera_id": camera_id, "running": False}
            worker.stop()
            worker.save_state(running_override=False)
            return worker.get_stats()

    def reset(self, camera_id: int) -> dict:
        with self._lock:
            worker = self._workers.get(camera_id)
            if not worker:
                return {"camera_id": camera_id, "running": False}
            worker.reset_counts()
            return worker.get_stats()

    def status(self, camera_id: int) -> dict:
        with self._lock:
            worker = self._workers.get(camera_id)
            if not worker:
                return {"camera_id": camera_id, "running": False}
            return worker.get_stats()

    def overlay(self, camera_id: int) -> dict:
        with self._lock:
            worker = self._workers.get(camera_id)
            if not worker:
                return {"running": False, "seq": 0, "boxes": [], "zones": {}}
            return worker.get_overlay()

    def get_worker(self, camera_id: int) -> Optional[CameraAnalyticsWorker]:
        with self._lock:
            return self._workers.get(camera_id)

    def all_statuses(self) -> Dict[int, dict]:
        with self._lock:
            return {cid: w.get_stats() for cid, w in self._workers.items()}

    def stop_all(self) -> None:
        with self._lock:
            for worker in self._workers.values():
                worker.stop()

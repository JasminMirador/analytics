import { useState, useMemo } from "react";
import {
  Plus,
  Video,
  Grid2x2,
  Grid3x3,
  Square,
  Maximize2,
  Minimize2,
  Power,
  Trash2,
  Pencil,
  RefreshCw,
  Activity,
  RotateCcw,
} from "lucide-react";
import {
  useGetCamerasQuery,
  useAddCameraMutation,
  useUpdateCameraMutation,
  useEnableCameraMutation,
  useDisableCameraMutation,
  useDeleteCameraMutation,
  useStartAnalyticsMutation,
  useStopAnalyticsMutation,
  useResetAnalyticsMutation,
} from "./api/cameras";
import WebRTCPlayer from "./components/WebRTCPlayer";
import HlsPlayer from "./components/HlsPlayer";
import CameraModal from "./components/CameraModal";
import AnalyticsSidebar from "./components/AnalyticsSidebar";
import { apiUrl } from "./config/appConfig";

export default function App() {
  const { data: cameras = [], isLoading, refetch } = useGetCamerasQuery(undefined, {
    pollingInterval: 3000,
  });
  const [addCamera, { isLoading: adding }] = useAddCameraMutation();
  const [updateCamera, { isLoading: updating }] = useUpdateCameraMutation();
  const [enableCamera] = useEnableCameraMutation();
  const [disableCamera] = useDisableCameraMutation();
  const [deleteCamera] = useDeleteCameraMutation();
  const [startAnalytics] = useStartAnalyticsMutation();
  const [stopAnalytics] = useStopAnalyticsMutation();
  const [resetAnalytics] = useResetAnalyticsMutation();

  const [gridCols, setGridCols] = useState(2);
  const [protocol, setProtocol] = useState("webrtc"); // "webrtc" | "hls"
  const [fullscreenId, setFullscreenId] = useState(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingCam, setEditingCam] = useState(null);

  const visibleCameras = useMemo(() => {
    if (fullscreenId !== null) {
      return cameras.filter((c) => c.id === fullscreenId);
    }
    return cameras;
  }, [cameras, fullscreenId]);

  const handleSave = async (payload) => {
    if (editingCam) {
      await updateCamera({ id: editingCam.id, ...payload }).unwrap();
    } else {
      await addCamera(payload).unwrap();
    }
  };

  const handleToggleEnable = async (cam) => {
    if (cam.enabled) {
      await disableCamera(cam.id).unwrap();
    } else {
      await enableCamera(cam.id).unwrap();
    }
  };

  const handleDelete = async (cam) => {
    if (!window.confirm(`Delete "${cam.name}"?`)) return;
    if (fullscreenId === cam.id) setFullscreenId(null);
    await deleteCamera(cam.id).unwrap();
  };

  const handleToggleAnalytics = async (cam) => {
    if (cam.analytics?.running) {
      await stopAnalytics(cam.id).unwrap();
    } else {
      await startAnalytics({ id: cam.id, fps: 12 }).unwrap();
    }
  };

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <Video size={20} className="brand-icon" />
          <span>Streamer LiveView</span>
          <span className="cam-count">{cameras.length} cameras</span>
        </div>

        <div className="toolbar">
          <div className="segmented">
            <button
              type="button"
              className={protocol === "webrtc" ? "active" : ""}
              onClick={() => setProtocol("webrtc")}
            >
              WebRTC
            </button>
            <button
              type="button"
              className={protocol === "hls" ? "active" : ""}
              onClick={() => setProtocol("hls")}
            >
              HLS
            </button>
          </div>

          {fullscreenId === null && (
            <div className="segmented">
              <button
                type="button"
                className={gridCols === 1 ? "active" : ""}
                onClick={() => setGridCols(1)}
                title="1x1"
              >
                <Square size={15} />
              </button>
              <button
                type="button"
                className={gridCols === 2 ? "active" : ""}
                onClick={() => setGridCols(2)}
                title="2x2"
              >
                <Grid2x2 size={15} />
              </button>
              <button
                type="button"
                className={gridCols === 3 ? "active" : ""}
                onClick={() => setGridCols(3)}
                title="3x3"
              >
                <Grid3x3 size={15} />
              </button>
            </div>
          )}

          <button type="button" className="btn-secondary" onClick={() => refetch()} title="Refresh">
            <RefreshCw size={15} />
          </button>

          <button
            type="button"
            className="btn-primary"
            onClick={() => {
              setEditingCam(null);
              setModalOpen(true);
            }}
          >
            <Plus size={16} />
            Add Camera
          </button>
        </div>
      </header>

      <div className="workspace-body">
        <main className="main-content">
          {isLoading ? (
            <div className="empty-state">Loading cameras...</div>
          ) : cameras.length === 0 ? (
            <div className="empty-state">
              <Video size={40} strokeWidth={1.5} />
              <p>No cameras added yet.</p>
              <button
                type="button"
                className="btn-primary"
                onClick={() => {
                  setEditingCam(null);
                  setModalOpen(true);
                }}
              >
                <Plus size={16} />
                Add Your First RTSP Camera
              </button>
            </div>
          ) : (
            <div
              className="camera-grid"
              style={{
                gridTemplateColumns:
                  fullscreenId !== null ? "1fr" : `repeat(${gridCols}, minmax(0, 1fr))`,
              }}
            >
              {visibleCameras.map((cam) => {
                const isFullscreen = fullscreenId === cam.id;
                const analyticsOn = Boolean(cam.analytics?.running);
                const streamKey =
                  !isFullscreen && cam.has_sub_stream
                    ? `${cam.stream_name}_sub`
                    : cam.stream_name;
                const maxBitrate = !isFullscreen && cam.has_sub_stream ? 2000 : undefined;
                const totalCounts = cam.analytics?.total_counts || {};
                const zoneCounts = cam.analytics?.zone_counts || {};

                return (
                  <div
                    key={cam.id}
                    className={`camera-tile ${isFullscreen ? "fullscreen" : ""}`}
                  >
                    <div className="tile-header">
                      <div className="tile-title">
                        <span
                          className={`dot ${
                            !cam.enabled ? "disabled" : cam.online ? "online" : "offline"
                          }`}
                        />
                        <span>{cam.name}</span>
                        {analyticsOn && (
                          <span className="ai-badge">
                            AI {cam.analytics?.processing_fps || 0} fps
                          </span>
                        )}
                      </div>

                      <div className="tile-actions">
                        <button
                          type="button"
                          className={`icon-btn ${analyticsOn ? "ai-active" : ""}`}
                          onClick={() => handleToggleAnalytics(cam)}
                          disabled={!cam.enabled}
                          title={analyticsOn ? "Stop YOLO+ByteTrack Analytics" : "Start YOLO+ByteTrack Analytics"}
                        >
                          <Activity size={14} />
                        </button>
                        <button
                          type="button"
                          className="icon-btn"
                          onClick={() => handleToggleEnable(cam)}
                          title={cam.enabled ? "Disable stream" : "Enable stream"}
                        >
                          <Power size={14} className={cam.enabled ? "text-green" : "text-muted"} />
                        </button>
                        <button
                          type="button"
                          className="icon-btn"
                          onClick={() => {
                            setEditingCam(cam);
                            setModalOpen(true);
                          }}
                          title="Edit camera"
                        >
                          <Pencil size={14} />
                        </button>
                        <button
                          type="button"
                          className="icon-btn"
                          onClick={() => setFullscreenId(isFullscreen ? null : cam.id)}
                          title={isFullscreen ? "Exit fullscreen" : "Fullscreen"}
                        >
                          {isFullscreen ? <Minimize2 size={14} /> : <Maximize2 size={14} />}
                        </button>
                        <button
                          type="button"
                          className="icon-btn danger"
                          onClick={() => handleDelete(cam)}
                          title="Delete camera"
                        >
                          <Trash2 size={14} />
                        </button>
                      </div>
                    </div>

                    <div className="tile-body">
                      {!cam.enabled ? (
                        <div className="disabled-placeholder">Stream Disabled</div>
                      ) : analyticsOn ? (
                        <img
                          src={apiUrl(`/cameras/${cam.id}/analytics/mjpeg`)}
                          alt={`${cam.name} AI Analytics`}
                          className="player-video"
                        />
                      ) : !cam.online ? (
                        <div className="player-overlay">
                          {!cam.error && <div className="spinner" />}
                          <span className="overlay-text" style={{ padding: "0 16px", textAlign: "center" }}>
                            {cam.error ? `Stream error: ${cam.error}` : "Waiting for stream..."}
                          </span>
                        </div>
                      ) : protocol === "webrtc" ? (
                        <WebRTCPlayer streamKey={streamKey} maxBitrate={maxBitrate} />
                      ) : (
                        <HlsPlayer streamKey={streamKey} />
                      )}
                    </div>

                    {analyticsOn && (
                      <div className="analytics-bar">
                        <div className="analytics-chips">
                          {cam.analytics?.features?.detection !== false && (
                            <>
                              <span className="chip">Pedestrians: <b>{totalCounts.person ?? 0}</b></span>
                              <span className="chip">Cars: <b>{totalCounts.car ?? 0}</b></span>
                              <span className="chip">Bikes: <b>{totalCounts.bicycle ?? 0}</b></span>
                              <span className="chip">Moto: <b>{totalCounts.motorcycle ?? 0}</b></span>
                              <span className="chip">Bus/Truck: <b>{(totalCounts.bus ?? 0) + (totalCounts.truck ?? 0)}</b></span>
                            </>
                          )}
                          {cam.analytics?.features?.zones !== false && (
                            <>
                              <span className="chip zone">Crosswalk: <b>{zoneCounts.crosswalk ?? 0}</b></span>
                              <span className="chip zone">Bike Lane: <b>{zoneCounts.bike_lane ?? 0}</b></span>
                              <span className="chip zone">Road: <b>{zoneCounts.road ?? 0}</b></span>
                            </>
                          )}
                          {cam.analytics?.features?.signal_violations !== false &&
                            cam.analytics?.ped_signal &&
                            cam.analytics.ped_signal !== "UNKNOWN" && (
                              <span className="chip zone">Signal: <b>{cam.analytics.ped_signal}</b></span>
                          )}
                          {cam.analytics?.features?.dwell_stalled !== false && (
                            <span className="chip">Waiting: <b>{cam.analytics?.waiting_crowd ?? 0}</b></span>
                          )}
                          {cam.analytics?.is_crowd && (
                            <span
                              className="chip"
                              style={{ background: "rgba(245, 158, 11, 0.2)", color: "#fbbf24" }}
                            >
                              Crowd: <b>{cam.analytics?.crowd_level || "HIGH"} ({cam.analytics?.active_counts?.person ?? 0})</b>
                            </span>
                          )}
                          {cam.analytics?.features?.ped_crossing !== false && (
                            <span className="chip zone">
                              Ped Cross In/Out: <b>{cam.analytics?.ped_crossing?.entering ?? 0}/{cam.analytics?.ped_crossing?.leaving ?? 0}</b>
                            </span>
                          )}
                          {cam.analytics?.features?.ped_direction !== false && (
                            <>
                              <span className="chip">
                                Dir L→R/R→L/Diag: <b>{cam.analytics?.ped_direction?.ltr ?? 0}/{cam.analytics?.ped_direction?.rtl ?? 0}/{cam.analytics?.ped_direction?.diagonal ?? 0}</b>
                              </span>
                              <span className="chip">
                                Avg Cross: <b>{cam.analytics?.ped_direction?.avg_travel_sec ?? 0}s</b>
                              </span>
                            </>
                          )}
                          {cam.analytics?.features?.ped_waiting !== false && (
                            <span className="chip">
                              Wait Avg/Max: <b>{cam.analytics?.ped_waiting?.avg_wait_sec ?? 0}s/{cam.analytics?.ped_waiting?.max_wait_sec ?? 0}s</b>
                            </span>
                          )}
                          {cam.analytics?.features?.crowd_density !== false && (
                            <span className="chip zone">
                              Density: <b>{Math.max(cam.analytics?.crowd_density?.crosswalk_per_m2 ?? 0, cam.analytics?.crowd_density?.sidewalk_per_m2 ?? 0)} /m²</b>
                              {cam.analytics?.crowd_density?.accumulating ? " ↑" : ""}
                            </span>
                          )}
                        </div>
                        <button
                          type="button"
                          className="icon-btn"
                          onClick={() => resetAnalytics(cam.id)}
                          title="Reset counters"
                        >
                          <RotateCcw size={13} />
                        </button>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </main>

        <AnalyticsSidebar cameras={cameras} />
      </div>

      <CameraModal
        open={modalOpen}
        initialCamera={editingCam}
        onClose={() => setModalOpen(false)}
        onSave={handleSave}
        saving={adding || updating}
      />
    </div>
  );
}

import { useEffect, useState } from "react";
import { Bell, Trash2, Sliders, AlertTriangle, Info, X } from "lucide-react";
import {
  useStartAnalyticsMutation,
  useStopAnalyticsMutation,
  useUpdateAnalyticsFeaturesMutation,
} from "../api/cameras";

const ANALYTICS_OPTIONS = [
  {
    key: "detection",
    label: "Object Detection & Tracking",
    desc: "YOLO + ByteTrack (people, cars, bikes, buses)",
  },
  {
    key: "zones",
    label: "Zone Counting",
    desc: "Crosswalk, Bike Lane & Road polygons",
  },
  {
    key: "zone_alerts",
    label: "Zone Entry & Intrusion Alerts",
    desc: "Real-time alerts when objects enter zones",
  },
  {
    key: "crowd_alert",
    label: "Traffic / Crowd Spike Alert",
    desc: "Alert when >= 5 pedestrians or vehicles appear",
  },
  {
    key: "signal_violations",
    label: "Traffic Signal & Violations",
    desc: "Signal state, red-light, jaywalking & stop-line",
  },
  {
    key: "bike_lane_safety",
    label: "Bike Lane & Near-Miss Safety",
    desc: "Bike lane intrusion & vehicle-pedestrian proximity",
  },
  {
    key: "dwell_stalled",
    label: "Waiting Crowd & Stalled Vehicle",
    desc: "Curb waiting count & stationary vehicle (>8s) alert",
  },
  {
    key: "heatmap",
    label: "Traffic Flow Heatmap",
    desc: "Live density heatmap overlay on video",
  },
  {
    key: "ped_crossing",
    label: "Pedestrian Crossing In/Out",
    desc: "Count pedestrians entering & leaving crosswalk",
  },
  {
    key: "ped_direction",
    label: "Pedestrian Direction & Travel Time",
    desc: "L->R, R->L, diagonal movement & crossing time",
  },
  {
    key: "ped_waiting",
    label: "Pedestrian Waiting-Time",
    desc: "Avg & max wait time on footpath before crossing",
  },
  {
    key: "crowd_density",
    label: "Calibrated Crowd Density (m²)",
    desc: "People/m² in zones, accumulation & threshold alerts",
  },
];

const ALERT_CATEGORIES = [
  { key: "all", label: "All Alerts" },
  { key: "zone_entry", label: "Zone Entry" },
  { key: "jaywalking", label: "Jaywalking" },
  { key: "red_light", label: "Red-Light Violation" },
  { key: "stop_line", label: "Stop-Line Encroachment" },
  { key: "bike_lane_intrusion", label: "Bike Lane Intrusion" },
  { key: "near_miss", label: "Near-Miss Risk" },
  { key: "stalled_vehicle", label: "Stalled Vehicle" },
  { key: "traffic_spike", label: "Traffic / Crowd Spike" },
  { key: "crowd_density", label: "Crowd Density (m²)" },
];

const formatAlertTimestamp = (ts) => {
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return ts || "";
  return date.toLocaleString(undefined, {
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
};

export default function AnalyticsSidebar({ cameras }) {
  const [startAnalytics] = useStartAnalyticsMutation();
  const [stopAnalytics] = useStopAnalyticsMutation();
  const [updateFeatures] = useUpdateAnalyticsFeaturesMutation();

  const [alerts, setAlerts] = useState([]);
  const [wsConnected, setWsConnected] = useState(false);
  const [previewAlert, setPreviewAlert] = useState(null);
  const [alertFilter, setAlertFilter] = useState("all");

  useEffect(() => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}/api/ws/alerts`;
    let ws = null;
    let timer = null;
    let closed = false;

    const connect = () => {
      if (closed) return;
      ws = new WebSocket(wsUrl);
      ws.onopen = () => setWsConnected(true);
      ws.onmessage = (evt) => {
        try {
          const data = JSON.parse(evt.data);
          if (data.type === "snapshot" && Array.isArray(data.alerts)) {
            setAlerts(data.alerts);
          } else if (data.type === "alerts" && Array.isArray(data.alerts)) {
            setAlerts((prev) => [...data.alerts, ...prev].slice(0, 100));
          }
        } catch {
          // ignore malformed messages
        }
      };
      ws.onclose = () => {
        setWsConnected(false);
        if (!closed) timer = setTimeout(connect, 2000);
      };
    };

    connect();
    return () => {
      closed = true;
      if (timer) clearTimeout(timer);
      if (ws) ws.close();
    };
  }, []);

  const handleClearAlerts = async () => {
    setAlerts([]);
    try {
      await fetch("/api/alerts", { method: "DELETE" });
    } catch {
      // ignore
    }
  };

  const activeCam = cameras.find((c) => c.analytics?.running) || cameras[0] || null;
  const features = activeCam?.analytics?.features || {
    detection: true,
    zones: true,
    zone_alerts: true,
    crowd_alert: true,
    signal_violations: true,
    bike_lane_safety: true,
    dwell_stalled: true,
    heatmap: false,
    ped_crossing: true,
    ped_direction: true,
    ped_waiting: true,
    crowd_density: true,
  };
  const isRunning = Boolean(activeCam?.analytics?.running);

  const handleToggleMaster = async () => {
    if (!activeCam) return;
    if (isRunning) {
      await stopAnalytics(activeCam.id).unwrap();
    } else {
      await startAnalytics({ id: activeCam.id, fps: 12 }).unwrap();
    }
  };

  const handleToggleFeature = async (key) => {
    if (!activeCam) return;
    if (!isRunning) {
      const onlyOne = Object.fromEntries(
        ANALYTICS_OPTIONS.map((o) => [o.key, o.key === key])
      );
      await startAnalytics({ id: activeCam.id, fps: 12 }).unwrap();
      await updateFeatures({ id: activeCam.id, ...onlyOne }).unwrap();
      return;
    }

    const nextVal = !features[key];
    const nextFeatures = { ...features, [key]: nextVal };
    const anyLeft = ANALYTICS_OPTIONS.some((o) => Boolean(nextFeatures[o.key]));
    if (!anyLeft) {
      await stopAnalytics(activeCam.id).unwrap();
    } else {
      await updateFeatures({ id: activeCam.id, [key]: nextVal }).unwrap();
    }
  };

  const alertCounts = alerts.reduce((acc, a) => {
    const t = a.type || "other";
    acc[t] = (acc[t] || 0) + 1;
    return acc;
  }, {});

  const filteredAlerts =
    alertFilter === "all"
      ? alerts
      : alerts.filter((a) => a.type === alertFilter);

  return (
    <aside className="right-sidebar">
      {/* Live WebSocket Alerts Column */}
      <section className="sidebar-col alerts-col">
        <div className="sidebar-head">
          <div className="sidebar-title">
            <Bell size={15} />
            <span>Live Alerts</span>
            <span className="alert-count-badge">{filteredAlerts.length}</span>
            <span className={`ws-dot ${wsConnected ? "live" : ""}`} title={wsConnected ? "WebSocket connected" : "Disconnected"} />
          </div>
          {alerts.length > 0 && (
            <button type="button" className="icon-btn" onClick={handleClearAlerts} title="Clear alerts">
              <Trash2 size={14} />
            </button>
          )}
        </div>

        <div className="alert-filter-row">
          <select
            className="alert-filter-select"
            value={alertFilter}
            onChange={(e) => setAlertFilter(e.target.value)}
          >
            {ALERT_CATEGORIES.map((cat) => {
              const cnt = cat.key === "all" ? alerts.length : alertCounts[cat.key] || 0;
              return (
                <option key={cat.key} value={cat.key}>
                  {cat.label} ({cnt})
                </option>
              );
            })}
          </select>
        </div>

        <div className="alerts-list">
          {filteredAlerts.length === 0 ? (
            <div className="sidebar-empty">
              {alerts.length > 0
                ? "No alerts for this category."
                : isRunning
                ? "Listening for zone entries & traffic alerts..."
                : "Turn on Analytics to receive live alerts."}
            </div>
          ) : (
            filteredAlerts.map((a) => (
              <div key={a.id} className={`alert-card ${a.severity || "info"}`}>
                <div className="alert-icon">
                  {a.severity === "warning" ? <AlertTriangle size={14} /> : <Info size={14} />}
                </div>
                  <div className="alert-body">
                    <div className="alert-msg">{a.message}</div>
                    {a.image_url && (
                      <img
                        src={a.image_url}
                        alt={a.message}
                        className="alert-thumb"
                        onClick={() => setPreviewAlert(a)}
                        onError={(e) => {
                          e.currentTarget.style.display = "none";
                        }}
                        title="Click to view full snapshot"
                      />
                    )}
                    <div className="alert-meta">
                      <span>{a.stream_name}</span>
                      <span>{formatAlertTimestamp(a.timestamp)}</span>
                    </div>
                  </div>
              </div>
            ))
          )}
        </div>
      </section>

      {/* Analytics Toggles Column */}
      <section className="sidebar-col controls-col">
        <div className="sidebar-head">
          <div className="sidebar-title">
            <Sliders size={15} />
            <span>Analytics ({ANALYTICS_OPTIONS.length})</span>
          </div>
          {activeCam && (
            <button
              type="button"
              className={`toggle-pill ${isRunning ? "on" : "off"}`}
              onClick={handleToggleMaster}
              disabled={!activeCam.enabled}
            >
              {isRunning ? "ON" : "OFF"}
            </button>
          )}
        </div>

        {activeCam ? (
          <div className="toggle-list">
            {ANALYTICS_OPTIONS.map((opt) => {
              const on = isRunning && Boolean(features[opt.key]);
              return (
                <div key={opt.key} className="toggle-item">
                  <div className="toggle-info">
                    <div className="toggle-name">{opt.label}</div>
                    <div className="toggle-desc">{opt.desc}</div>
                  </div>
                  <button
                    type="button"
                    className={`toggle-pill ${on ? "on" : "off"}`}
                    onClick={() => handleToggleFeature(opt.key)}
                    disabled={!activeCam.enabled}
                  >
                    {on ? "ON" : "OFF"}
                  </button>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="sidebar-empty">Add a camera to configure analytics.</div>
        )}
      </section>
      {previewAlert && (
        <div className="modal-backdrop" onClick={() => setPreviewAlert(null)}>
          <div className="snapshot-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>{previewAlert.message}</h2>
              <button type="button" className="icon-btn" onClick={() => setPreviewAlert(null)}>
                <X size={18} />
              </button>
            </div>
            <img
              src={previewAlert.image_url}
              alt={previewAlert.message}
              className="snapshot-full"
              onError={(e) => {
                e.currentTarget.style.display = "none";
              }}
            />
            <div className="alert-meta" style={{ marginTop: 8 }}>
              <span>{previewAlert.stream_name}</span>
              <span>{formatAlertTimestamp(previewAlert.timestamp)}</span>
            </div>
          </div>
        </div>
      )}
    </aside>
  );
}

import { useEffect, useRef } from "react";

const CLASS_COLORS = {
  person: "#4ade80",
  bicycle: "#facc15",
  car: "#38bdf8",
  motorcycle: "#f472b6",
  bus: "#fb923c",
  truck: "#f87171",
};

const ZONE_COLORS = {
  crosswalk: "rgba(250, 204, 21, 0.55)",
  bike_lane: "rgba(248, 113, 113, 0.55)",
  road: "rgba(148, 163, 184, 0.45)",
};

const STALE_TTL_MS = 850;

export default function AnalyticsOverlay({ cameraId, active }) {
  const canvasRef = useRef(null);
  const latestRef = useRef({ boxes: [], zones: {}, ts: 0 });

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!active) {
      latestRef.current = { boxes: [], zones: {}, ts: 0 };
      if (canvas) {
        const ctx = canvas.getContext("2d");
        ctx?.clearRect(0, 0, canvas.width, canvas.height);
      }
      return;
    }

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}/api/ws/analytics/${cameraId}`;
    let ws = null;
    let reconnectTimer = null;
    let closed = false;

    const connect = () => {
      if (closed) return;
      ws = new WebSocket(wsUrl);
      ws.onmessage = (evt) => {
        try {
          const data = JSON.parse(evt.data);
          latestRef.current = {
            boxes: Array.isArray(data.boxes) ? data.boxes : [],
            zones: data.zones || {},
            ts: Date.now(),
          };
        } catch {
          // ignore malformed messages
        }
      };
      ws.onclose = () => {
        latestRef.current = { boxes: [], zones: {}, ts: 0 };
        if (!closed) {
          reconnectTimer = setTimeout(connect, 1500);
        }
      };
    };

    connect();

    // Render loop with strict TTL so boxes never linger as ghosts
    let rafId = 0;
    const render = () => {
      if (canvas) {
        const rect = canvas.getBoundingClientRect();
        const w = Math.round(rect.width);
        const h = Math.round(rect.height);
        if (w > 0 && h > 0) {
          if (canvas.width !== w || canvas.height !== h) {
            canvas.width = w;
            canvas.height = h;
          }
          const ctx = canvas.getContext("2d");
          ctx.clearRect(0, 0, w, h);

          const { boxes, zones, ts } = latestRef.current;
          const isFresh = ts > 0 && Date.now() - ts <= STALE_TTL_MS;

          // Draw zones
          if (zones && typeof zones === "object") {
            for (const [zname, pts] of Object.entries(zones)) {
              if (!Array.isArray(pts) || pts.length < 3) continue;
              ctx.save();
              ctx.strokeStyle = ZONE_COLORS[zname] || "rgba(255,255,255,0.4)";
              ctx.lineWidth = 1.5;
              ctx.beginPath();
              pts.forEach(([nx, ny], idx) => {
                const px = nx * w;
                const py = ny * h;
                if (idx === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
              });
              ctx.closePath();
              ctx.stroke();

              ctx.fillStyle = ZONE_COLORS[zname] || "rgba(255,255,255,0.7)";
              ctx.font = "600 11px Inter, system-ui, sans-serif";
              ctx.fillText(zname.toUpperCase(), pts[0][0] * w + 6, Math.max(14, pts[0][1] * h + 14));
              ctx.restore();
            }
          }

          // Draw only fresh bounding boxes
          if (isFresh && boxes.length > 0) {
            for (const b of boxes) {
              const x = b.x1 * w;
              const y = b.y1 * h;
              const bw = (b.x2 - b.x1) * w;
              const bh = (b.y2 - b.y1) * h;
              const color = CLASS_COLORS[b.label] || "#22d3ee";

              ctx.save();
              ctx.strokeStyle = color;
              ctx.lineWidth = 2;
              ctx.strokeRect(x, y, bw, bh);

              const tag = b.track_id != null ? `${b.label} #${b.track_id}` : b.label;
              ctx.font = "600 11px Inter, system-ui, sans-serif";
              const tw = ctx.measureText(tag).width + 8;
              const ty = Math.max(0, y - 18);
              ctx.fillStyle = "rgba(11, 15, 23, 0.8)";
              ctx.fillRect(x, ty, tw, 17);
              ctx.fillStyle = color;
              ctx.fillText(tag, x + 4, ty + 12);
              ctx.restore();
            }
          }
        }
      }
      rafId = requestAnimationFrame(render);
    };
    rafId = requestAnimationFrame(render);

    return () => {
      closed = true;
      cancelAnimationFrame(rafId);
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (ws) ws.close();
    };
  }, [cameraId, active]);

  if (!active) return null;

  return <canvas ref={canvasRef} className="analytics-canvas" />;
}

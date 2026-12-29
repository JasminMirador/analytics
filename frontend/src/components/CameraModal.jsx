import { useState, useEffect } from "react";
import { X } from "lucide-react";

export default function CameraModal({ open, initialCamera, onClose, onSave, saving }) {
  const [name, setName] = useState("");
  const [rtspUrl, setRtspUrl] = useState("");
  const [subStreamRtsp, setSubStreamRtsp] = useState("");
  const [rtspTransport, setRtspTransport] = useState("automatic");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return;
    setName(initialCamera?.name || "");
    setRtspUrl(initialCamera?.rtsp_url || "");
    setSubStreamRtsp(initialCamera?.sub_stream_rtsp || "");
    setRtspTransport(initialCamera?.rtsp_transport || "automatic");
    setError("");
  }, [open, initialCamera]);

  if (!open) return null;

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    if (!name.trim()) return setError("Camera name is required.");
    if (!rtspUrl.trim()) return setError("RTSP / Stream URL is required.");

    try {
      await onSave({
        name: name.trim(),
        rtsp_url: rtspUrl.trim(),
        sub_stream_rtsp: subStreamRtsp.trim(),
        rtsp_transport: rtspTransport,
      });
      onClose();
    } catch (err) {
      setError(err?.data?.detail || err?.message || "Failed to save camera");
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>{initialCamera ? "Edit Camera" : "Add Camera"}</h2>
          <button type="button" className="icon-btn" onClick={onClose}>
            <X size={18} />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="modal-form">
          <label>
            Camera Name
            <input
              type="text"
              placeholder="e.g. Front Gate"
              value={name}
              onChange={(e) => setName(e.target.value)}
              autoFocus
            />
          </label>

          <label>
            Main Stream URL (RTSP / HTTP / YouTube Live)
            <input
              type="text"
              placeholder="rtsp://user:pass@192.168.1.50:554/stream1 or https://youtube.com/live/..."
              value={rtspUrl}
              onChange={(e) => setRtspUrl(e.target.value)}
            />
          </label>

          <label>
            Sub-Stream RTSP URL <span className="muted">(optional, used for grid view)</span>
            <input
              type="text"
              placeholder="rtsp://user:pass@192.168.1.50:554/stream2"
              value={subStreamRtsp}
              onChange={(e) => setSubStreamRtsp(e.target.value)}
            />
          </label>

          <label>
            RTSP Transport
            <select
              value={rtspTransport}
              onChange={(e) => setRtspTransport(e.target.value)}
            >
              <option value="automatic">Automatic</option>
              <option value="tcp">TCP</option>
              <option value="udp">UDP</option>
              <option value="multicast">Multicast</option>
            </select>
          </label>

          {error && <div className="form-error">{error}</div>}

          <div className="modal-actions">
            <button type="button" className="btn-secondary" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="btn-primary" disabled={saving}>
              {saving ? "Saving..." : initialCamera ? "Update" : "Add Camera"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

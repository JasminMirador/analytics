import { useEffect, useRef, useState, memo } from "react";
import Hls from "hls.js";
import { Volume2, VolumeX } from "lucide-react";
import { hlsUrl } from "../config/appConfig";

function HlsPlayer({ streamKey, muted: initialMuted = true }) {
  const videoRef = useRef(null);
  const [status, setStatus] = useState("connecting");
  const [muted, setMuted] = useState(initialMuted);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !streamKey) return;

    const src = hlsUrl(streamKey);
    setStatus("connecting");

    if (Hls.isSupported()) {
      const hls = new Hls({
        lowLatencyMode: true,
        liveSyncDurationCount: 2,
        liveMaxLatencyDurationCount: 5,
      });
      hls.loadSource(src);
      hls.attachMedia(video);
      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        setStatus("connected");
        video.play().catch(() => {});
      });
      hls.on(Hls.Events.ERROR, (_evt, data) => {
        if (data.fatal) {
          setStatus("error");
        }
      });
      return () => hls.destroy();
    }

    if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = src;
      video.onloadedmetadata = () => {
        setStatus("connected");
        video.play().catch(() => {});
      };
    }
  }, [streamKey]);

  return (
    <div className="player-wrap">
      <video
        ref={videoRef}
        autoPlay
        playsInline
        muted={muted}
        className="player-video"
      />
      {status !== "connected" && (
        <div className="player-overlay">
          <div className="spinner" />
          <span className="overlay-text">
            {status === "error" ? `HLS failed (${streamKey})` : `Loading HLS (${streamKey})...`}
          </span>
        </div>
      )}
      {status === "connected" && (
        <div className="player-hud">
          <span className="hud-badge">HLS</span>
          <button
            type="button"
            className="hud-btn"
            onClick={(e) => {
              e.stopPropagation();
              setMuted((m) => !m);
            }}
            title={muted ? "Unmute" : "Mute"}
          >
            {muted ? <VolumeX size={14} /> : <Volume2 size={14} />}
          </button>
        </div>
      )}
    </div>
  );
}

export default memo(HlsPlayer);

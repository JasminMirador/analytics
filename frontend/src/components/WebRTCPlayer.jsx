import { useEffect, useRef, useState, memo } from "react";
import { Volume2, VolumeX } from "lucide-react";
import { whepUrl, whepSessionUrl } from "../config/appConfig";

function injectBandwidthIntoSdp(sdp, maxKbps) {
  if (!maxKbps || maxKbps <= 0) return sdp;
  const tiasLine = `b=TIAS:${maxKbps * 1000}`;
  const asBandwidth = `b=AS:${maxKbps}`;
  return sdp
    .split("\r\n")
    .map((line) => (line.startsWith("m=video") ? [line, tiasLine, asBandwidth].join("\r\n") : line))
    .join("\r\n");
}

function WebRTCPlayer({
  streamKey,
  maxBitrate,
  muted: initialMuted = true,
  onFallbackToHls,
}) {
  const videoRef = useRef(null);
  const pcRef = useRef(null);
  const sessionUrlRef = useRef(null);
  const lastStatsRef = useRef({ bytes: 0, ts: 0, frames: 0 });
  const retryAttemptRef = useRef(0);

  const [currentKey, setCurrentKey] = useState(streamKey);
  const [status, setStatus] = useState("connecting");
  const [errorMsg, setErrorMsg] = useState("");
  const [muted, setMuted] = useState(initialMuted);
  const [stats, setStats] = useState({ mbps: null, res: null, fps: null });

  useEffect(() => {
    retryAttemptRef.current = 0;
    setCurrentKey(streamKey);
  }, [streamKey]);

  useEffect(() => {
    if (!currentKey) return;
    let cancelled = false;
    let retryTimer = null;

    setStatus("connecting");
    setErrorMsg("");

    const cleanup = () => {
      if (retryTimer) clearTimeout(retryTimer);
      if (pcRef.current) {
        pcRef.current.close();
        pcRef.current = null;
      }
      if (sessionUrlRef.current) {
        fetch(sessionUrlRef.current, { method: "DELETE" }).catch(() => {});
        sessionUrlRef.current = null;
      }
    };

    const connect = async () => {
      cleanup();
      if (cancelled) return;

      const pc = new RTCPeerConnection({
        iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
      });
      pcRef.current = pc;

      pc.addTransceiver("video", { direction: "recvonly" });
      pc.addTransceiver("audio", { direction: "recvonly" });

      pc.ontrack = (event) => {
        if (videoRef.current && event.streams[0]) {
          videoRef.current.srcObject = event.streams[0];
        }
      };

      pc.onconnectionstatechange = () => {
        if (cancelled) return;
        const s = pc.connectionState;
        if (s === "connected") {
          retryAttemptRef.current = 0;
          setStatus("connected");
        } else if (s === "failed" || s === "disconnected") {
          setStatus("reconnecting");
          retryTimer = setTimeout(connect, 3000);
        }
      };

      try {
        const offer = await pc.createOffer();
        const modifiedSdp = injectBandwidthIntoSdp(offer.sdp, maxBitrate);
        await pc.setLocalDescription({ type: offer.type, sdp: modifiedSdp });

        // Wait briefly for ICE gathering so SDP has candidates
        await new Promise((resolve) => {
          if (pc.iceGatheringState === "complete") return resolve();
          const timer = setTimeout(resolve, 1500);
          pc.onicegatheringstatechange = () => {
            if (pc.iceGatheringState === "complete") {
              clearTimeout(timer);
              resolve();
            }
          };
        });

        if (cancelled) return;

        const res = await fetch(whepUrl(currentKey), {
          method: "POST",
          headers: { "Content-Type": "application/sdp" },
          body: pc.localDescription.sdp,
        });

        if (!res.ok) {
          let detail = "";
          try {
            const raw = await res.text();
            try {
              const parsed = JSON.parse(raw);
              detail = parsed?.error || raw;
            } catch {
              detail = raw;
            }
          } catch {
            // ignore body read errors
          }
          detail = (detail || "").trim();

          const isMissingPath =
            res.status === 404 ||
            /not configured|not found|not ready|no stream is available/i.test(detail);

          // Try _h264 transcoded fallback once only for codec/track issues (e.g. H.265)
          if (
            !isMissingPath &&
            !currentKey.endsWith("_h264") &&
            !currentKey.endsWith("_sub")
          ) {
            setCurrentKey(`${currentKey}_h264`);
            return;
          }
          throw new Error(detail ? `WHEP HTTP ${res.status}: ${detail}` : `WHEP HTTP ${res.status}`);
        }

        const location = res.headers.get("Location");
        sessionUrlRef.current = whepSessionUrl(location);

        const answerSdp = await res.text();
        if (cancelled) return;
        await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });
      } catch (err) {
        if (cancelled) return;
        setStatus("error");
        setErrorMsg(err.message || "WebRTC connection failed");
        if (onFallbackToHls) {
          onFallbackToHls();
        } else {
          const delay = Math.min(4000 * Math.pow(2, retryAttemptRef.current), 15000);
          retryAttemptRef.current = Math.min(retryAttemptRef.current + 1, 3);
          retryTimer = setTimeout(() => {
            if (cancelled) return;
            if (currentKey !== streamKey) {
              setCurrentKey(streamKey);
            } else {
              connect();
            }
          }, delay);
        }
      }
    };

    connect();
    return () => {
      cancelled = true;
      cleanup();
    };
  }, [currentKey, maxBitrate]);

  // Poll WebRTC inbound-rtp stats
  useEffect(() => {
    if (status !== "connected") return;
    const interval = setInterval(async () => {
      const pc = pcRef.current;
      if (!pc) return;
      try {
        const report = await pc.getStats();
        report.forEach((stat) => {
          if (stat.type === "inbound-rtp" && stat.kind === "video") {
            const now = stat.timestamp;
            const prev = lastStatsRef.current;
            let mbps = null;
            let fps = null;
            if (prev.ts > 0 && now > prev.ts) {
              const dt = (now - prev.ts) / 1000;
              mbps = (((stat.bytesReceived - prev.bytes) * 8) / dt / 1_000_000).toFixed(2);
              if (stat.framesDecoded >= prev.frames) {
                fps = Math.round((stat.framesDecoded - prev.frames) / dt);
              }
            }
            lastStatsRef.current = {
              bytes: stat.bytesReceived || 0,
              ts: now,
              frames: stat.framesDecoded || 0,
            };
            const res =
              stat.frameWidth && stat.frameHeight
                ? `${stat.frameWidth}x${stat.frameHeight}`
                : null;
            setStats({ mbps, res, fps });
          }
        });
      } catch {
        // ignore stats errors
      }
    }, 2000);
    return () => clearInterval(interval);
  }, [status]);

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
            {status === "error" ? errorMsg : `Connecting (${currentKey})...`}
          </span>
        </div>
      )}

      {status === "connected" && (
        <div className="player-hud">
          <span className="hud-badge">
            {stats.res || "LIVE"}
            {stats.fps ? ` · ${stats.fps}fps` : ""}
            {stats.mbps ? ` · ${stats.mbps} Mbps` : ""}
          </span>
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

export default memo(WebRTCPlayer);

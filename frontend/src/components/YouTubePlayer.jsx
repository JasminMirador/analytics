import { memo } from "react";

export function getYouTubeVideoId(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    const host = parsed.hostname.toLowerCase().replace(/^www\./, "");
    if (host === "youtu.be") {
      return parsed.pathname.split("/").filter(Boolean)[0] || null;
    }
    if (
      host === "youtube.com" ||
      host === "m.youtube.com" ||
      host === "youtube-nocookie.com"
    ) {
      const parts = parsed.pathname.split("/").filter(Boolean);
      if (parts[0] === "watch") return parsed.searchParams.get("v");
      if (["live", "embed", "shorts", "v"].includes(parts[0]) && parts[1]) {
        return parts[1];
      }
    }
  } catch {
    return null;
  }
  return null;
}

function YouTubePlayer({ url }) {
  const videoId = getYouTubeVideoId(url);
  if (!videoId) {
    return <div className="disabled-placeholder">Invalid YouTube URL</div>;
  }

  const embedSrc = `https://www.youtube.com/embed/${encodeURIComponent(
    videoId
  )}?autoplay=1&mute=1&playsinline=1&rel=0`;

  return (
    <div className="player-wrap">
      <iframe
        src={embedSrc}
        title={`YouTube ${videoId}`}
        className="player-video"
        style={{ border: 0 }}
        allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
        allowFullScreen
      />
    </div>
  );
}

export default memo(YouTubePlayer);

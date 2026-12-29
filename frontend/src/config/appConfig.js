const env = () => window.__ENV__ || {};

const joinUrl = (base, path = "") => {
  const b = (base || "").replace(/\/+$/, "");
  const p = (path || "").replace(/^\/+/, "");
  return b ? `${b}/${p}` : `/${p}`;
};

export const apiUrl = (path = "") =>
  joinUrl(env().API_BASE_URL || "", `${env().API_PREFIX ?? "/api"}${path}`);

export const whepUrl = (streamKey) =>
  joinUrl(env().WHEP_BASE_URL || "/whep", `${encodeURIComponent(streamKey)}/whep`);

export const whepSessionUrl = (locationHeader) => {
  if (!locationHeader) return null;
  if (/^https?:\/\//i.test(locationHeader)) return locationHeader;
  const base = (env().WHEP_BASE_URL || "/whep").replace(/\/+$/, "");
  if (locationHeader.startsWith(base)) return locationHeader;
  return `${base}${locationHeader.startsWith("/") ? "" : "/"}${locationHeader}`;
};

export const hlsUrl = (streamKey) =>
  joinUrl(env().HLS_BASE_URL || "/hls", `${encodeURIComponent(streamKey)}/index.m3u8`);


import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    host: "0.0.0.0",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        ws: true,
      },
      "/whep": {
        target: "http://127.0.0.1:8889",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/whep/, ""),
      },
      "/hls": {
        target: "http://127.0.0.1:8888",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/hls/, ""),
      },
    },
  },
});

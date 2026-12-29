# Streamer — Lightweight LiveView

Standalone RTSP camera management + WebRTC/HLS LiveView extracted from VMS.

## Prerequisites
- **MediaMTX** binary (`mediamtx.exe` / `mediamtx`)
- **Python 3.10+**
- **Node.js 18+**

## 1. Start MediaMTX
```bash
mediamtx mediamtx.yml
```
Ports used:
- API: `9997`
- RTSP: `8554`
- HLS: `8888`
- WebRTC (WHEP): `8889`

## 2. Start Backend
```bash
cd backend
pip install -r requirements.txt
python app.py
```
Runs on `http://127.0.0.1:8000` and stores cameras in `backend/cameras.db` (SQLite).

## 3. Start Frontend
```bash
cd frontend
npm install
npm run dev
```
Open `http://localhost:5173` and click **Add Camera** to add an RTSP stream URL.

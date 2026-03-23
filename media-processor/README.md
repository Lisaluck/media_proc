# MediaForge — Full-Stack Media Processing App

A full-stack application for processing media files (thumbnails, compression, audio extraction) using a **Python FastAPI** backend with **FFmpeg via subprocess**, and a **clean HTML/JS frontend**.

---

## Architecture

```
┌─────────────────┐        ┌──────────────────────────────────────┐
│                 │        │          Python Backend               │
│   Frontend      │ ──────▶│  POST /process  →  background job    │
│   (HTML/JS)     │        │  GET  /status/{id}  (polling)        │
│                 │ ◀────── │  GET  /outputs/{file}  (static)      │
└─────────────────┘        │                                      │
                            │  subprocess → ffmpeg → output file  │
                            └──────────────────────────────────────┘
```

**Key design decisions:**
- Async background jobs so the API returns immediately; client polls `/status/{id}`
- `subprocess` module used directly — no FFmpeg Python wrappers
- File downloads streamed with a size cap (500 MB) to prevent server OOM
- Input sanitization against shell-injection (no `shell=True`, no string interpolation into commands)
- Temp directories cleaned up after each job

---

## Setup & Running

### Option A — Docker (recommended)

```bash
git clone <your-repo-url>
cd media-processor
docker compose up --build
```

- Frontend: http://localhost:3000
- Backend API: http://localhost:8000
- API docs (Swagger): http://localhost:8000/docs

### Option B — Local (without Docker)

**Prerequisites:** Python 3.11+, FFmpeg installed (`ffmpeg -version`)

```bash
# Backend
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --reload --port 8000

# Frontend (separate terminal — just open the file)
# Option 1: open directly
open frontend/index.html

# Option 2: serve via Python
cd frontend
python -m http.server 3000
# then visit http://localhost:3000
```

> **Note:** When running locally with the frontend served from a different port,
> the `API_BASE` in `frontend/index.html` is auto-detected as `http://localhost:8000`.
> No changes needed.

---

## API Reference

### `POST /process`

Submit a media processing job.

```json
Request:
{
  "url": "https://example.com/video.mp4",
  "operation": "thumbnail"   // "thumbnail" | "compress" | "extract_audio"
}

Response (202):
{
  "job_id": "a3f9c2...",
  "status": "queued"
}
```

### `GET /status/{job_id}`

Poll for job result.

```json
// While processing:
{ "job_id": "a3f9c2...", "status": "downloading", "output": null, "message": null }

// On success:
{ "job_id": "a3f9c2...", "status": "done", "output": "/outputs/abc123.jpg", "message": null }

// On failure:
{ "job_id": "a3f9c2...", "status": "error", "output": null, "message": "FFmpeg failed: ..." }
```

### `GET /health`

Health check — also verifies FFmpeg is available.

### `GET /outputs/{filename}`

Directly download a processed file.

---

## FFmpeg Commands Used

| Operation | Command |
|-----------|---------|
| Thumbnail | `ffmpeg -y -ss 00:00:02 -i input -vframes 1 -q:v 2 output.jpg` |
| Compress  | `ffmpeg -y -i input -vcodec libx264 -crf 28 -preset fast -acodec aac -b:a 128k output.mp4` |
| Extract Audio | `ffmpeg -y -i input -vn -acodec libmp3lame -q:a 4 output.mp3` |

All commands use `subprocess.run()` with a list of arguments (no `shell=True`), a 120-second timeout, and captured stdout/stderr.

---

## Example API Usage (curl)

```bash
# Submit job
JOB=$(curl -s -X POST http://localhost:8000/process \
  -H "Content-Type: application/json" \
  -d '{"url":"https://www.w3schools.com/html/mov_bbb.mp4","operation":"thumbnail"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['job_id'])")

echo "Job ID: $JOB"

# Poll until done
while true; do
  STATUS=$(curl -s http://localhost:8000/status/$JOB)
  echo $STATUS
  echo $STATUS | python3 -c "import sys,json; s=json.load(sys.stdin); exit(0 if s['status'] in ('done','error') else 1)" && break
  sleep 1
done
```

---

## Sample Inputs

| URL | Operation | Expected output |
|-----|-----------|-----------------|
| `https://www.w3schools.com/html/mov_bbb.mp4` | thumbnail | JPEG frame at 2s |
| `https://www.w3schools.com/html/mov_bbb.mp4` | compress | Smaller MP4 |
| `https://www.w3schools.com/html/mov_bbb.mp4` | extract_audio | MP3 audio |
| `https://www.learningcontainer.com/wp-content/uploads/2020/05/sample-mp4-file.mp4` | thumbnail | JPEG thumbnail |

---

## Error Handling

| Scenario | Handling |
|----------|----------|
| Invalid URL format | Pydantic validator rejects before download |
| URL returns non-200 | `httpx` raises `HTTPStatusError` |
| File too large (>500 MB) | Streaming check aborts download |
| Unsupported format | FFmpeg returns non-zero; error captured from stderr |
| FFmpeg not installed | Caught and returned as meaningful error |
| Subprocess timeout | `subprocess.TimeoutExpired` caught after 120s |
| Shell injection attempt | All args passed as list — `shell=False` always |

---

## Security Notes

- `subprocess` is called with **argument lists**, never `shell=True`
- Input filenames are **sanitized** (only `[a-zA-Z0-9._-]` allowed)
- URL is **validated** by regex before any network call
- File size is **capped** during streaming download
- Outputs are **served as static files** from a dedicated directory

---

## Bonus Features Implemented

- ✅ Loading indicator with progress stages
- ✅ Async background job processing (non-blocking API)
- ✅ Docker + Docker Compose setup
- ✅ Multiple concurrent requests handled (FastAPI async + background tasks)
- ✅ Health check endpoint with FFmpeg probe

---

## Assumptions

1. The backend is the single source of truth for processed files; no database is used (in-memory job store resets on restart).
2. Output files are not automatically deleted — a production system would add a TTL/cleanup cron.
3. Frontend is a plain HTML file to keep dependencies minimal and deployment simple.
4. FFmpeg must be installed on the host (or the Docker image handles it).

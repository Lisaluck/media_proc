import asyncio
import os
import subprocess
import tempfile
import traceback
import uuid
from enum import Enum
from pathlib import Path
from typing import Optional
import concurrent.futures

import aiohttp
import aiofiles
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="MediaForge API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

OUTPUTS_DIR = Path("outputs")
OUTPUTS_DIR.mkdir(exist_ok=True)
app.mount("/files", StaticFiles(directory=OUTPUTS_DIR), name="files")

FRONTEND = Path(__file__).parent.parent / "frontend" / "index.html"

# Create a thread pool for FFmpeg operations
executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

# ✅ LIMITS — 50MB max, 60s download, 180s ffmpeg
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024
DOWNLOAD_TIMEOUT    = aiohttp.ClientTimeout(total=60, connect=10, sock_read=20)
FFMPEG_TIMEOUT_SEC  = 180

jobs: dict[str, dict] = {}


class Operation(str, Enum):
    thumbnail     = "thumbnail"
    compress      = "compress"
    extract_audio = "extract_audio"


class ProcessRequest(BaseModel):
    url: str
    operation: Operation


class JobResponse(BaseModel):
    job_id: str


class StatusResponse(BaseModel):
    job_id:  str
    status:  str
    output:  Optional[str] = None
    message: Optional[str] = None


@app.get("/")
async def root():
    if FRONTEND.exists():
        return FileResponse(str(FRONTEND))
    return HTMLResponse("<h1>MediaForge running. frontend/index.html not found.</h1>")


@app.get("/health")
async def health():
    try:
        result = subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=5)
        ffmpeg_ok      = result.returncode == 0
        ffmpeg_version = result.stdout.decode(errors="replace").splitlines()[0] if ffmpeg_ok else "not found"
    except FileNotFoundError:
        ffmpeg_ok      = False
        ffmpeg_version = "NOT FOUND — run: winget install ffmpeg  OR  choco install ffmpeg"
    except Exception as e:
        ffmpeg_ok      = False
        ffmpeg_version = str(e)

    return {
        "status": "ok",
        "ffmpeg_available": ffmpeg_ok,
        "ffmpeg_version": ffmpeg_version,
        "limits": {
            "max_file_mb": MAX_FILE_SIZE_BYTES // (1024 * 1024),
            "download_timeout_sec": 60,
            "ffmpeg_timeout_sec": FFMPEG_TIMEOUT_SEC,
        },
    }


@app.post("/process", response_model=JobResponse, status_code=202)
async def process(req: ProcessRequest):
    if not req.url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="URL must start with http:// or https://")
    job_id = str(uuid.uuid4())
    jobs[job_id] = {"status": "queued", "output": None, "message": None}
    asyncio.create_task(_run_job(job_id, req.url, req.operation))
    return JobResponse(job_id=job_id)


@app.get("/status/{job_id}", response_model=StatusResponse)
async def status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return StatusResponse(job_id=job_id, **job)


# ─── Internal job runner ──────────────────────────────────────────────────────

async def _run_job(job_id: str, url: str, operation: Operation):
    input_path: Optional[Path] = None
    try:
        jobs[job_id]["status"] = "downloading"
        input_path = await _download(url)

        jobs[job_id]["status"] = "processing"
        
        # Run FFmpeg in thread pool to avoid Windows asyncio issues
        output_path = await asyncio.get_event_loop().run_in_executor(
            executor,
            _process_sync,
            input_path,
            operation
        )

        jobs[job_id].update({"status": "done", "output": f"/files/{output_path.name}"})
        print(f"[OK] Job {job_id} done → {output_path.name}")

    except asyncio.TimeoutError:
        msg = (
            f"Processing timed out after {FFMPEG_TIMEOUT_SEC}s. "
            "File may be too large or complex. Try a shorter/smaller file."
        )
        jobs[job_id].update({"status": "error", "message": msg})
        print(f"[TIMEOUT] Job {job_id}: {msg}")

    except Exception as exc:
        full_tb = traceback.format_exc()
        print(f"[ERROR] Job {job_id} failed:\n{full_tb}")

        msg = str(exc).strip()
        if not msg or msg == "None":
            msg = f"Unexpected error: {type(exc).__name__}. Check server terminal for details."
        jobs[job_id].update({"status": "error", "message": msg})

    finally:
        if input_path is not None:
            try:
                input_path.unlink(missing_ok=True)
            except Exception:
                pass


async def _download(url: str) -> Path:
    suffix = Path(url.split("?")[0]).suffix
    if not suffix or len(suffix) > 10:
        suffix = ".tmp"

    tmp_fd, tmp_name = tempfile.mkstemp(suffix=suffix)
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }

    print(f"[DOWNLOAD] Starting: {url}")

    try:
        async with aiohttp.ClientSession(timeout=DOWNLOAD_TIMEOUT, headers=headers) as session:
            async with session.get(url, allow_redirects=True) as resp:

                print(f"[DOWNLOAD] HTTP {resp.status} | Content-Type: {resp.headers.get('Content-Type','?')} | Content-Length: {resp.headers.get('Content-Length','unknown')}")

                if resp.status != 200:
                    raise RuntimeError(
                        f"Download failed: HTTP {resp.status}. Use a direct public media URL."
                    )

                content_type = resp.headers.get("Content-Type", "")
                if "text/html" in content_type:
                    raise RuntimeError(
                        "Server returned an HTML page, not a media file. "
                        "Use a direct link ending in .mp4 / .mp3 etc."
                    )

                cl = resp.headers.get("Content-Length")
                if cl and int(cl) > MAX_FILE_SIZE_BYTES:
                    raise RuntimeError(
                        f"File too large: {int(cl) // (1024*1024)} MB "
                        f"(server limit is {MAX_FILE_SIZE_BYTES // (1024*1024)} MB). "
                        "Use a smaller file."
                    )

                downloaded = 0
                async with aiofiles.open(tmp_path, "wb") as f:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        downloaded += len(chunk)
                        if downloaded > MAX_FILE_SIZE_BYTES:
                            raise RuntimeError(
                                f"File exceeds size limit of "
                                f"{MAX_FILE_SIZE_BYTES // (1024*1024)} MB. "
                                "Download aborted."
                            )
                        await f.write(chunk)

    except aiohttp.ServerTimeoutError:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError("Download timed out — server too slow or file too large.")
    except aiohttp.ClientConnectorError as e:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Cannot connect to media server: {e}")
    except aiohttp.InvalidURL:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Invalid URL: {url}")
    except RuntimeError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Unexpected download error: {type(e).__name__}: {e}")

    size = tmp_path.stat().st_size
    if size == 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(
            "Downloaded file is 0 bytes. URL may require login or is not a direct media link."
        )

    print(f"[DOWNLOAD] Done: {size / (1024*1024):.1f} MB saved to {tmp_path}")
    return tmp_path


def _process_sync(input_path: Path, operation: Operation) -> Path:
    """Synchronous FFmpeg processing (runs in thread pool)"""
    out_name = uuid.uuid4().hex
    operation = Operation(operation)

    if operation == Operation.thumbnail:
        out_path = OUTPUTS_DIR / f"{out_name}.jpg"
        cmd = [
            "ffmpeg", "-y",
            "-ss", "00:00:01",
            "-i", str(input_path),
            "-frames:v", "1",
            "-vf", "scale=640:-1",
            "-q:v", "3",
            str(out_path),
        ]

    elif operation == Operation.compress:
        out_path = OUTPUTS_DIR / f"{out_name}.mp4"
        cmd = [
            "ffmpeg", "-y",
            "-i", str(input_path),
            "-c:v", "libx264",
            "-crf", "28",
            "-preset", "ultrafast",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_path),
        ]

    elif operation == Operation.extract_audio:
        out_path = OUTPUTS_DIR / f"{out_name}.mp3"
        cmd = [
            "ffmpeg", "-y",
            "-i", str(input_path),
            "-vn",
            "-c:a", "libmp3lame",
            "-q:a", "4",
            str(out_path),
        ]

    else:
        raise ValueError(f"Unknown operation: {operation}")

    print(f"[FFMPEG] Running: {' '.join(cmd)}")
    
    try:
        # Run FFmpeg synchronously with timeout
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=FFMPEG_TIMEOUT_SEC,
            text=True
        )
        
        stderr_text = result.stderr
        
        # Print last 30 lines for debugging
        lines = stderr_text.strip().splitlines()
        print(f"[FFMPEG STDERR — last 30 lines]\n" + "\n".join(lines[-30:]))

        if result.returncode != 0:
            relevant = "\n".join(lines[-20:])
            raise RuntimeError(f"FFmpeg failed (exit {result.returncode}):\n{relevant}")

        if not out_path.exists() or out_path.stat().st_size == 0:
            raise RuntimeError(
                f"FFmpeg ran but output file is missing or empty for operation '{operation}'. "
                "Input file may be corrupt or unsupported format."
            )

        print(f"[FFMPEG] Output: {out_path.name} ({out_path.stat().st_size / 1024:.1f} KB)")
        return out_path
        
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"FFmpeg processing timed out after {FFMPEG_TIMEOUT_SEC} seconds")
    except FileNotFoundError:
        raise RuntimeError(
            "FFmpeg is not installed!\n"
            "Windows: winget install ffmpeg\n"
            "Ubuntu:  apt install ffmpeg\n"
            "macOS:   brew install ffmpeg"
        )
    except Exception as e:
        raise RuntimeError(f"FFmpeg error: {str(e)}")


# Cleanup function for shutdown
@app.on_event("shutdown")
async def shutdown_event():
    executor.shutdown(wait=True)
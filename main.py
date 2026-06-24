import os
import uuid
import shutil
import mimetypes
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

import yt_dlp
from parth_dl import InstagramDownloader

app = FastAPI(title="Media Downloader API")
print(yt_dlp.version.__version__)
# CORS - allow your React frontend's origin(s). Update this list once you
# know your deployed frontend URL (e.g. https://yourapp.vercel.app).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten this in production to your frontend domain
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

# In-memory job store. Fine for a single-instance Render deployment.
# If you scale to multiple instances later, swap this for Redis.
JOBS: dict[str, dict] = {}

JOB_TTL_SECONDS = 60 * 30  # auto-clean job dirs after 30 minutes


class DownloadRequest(BaseModel):
    url: str
    quality: Optional[str] = None  # e.g. "1080p", ignored for Instagram


class QualityRequest(BaseModel):
    url: str


class DetailsRequest(BaseModel):
    url: str


YTDLP_DOMAINS = ["youtube.com", "youtu.be", "facebook.com", "fb.watch", "twitter.com", "x.com"]


def get_standard_label(height: int) -> str:
    standards = [144, 240, 360, 480, 720, 1080, 1440, 2160]
    closest = min(standards, key=lambda x: abs(x - height))
    return f"{closest}p"


def is_instagram(url: str) -> bool:
    return "instagram.com" in url


def is_ytdlp_platform(url: str) -> bool:
    return any(domain in url for domain in YTDLP_DOMAINS)


def cleanup_job_later(job_id: str, delay: int = JOB_TTL_SECONDS):
    def _cleanup():
        time.sleep(delay)
        job = JOBS.pop(job_id, None)
        if job and job.get("dir"):
            shutil.rmtree(job["dir"], ignore_errors=True)
    threading.Thread(target=_cleanup, daemon=True).start()


def run_download(job_id: str, url: str, quality: Optional[str]):
    """Runs in a background thread; updates JOBS[job_id] as it progresses."""
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    JOBS[job_id]["dir"] = str(job_dir)

    try:
        if is_instagram(url):
            JOBS[job_id]["status"] = "downloading"
            dl = InstagramDownloader()
            # If parth-dl supports an output-dir argument, pass it; otherwise
            # download then move files. Check parth-dl's actual signature -
            # adjust this call if it differs.
            cwd = os.getcwd()
            try:
                os.chdir(job_dir)
                dl.download(url)
            finally:
                os.chdir(cwd)

        elif is_ytdlp_platform(url):
            JOBS[job_id]["status"] = "downloading"

            format_str = "best"
            if quality:
                try:
                    target_height = int(quality.replace("p", ""))
                    format_str = f"bestvideo[height={target_height}]+bestaudio/best"
                except ValueError:
                    format_str = "best"

            ydl_opts = {
                "format": format_str,
                "outtmpl": str(job_dir / "%(title)s.%(ext)s"),
                "merge_output_format": "mp4",
                "noplaylist": True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
        else:
            JOBS[job_id]["status"] = "error"
            JOBS[job_id]["error"] = "Unsupported URL"
            return

        # Find what landed in the job dir - no ambiguity since it's a fresh,
        # isolated directory (this is what fixes the old race condition).
        produced = [p for p in job_dir.iterdir() if p.is_file()]
        if not produced:
            JOBS[job_id]["status"] = "error"
            JOBS[job_id]["error"] = "No file was produced by the downloader"
            return

        result_file = produced[0]
        mime_type, _ = mimetypes.guess_type(str(result_file))

        JOBS[job_id]["status"] = "done"
        JOBS[job_id]["filename"] = result_file.name
        JOBS[job_id]["filepath"] = str(result_file)
        JOBS[job_id]["mime_type"] = mime_type or "application/octet-stream"

    except Exception as e:
        JOBS[job_id]["status"] = "error"
        JOBS[job_id]["error"] = str(e)
    finally:
        cleanup_job_later(job_id)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/details")
def get_details(req: DetailsRequest):
    """Returns video metadata - title, thumbnail, uploader, duration, and
    available quality options - without downloading anything. Use this to
    render a preview card before the user commits to downloading."""
    url = req.url.strip()

    if is_instagram(url):
        try:
            dl = InstagramDownloader()
            info = dl.get_info(url)

            heights = set()
            for f in info.get("formats", []):
                if f.get("height"):
                    heights.add(get_standard_label(int(f["height"])))
            sorted_labels = sorted(heights, key=lambda x: int(x.replace("p", "")), reverse=True)

            media_type = info.get("type", "unknown")
            # Carousels/images have no video qualities to pick from
            if not info.get("formats"):
                sorted_labels = []

            return {
                "platform": "instagram",
                "title": info.get("title") or "Untitled",
                "uploader": info.get("uploader"),
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
                "media_type": media_type,
                "qualities": sorted_labels,
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Could not fetch Instagram details: {str(e)}")

    if is_ytdlp_platform(url):
        try:
            ydl_opts_info = {"noplaylist": True}
            with yt_dlp.YoutubeDL(ydl_opts_info) as ydl:
                info_dict = ydl.extract_info(url, download=False)
                formats = info_dict.get("formats", [])

            heights = set()
            for f in formats:
                if f.get("vcodec") != "none" and f.get("height"):
                    heights.add(get_standard_label(int(f["height"])))
            sorted_labels = sorted(heights, key=lambda x: int(x.replace("p", "")), reverse=True)

            return {
                "platform": "ytdlp",
                "title": info_dict.get("title") or "Untitled",
                "uploader": info_dict.get("uploader") or info_dict.get("channel"),
                "thumbnail": info_dict.get("thumbnail"),
                "duration": info_dict.get("duration"),  # seconds
                "media_type": "video",
                "qualities": sorted_labels,
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Could not fetch video details: {str(e)}")

    raise HTTPException(status_code=400, detail="Unsupported URL")


@app.post("/qualities")
def get_qualities(req: QualityRequest):
    """For YouTube/Facebook/Twitter URLs: returns available quality labels.
    Skip calling this for Instagram URLs - just call /download directly."""
    url = req.url

    if is_instagram(url):
        return {"platform": "instagram", "qualities": []}

    if not is_ytdlp_platform(url):
        raise HTTPException(status_code=400, detail="Unsupported URL")

    try:
        ydl_opts_info = {"noplaylist": True}
        with yt_dlp.YoutubeDL(ydl_opts_info) as ydl:
            info_dict = ydl.extract_info(url, download=False)
            formats = info_dict.get("formats", [])

        heights = set()
        for f in formats:
            if f.get("vcodec") != "none" and f.get("height"):
                heights.add(get_standard_label(int(f["height"])))

        sorted_labels = sorted(heights, key=lambda x: int(x.replace("p", "")), reverse=True)
        return {"platform": "ytdlp", "qualities": sorted_labels}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not fetch qualities: {str(e)}")


@app.post("/download")
def start_download(req: DownloadRequest):
    url = req.url.strip()

    if not (is_instagram(url) or is_ytdlp_platform(url)):
        raise HTTPException(
            status_code=400,
            detail="Unsupported URL. Use Instagram, YouTube, Facebook, or Twitter/X links.",
        )

    job_id = str(uuid.uuid4())
    JOBS[job_id] = {"status": "queued", "dir": None}

    thread = threading.Thread(target=run_download, args=(job_id, url, req.quality), daemon=True)
    thread.start()

    return {"job_id": job_id}


@app.get("/status/{job_id}")
def get_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired")

    response = {"status": job["status"]}
    if job["status"] == "error":
        response["error"] = job.get("error")
    if job["status"] == "done":
        response["filename"] = job.get("filename")
        response["mime_type"] = job.get("mime_type")
    return response


@app.get("/file/{job_id}")
def get_file(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired")
    if job["status"] != "done":
        raise HTTPException(status_code=409, detail=f"Job not ready yet (status: {job['status']})")

    filepath = job.get("filepath")
    if not filepath or not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="File no longer available")

    return FileResponse(
        path=filepath,
        media_type=job.get("mime_type", "application/octet-stream"),
        filename=job.get("filename"),
    )
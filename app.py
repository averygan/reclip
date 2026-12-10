import os
import re
import glob
import json
import time
import shutil
import tempfile
import subprocess
import threading
from uuid import uuid4
from flask import Flask, request, jsonify, send_file, render_template

app = Flask(__name__)

# Dùng biến môi trường DOWNLOAD_DIR nếu muốn trỏ thẳng ra ổ Windows (vd: /mnt/d/Downloads)
# Mặc định dùng thư mục temp hệ thống và giữ file trong FILE_TTL_SECONDS để hỗ trợ tải lại / resume file chục GB
BASE_WORK_DIR = os.environ.get("DOWNLOAD_DIR") or os.path.join(tempfile.gettempdir(), "ytdl_web_tmp")
os.makedirs(BASE_WORK_DIR, exist_ok=True)

FILE_TTL_SECONDS = int(os.environ.get("FILE_TTL_SECONDS", 7200))  # Giữ file 2 giờ để hỗ trợ resume/tải lại, sau đó tự xóa
INFO_TIMEOUT = 120       # 2 phút cho lấy thông tin video/playlist
DOWNLOAD_TIMEOUT = None  # Không giới hạn thời gian tải/ghép file lớn

jobs = {}
jobs_lock = threading.Lock()

PROGRESS_RE = re.compile(
    r"\[download\]\s+(?P<percent>\d+(?:\.\d+)?)%\s+of\s+~?\s*(?P<size>\S+)"
    r"(?:\s+at\s+(?P<speed>\S+))?(?:\s+ETA\s+(?P<eta>\S+))?"
)


def has_aria2c():
    return shutil.which("aria2c") is not None


def parse_ytdlp_json(stdout):
    """Parse yt-dlp JSON output (trả về object JSON hợp lệ đầu tiên)."""
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        return json.loads(line)
    raise ValueError("yt-dlp returned no data")


def cleanup_job_files(job_id):
    with jobs_lock:
        job = jobs.pop(job_id, None)
    if job:
        work_dir = job.get("work_dir")
        if work_dir and os.path.exists(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)


def cleanup_worker():
    """Dọn định kỳ các file cũ quá hạn FILE_TTL_SECONDS."""
    while True:
        time.sleep(120)
        now = time.time()
        expired_ids = []
        with jobs_lock:
            for jid, job in list(jobs.items()):
                if job.get("status") in ("done", "error") and (now - job.get("updated_at", now) > FILE_TTL_SECONDS):
                    expired_ids.append(jid)
        for jid in expired_ids:
            cleanup_job_files(jid)


def run_download(job_id, url, format_choice, format_id):
    work_dir = tempfile.mkdtemp(prefix=f"job_{job_id}_", dir=BASE_WORK_DIR)
    with jobs_lock:
        if job_id not in jobs:
            shutil.rmtree(work_dir, ignore_errors=True)
            return
        jobs[job_id]["work_dir"] = work_dir
        jobs[job_id]["updated_at"] = time.time()

    out_template = os.path.join(work_dir, f"{job_id}.%(ext)s")
    cmd = [
        "yt-dlp",
        "--force-ipv4",
        "--no-warnings",
        "--no-playlist",
        "--newline",
        "--socket-timeout", "30",
        "--retries", "20",
        "--fragment-retries", "20",
        "--concurrent-fragments", "8",
        "-o", out_template,
    ]

    # Dùng aria2c nếu có sẵn trong WSL để tăng tốc & ổn định cho file chục GB
    if has_aria2c():
        cmd += [
            "--downloader", "aria2c",
            "--downloader-args", "aria2c:-x 16 -s 16 -k 1M --connect-timeout=30 --timeout=60 --max-tries=10",
        ]

    if format_choice == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
    elif format_id:
        cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd.append(url)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            errors="replace",
        )

        last_output_lines = []
        start_time = time.time()

        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue

            last_output_lines.append(line)
            if len(last_output_lines) > 20:
                last_output_lines.pop(0)

            now = time.time()
            if DOWNLOAD_TIMEOUT and (now - start_time > DOWNLOAD_TIMEOUT):
                proc.kill()
                raise subprocess.TimeoutExpired(cmd, DOWNLOAD_TIMEOUT)

            m = PROGRESS_RE.search(line)
            if m:
                with jobs_lock:
                    if job_id in jobs:
                        jobs[job_id]["progress"] = float(m.group("percent"))
                        jobs[job_id]["size"] = m.group("size")
                        jobs[job_id]["speed"] = m.group("speed") or ""
                        jobs[job_id]["eta"] = m.group("eta") or ""
                        jobs[job_id]["stage"] = "downloading"
                        jobs[job_id]["updated_at"] = now
            elif "[Merger]" in line or "[ExtractAudio]" in line or "ffmpeg" in line.lower():
                with jobs_lock:
                    if job_id in jobs:
                        jobs[job_id]["stage"] = "merging"
                        jobs[job_id]["progress"] = 99.0
                        jobs[job_id]["updated_at"] = now

        returncode = proc.wait()
        if returncode != 0:
            err_msg = next((l for l in reversed(last_output_lines) if "ERROR:" in l), None)
            if not err_msg:
                err_msg = last_output_lines[-1] if last_output_lines else "yt-dlp failed"
            with jobs_lock:
                if job_id in jobs:
                    jobs[job_id]["status"] = "error"
                    jobs[job_id]["error"] = err_msg
                    jobs[job_id]["updated_at"] = time.time()
            shutil.rmtree(work_dir, ignore_errors=True)
            return

        files = [f for f in glob.glob(os.path.join(work_dir, f"{job_id}.*")) if not f.endswith(".part") and not f.endswith(".aria2")]
        if not files:
            with jobs_lock:
                if job_id in jobs:
                    jobs[job_id]["status"] = "error"
                    jobs[job_id]["error"] = "Download completed but no file was found"
                    jobs[job_id]["updated_at"] = time.time()
            shutil.rmtree(work_dir, ignore_errors=True)
            return

        ext_target = ".mp3" if format_choice == "audio" else ".mp4"
        target = [f for f in files if f.endswith(ext_target)]
        chosen = target[0] if target else files[0]

        for f in files:
            if f != chosen:
                try:
                    os.remove(f)
                except OSError:
                    pass

        ext = os.path.splitext(chosen)[1]
        with jobs_lock:
            title = jobs.get(job_id, {}).get("title", "").strip()

        if title:
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:100].strip()
            filename = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)
        else:
            filename = os.path.basename(chosen)

        file_size = os.path.getsize(chosen)

        with jobs_lock:
            if job_id in jobs:
                jobs[job_id]["status"] = "done"
                jobs[job_id]["stage"] = "done"
                jobs[job_id]["progress"] = 100.0
                jobs[job_id]["file"] = chosen
                jobs[job_id]["filename"] = filename
                jobs[job_id]["file_size"] = file_size
                jobs[job_id]["updated_at"] = time.time()

    except subprocess.TimeoutExpired:
        with jobs_lock:
            if job_id in jobs:
                jobs[job_id]["status"] = "error"
                jobs[job_id]["error"] = "Download timed out"
                jobs[job_id]["updated_at"] = time.time()
        shutil.rmtree(work_dir, ignore_errors=True)
    except Exception as e:
        with jobs_lock:
            if job_id in jobs:
                jobs[job_id]["status"] = "error"
                jobs[job_id]["error"] = str(e)
                jobs[job_id]["updated_at"] = time.time()
        shutil.rmtree(work_dir, ignore_errors=True)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.get_json(silent=True) or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = [
        "yt-dlp",
        "--force-ipv4",
        "--no-warnings",
        "--no-playlist",
        "--socket-timeout", "30",
        "-j",
        url,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=INFO_TIMEOUT)
        if result.returncode != 0:
            err_lines = result.stderr.strip().splitlines()
            return jsonify({"error": err_lines[-1] if err_lines else "Failed to fetch info"}), 400

        info = parse_ytdlp_json(result.stdout)

        best_by_height = {}
        for f in info.get("formats", []):
            height = f.get("height")
            if height and f.get("vcodec", "none") != "none":
                tbr = f.get("tbr") or 0
                if height not in best_by_height or tbr > (best_by_height[height].get("tbr") or 0):
                    best_by_height[height] = f

        formats = [
            {"id": f["format_id"], "label": f"{height}p", "height": height}
            for height, f in best_by_height.items()
        ]
        formats.sort(key=lambda x: x["height"], reverse=True)

        return jsonify({
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    data = request.get_json(silent=True) or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = [
        "yt-dlp",
        "--force-ipv4",
        "--no-warnings",
        "--flat-playlist",
        "--socket-timeout", "30",
        "-J",
        url,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=INFO_TIMEOUT)
        if result.returncode != 0:
            err_lines = result.stderr.strip().splitlines()
            return jsonify({"error": err_lines[-1] if err_lines else "Failed to fetch playlist"}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        urls = [entry.get("url") for entry in entries if entry.get("url")]
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.get_json(silent=True) or {}
    url = data.get("url", "").strip()
    format_choice = data.get("format", "video")
    format_id = data.get("format_id")
    title = data.get("title", "")

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = uuid4().hex[:10]
    with jobs_lock:
        jobs[job_id] = {
            "status": "downloading",
            "stage": "starting",
            "progress": 0.0,
            "size": "",
            "speed": "",
            "eta": "",
            "url": url,
            "title": title,
            "updated_at": time.time(),
        }

    thread = threading.Thread(target=run_download, args=(job_id, url, format_choice, format_id), daemon=True)
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        job["updated_at"] = time.time()
        return jsonify({
            "status": job["status"],
            "stage": job.get("stage", ""),
            "progress": job.get("progress", 0.0),
            "size": job.get("size", ""),
            "speed": job.get("speed", ""),
            "eta": job.get("eta", ""),
            "error": job.get("error"),
            "filename": job.get("filename"),
            "file_size": job.get("file_size"),
        })


@app.route("/api/file/<job_id>")
def download_file(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or job["status"] != "done":
            return jsonify({"error": "File not ready"}), 404
        file_path = job.get("file")
        filename = job.get("filename")
        job["updated_at"] = time.time()

    if not file_path or not os.path.exists(file_path):
        cleanup_job_files(job_id)
        return jsonify({"error": "File expired or missing"}), 404

    # conditional=True bật HTTP Range (Accept-Ranges: bytes) để trình duyệt/IDM có thể resume file chục GB
    # Không xóa ngay sau 1 request để tránh mất file khi browser mở nhiều kết nối range hoặc rớt mạng giữa chừng
    return send_file(
        file_path,
        as_attachment=True,
        download_name=filename,
        conditional=True,
    )


@app.route("/api/cleanup/<job_id>", methods=["POST", "DELETE"])
def manual_cleanup(job_id):
    cleanup_job_files(job_id)
    return jsonify({"ok": True})


# Dọn sạch thư mục tạm cũ từ lần chạy trước (nếu có) và bật luồng dọn định kỳ
shutil.rmtree(BASE_WORK_DIR, ignore_errors=True)
os.makedirs(BASE_WORK_DIR, exist_ok=True)
threading.Thread(target=cleanup_worker, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "0.0.0.0")
    app.run(host=host, port=port, threaded=True)

import os
import threading
from urllib.parse import urlparse, unquote
from pathlib import Path
import requests
from flask import Flask, render_template, send_file, jsonify, request
from flask_socketio import SocketIO, emit
import time
import re

app = Flask(__name__)
app.config["SECRET_KEY"] = "your-secret-key"
socketio = SocketIO(app)

DOWNLOADS_DIR = Path("downloads")
DOWNLOADS_DIR.mkdir(exist_ok=True)

# Store active downloads with their session info
active_downloads = {}


def sanitize_filename(filename):
    """Sanitize filename by removing invalid characters"""
    # Remove or replace invalid characters
    filename = re.sub(r'[<>:"/\\|?*]', "_", filename)
    # Remove control characters
    filename = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", filename)
    # Remove leading/trailing dots and spaces
    filename = filename.strip(". ")
    # Ensure filename is not empty and not too long
    if not filename:
        filename = f"download_{int(time.time())}"
    elif len(filename) > 255:
        name, ext = os.path.splitext(filename)
        filename = name[: 255 - len(ext)] + ext
    return filename


def get_filename_from_url(url):
    """Extract and sanitize filename from URL"""
    parsed = urlparse(url)
    # Get path without query parameters
    path = parsed.path
    filename = os.path.basename(path)

    # URL decode the filename
    filename = unquote(filename)

    # If no filename or no extension, generate one
    if not filename or "." not in filename:
        filename = f"download_{int(time.time())}"

    # Sanitize the filename
    filename = sanitize_filename(filename)

    return filename


def download_file(url, filename, session_id):
    """Download file with progress tracking and cancellation support"""
    try:
        response = requests.get(url, stream=True, timeout=30)
        response.raise_for_status()

        total_size = int(response.headers.get("content-length", 0))
        downloaded = 0

        file_path = DOWNLOADS_DIR / filename

        with open(file_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                # Check if download was cancelled
                if filename not in active_downloads:
                    # Clean up partial file
                    f.close()
                    if file_path.exists():
                        file_path.unlink()
                    socketio.emit(
                        "download_cancelled", {"filename": filename}, room=session_id
                    )
                    return

                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)

                    if total_size > 0:
                        progress = (downloaded / total_size) * 100
                        socketio.emit(
                            "download_progress",
                            {
                                "filename": filename,
                                "progress": progress,
                                "downloaded": downloaded,
                                "total": total_size,
                            },
                            room=session_id,
                        )

        # Download completed successfully
        socketio.emit(
            "download_complete",
            {"filename": filename, "size": downloaded},
            room=session_id,
        )

        if filename in active_downloads:
            del active_downloads[filename]

    except Exception as e:
        # Clean up partial file on error
        file_path = DOWNLOADS_DIR / filename
        if file_path.exists():
            file_path.unlink()

        socketio.emit(
            "download_error", {"filename": filename, "error": str(e)}, room=session_id
        )

        if filename in active_downloads:
            del active_downloads[filename]


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/files")
def list_files():
    """Get list of downloaded files"""
    files = []
    for file_path in DOWNLOADS_DIR.iterdir():
        if file_path.is_file():
            files.append(
                {
                    "name": file_path.name,
                    "size": file_path.stat().st_size,
                    "modified": file_path.stat().st_mtime,
                }
            )
    # Sort by modification time (newest first)
    files.sort(key=lambda x: x["modified"], reverse=True)
    return jsonify(files)


@app.route("/download/<filename>")
def download_file_route(filename):
    """Download file from server"""
    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        return send_file(file_path, as_attachment=True)
    return "File not found", 404


@app.route("/stream/<filename>")
def stream_file(filename):
    """Stream file for viewing"""
    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        return send_file(file_path)
    return "File not found", 404


@app.route("/delete/<filename>", methods=["DELETE"])
def delete_file(filename):
    """Delete file from server"""
    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        file_path.unlink()
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "File not found"}), 404


@socketio.on("connect")
def handle_connect():
    print(f"Client connected: {request.sid}")


@socketio.on("download_url")
def handle_download(data):
    url = data.get("url", "").strip()
    custom_filename = data.get("filename", "").strip()

    if not url:
        emit("download_error", {"error": "URL is required"})
        return

    if custom_filename:
        filename = sanitize_filename(custom_filename)
    else:
        filename = get_filename_from_url(url)

    # Check if file already exists
    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        emit("download_error", {"error": f"File {filename} already exists"})
        return

    # Check if download is already in progress
    if filename in active_downloads:
        emit(
            "download_error",
            {"error": f"Download of {filename} is already in progress"},
        )
        return

    # Store download info
    active_downloads[filename] = {
        "session_id": request.sid,
        "url": url,
        "start_time": time.time(),
    }

    # Start download in background thread
    thread = threading.Thread(target=download_file, args=(url, filename, request.sid))
    thread.daemon = True
    thread.start()

    emit("download_started", {"filename": filename})


@socketio.on("cancel_download")
def handle_cancel_download(data):
    filename = data.get("filename")

    if not filename:
        emit("download_error", {"error": "Filename is required"})
        return

    if filename in active_downloads:
        # Remove from active downloads to signal cancellation
        del active_downloads[filename]
        emit("download_cancelled", {"filename": filename})
    else:
        emit("download_error", {"error": "Download not found or already completed"})


@socketio.on("disconnect")
def handle_disconnect():
    """Clean up downloads when client disconnects"""
    print(f"Client disconnected: {request.sid}")
    # Cancel any active downloads from this session
    to_remove = []
    for filename, info in active_downloads.items():
        if info["session_id"] == request.sid:
            to_remove.append(filename)

    for filename in to_remove:
        del active_downloads[filename]


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=8000)

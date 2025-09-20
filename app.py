import os
import threading
import logging
import sys
from urllib.parse import urlparse, unquote
from pathlib import Path
import requests
from flask import Flask, render_template, send_file, jsonify, request
from flask_socketio import SocketIO, emit
import time
import re

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("downloads.log"), logging.StreamHandler(sys.stdout)],
)

logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config["SECRET_KEY"] = "your-secret-key"
socketio = SocketIO(app)

DOWNLOADS_DIR = Path("downloads")
DOWNLOADS_DIR.mkdir(exist_ok=True)

# Store active downloads with their session info
active_downloads = {}

logger.info("🚀 Download server starting up")
logger.info(f"📁 Downloads directory: {DOWNLOADS_DIR.absolute()}")


def sanitize_filename(filename):
    """Sanitize filename by removing invalid characters"""
    original_filename = filename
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

    if original_filename != filename:
        logger.info(f"🧹 Sanitized filename: '{original_filename}' → '{filename}'")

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
        logger.info(f"🎲 Generated filename for URL without clear filename: {filename}")

    # Sanitize the filename
    filename = sanitize_filename(filename)

    logger.info(f"📝 Extracted filename from URL: {filename}")
    return filename


def download_file(url, filename, session_id):
    """Download file with progress tracking and cancellation support"""
    logger.info(f"⬇️  Starting download: {filename} from {url}")
    start_time = time.time()

    try:
        logger.info(f"🌐 Making request to: {url}")
        response = requests.get(url, stream=True, timeout=30)
        response.raise_for_status()
        logger.info(f"✅ Request successful, status: {response.status_code}")

        total_size = int(response.headers.get("content-length", 0))
        downloaded = 0

        if total_size > 0:
            logger.info(
                f"📊 File size: {total_size:,} bytes ({total_size / (1024*1024):.2f} MB)"
            )
        else:
            logger.warning(
                "⚠️  Content-Length header not provided, progress tracking may be limited"
            )

        file_path = DOWNLOADS_DIR / filename
        logger.info(f"💾 Saving to: {file_path}")

        with open(file_path, "wb") as f:
            chunk_count = 0
            for chunk in response.iter_content(chunk_size=8192):
                # Check if download was cancelled
                if filename not in active_downloads:
                    logger.warning(f"❌ Download cancelled by user: {filename}")
                    # Clean up partial file
                    f.close()
                    if file_path.exists():
                        file_path.unlink()
                        logger.info(f"🗑️  Cleaned up partial file: {filename}")
                    socketio.emit(
                        "download_cancelled", {"filename": filename}, room=session_id
                    )
                    return

                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    chunk_count += 1

                    # Log progress every 1000 chunks (approximately every 8MB)
                    if chunk_count % 1000 == 0 and total_size > 0:
                        progress = (downloaded / total_size) * 100
                        logger.info(
                            f"📈 Progress for {filename}: {progress:.1f}% ({downloaded:,}/{total_size:,} bytes)"
                        )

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
        elapsed_time = time.time() - start_time
        speed_mbps = (
            (downloaded / (1024 * 1024)) / elapsed_time if elapsed_time > 0 else 0
        )

        logger.info(f"🎉 Download completed successfully: {filename}")
        logger.info(
            f"📊 Final stats - Size: {downloaded:,} bytes, Time: {elapsed_time:.2f}s, Speed: {speed_mbps:.2f} MB/s"
        )

        socketio.emit(
            "download_complete",
            {"filename": filename, "size": downloaded},
            room=session_id,
        )

        if filename in active_downloads:
            del active_downloads[filename]
            logger.info(f"✨ Removed {filename} from active downloads")

    except requests.exceptions.RequestException as e:
        logger.error(f"🌐 Network error downloading {filename}: {str(e)}")
        # Clean up partial file on error
        file_path = DOWNLOADS_DIR / filename
        if file_path.exists():
            file_path.unlink()
            logger.info(f"🗑️  Cleaned up partial file after error: {filename}")

        socketio.emit(
            "download_error",
            {"filename": filename, "error": f"Network error: {str(e)}"},
            room=session_id,
        )

        if filename in active_downloads:
            del active_downloads[filename]

    except Exception as e:
        logger.error(f"💥 Unexpected error downloading {filename}: {str(e)}")
        # Clean up partial file on error
        file_path = DOWNLOADS_DIR / filename
        if file_path.exists():
            file_path.unlink()
            logger.info(f"🗑️  Cleaned up partial file after error: {filename}")

        socketio.emit(
            "download_error", {"filename": filename, "error": str(e)}, room=session_id
        )

        if filename in active_downloads:
            del active_downloads[filename]


@app.route("/")
def index():
    logger.info(f"🏠 Home page accessed from {request.remote_addr}")
    return render_template("index.html")


@app.route("/files")
def list_files():
    """Get list of downloaded files"""
    logger.info(f"📋 File list requested from {request.remote_addr}")

    files = []
    try:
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
        logger.info(f"📊 Returning {len(files)} files in list")
    except Exception as e:
        logger.error(f"💥 Error listing files: {str(e)}")
        return jsonify({"error": "Failed to list files"}), 500

    return jsonify(files)


@app.route("/download/<filename>")
def download_file_route(filename):
    """Download file from server"""
    logger.info(f"📤 File download requested: {filename} from {request.remote_addr}")

    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        file_size = file_path.stat().st_size
        logger.info(f"✅ Serving file: {filename} ({file_size:,} bytes)")
        return send_file(file_path, as_attachment=True)
    else:
        logger.warning(f"❌ File not found for download: {filename}")
        return "File not found", 404


@app.route("/stream/<filename>")
def stream_file(filename):
    """Stream file for viewing"""
    logger.info(f"🎬 File stream requested: {filename} from {request.remote_addr}")

    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        file_size = file_path.stat().st_size
        logger.info(f"✅ Streaming file: {filename} ({file_size:,} bytes)")
        return send_file(file_path)
    else:
        logger.warning(f"❌ File not found for streaming: {filename}")
        return "File not found", 404


@app.route("/delete/<filename>", methods=["DELETE"])
def delete_file(filename):
    """Delete file from server"""
    logger.info(f"🗑️  File deletion requested: {filename} from {request.remote_addr}")

    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        try:
            file_size = file_path.stat().st_size
            file_path.unlink()
            logger.info(
                f"✅ File deleted successfully: {filename} ({file_size:,} bytes freed)"
            )
            return jsonify({"success": True})
        except Exception as e:
            logger.error(f"💥 Error deleting file {filename}: {str(e)}")
            return jsonify({"success": False, "error": "Failed to delete file"}), 500
    else:
        logger.warning(f"❌ File not found for deletion: {filename}")
        return jsonify({"success": False, "error": "File not found"}), 404


@socketio.on("connect")
def handle_connect():
    client_ip = request.environ.get("HTTP_X_REAL_IP", request.remote_addr)
    logger.info(f"🔌 Client connected: {request.sid} from {client_ip}")
    logger.info(f"📊 Active downloads: {len(active_downloads)}")


@socketio.on("download_url")
def handle_download(data):
    url = data.get("url", "").strip()
    custom_filename = data.get("filename", "").strip()
    client_ip = request.environ.get("HTTP_X_REAL_IP", request.remote_addr)

    logger.info(f"📥 Download request from {request.sid} ({client_ip}): {url}")

    if not url:
        logger.warning(f"⚠️  Empty URL provided by {request.sid}")
        emit("download_error", {"error": "URL is required"})
        return

    if custom_filename:
        filename = sanitize_filename(custom_filename)
        logger.info(f"📝 Using custom filename: {filename}")
    else:
        filename = get_filename_from_url(url)

    # Check if file already exists
    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        logger.warning(f"⚠️  File already exists: {filename}")
        emit("download_error", {"error": f"File {filename} already exists"})
        return

    # Check if download is already in progress
    if filename in active_downloads:
        logger.warning(f"⚠️  Download already in progress: {filename}")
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

    logger.info(f"🎯 Starting download thread for: {filename}")
    logger.info(f"📊 Active downloads count: {len(active_downloads)}")

    # Start download in background thread
    thread = threading.Thread(target=download_file, args=(url, filename, request.sid))
    thread.daemon = True
    thread.start()

    emit("download_started", {"filename": filename})


@socketio.on("cancel_download")
def handle_cancel_download(data):
    filename = data.get("filename")
    client_ip = request.environ.get("HTTP_X_REAL_IP", request.remote_addr)

    logger.info(
        f"🛑 Cancel download request from {request.sid} ({client_ip}): {filename}"
    )

    if not filename:
        logger.warning(f"⚠️  No filename provided for cancellation by {request.sid}")
        emit("download_error", {"error": "Filename is required"})
        return

    if filename in active_downloads:
        # Remove from active downloads to signal cancellation
        del active_downloads[filename]
        logger.info(f"✅ Download cancelled successfully: {filename}")
        logger.info(f"📊 Remaining active downloads: {len(active_downloads)}")
        emit("download_cancelled", {"filename": filename})
    else:
        logger.warning(f"⚠️  Attempted to cancel non-existent download: {filename}")
        emit("download_error", {"error": "Download not found or already completed"})


@socketio.on("disconnect")
def handle_disconnect():
    """Clean up downloads when client disconnects"""
    client_ip = request.environ.get("HTTP_X_REAL_IP", request.remote_addr)
    logger.info(f"🔌 Client disconnected: {request.sid} from {client_ip}")

    # Cancel any active downloads from this session
    to_remove = []
    for filename, info in active_downloads.items():
        if info["session_id"] == request.sid:
            to_remove.append(filename)

    if to_remove:
        logger.info(
            f"🧹 Cleaning up {len(to_remove)} downloads from disconnected client"
        )
        for filename in to_remove:
            logger.info(f"❌ Cancelling download due to disconnect: {filename}")
            del active_downloads[filename]

    logger.info(f"📊 Remaining active downloads: {len(active_downloads)}")


if __name__ == "__main__":
    logger.info("🚀 Starting Flask-SocketIO server...")
    logger.info("🌐 Server will be available at http://0.0.0.0:8000")
    logger.info("📁 Downloads will be saved to: " + str(DOWNLOADS_DIR.absolute()))

    try:
        socketio.run(app, host="0.0.0.0", port=8000)
    except KeyboardInterrupt:
        logger.info("⏹️  Server shutdown requested by user")
    except Exception as e:
        logger.error(f"💥 Server error: {str(e)}")
    finally:
        logger.info("👋 Server shutting down...")

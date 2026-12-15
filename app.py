"""Run Subtitle Workbench's local Flask dashboard."""
import argparse
from contextlib import contextmanager
import hmac
from io import BytesIO
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import webbrowser

from flask import Flask, Response, abort, jsonify, render_template, request, send_file
from werkzeug.exceptions import HTTPException
from werkzeug.serving import make_server

from jobs import APP_DIR, Jobs, source_signature
from model_setup import ModelDownload
from workflow import redact


@contextmanager
def data_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "worker.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit("Subtitle Workbench is already using this data directory.") from exc
        yield


def json_object():
    if not request.content_length:
        return {}
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400, "Expected a JSON object.")
    return data


def run_hidden_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def create_app(server):
    web_dir = APP_DIR / "web"
    app = Flask(__name__, static_folder=str(web_dir / "assets"), template_folder=str(web_dir))
    app.config["MAX_CONTENT_LENGTH"] = 128000
    jobs = server.jobs
    transfer = server.model_download
    picker_lock = threading.Lock()

    @app.before_request
    def check_origin():
        if request.host != server.host_header:
            abort(403, "Open the dashboard from its local address.")
        origin = request.headers.get("Origin")
        if origin and origin != server.url:
            abort(403, "Request must come from the local app.")
        if request.method == "POST" and not hmac.compare_digest(request.headers.get("X-Workbench-Token", ""), server.token):
            abort(403, "Reload the dashboard before submitting changes.")

    @app.after_request
    def protect_response(response):
        response.headers.update({
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'",
        })
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error=error.description), error.code

    @app.errorhandler(KeyError)
    @app.errorhandler(FileNotFoundError)
    def missing_resource(error):
        return jsonify(error="Job or output not found."), 404

    @app.errorhandler(OSError)
    @app.errorhandler(ValueError)
    @app.errorhandler(subprocess.TimeoutExpired)
    def bad_request(error):
        return jsonify(error=redact(error)), 400

    @app.get("/")
    def index():
        return render_template("index.html", token=server.token)

    @app.get("/api/system")
    def system():
        return jsonify(jobs.system())

    @app.get("/api/model")
    def model():
        return jsonify(transfer.status())

    @app.post("/api/model")
    def setup_model():
        source = json_object().get("path")
        if source:
            transfer.install_local(Path(str(source)))
        else:
            transfer.start()
        return jsonify(transfer.status()), 202

    @app.post("/api/pick")
    def pick():
        kind = "model" if json_object().get("kind") == "model" else "media"
        if getattr(sys, "frozen", False):
            command = [str(Path(sys.executable).with_name("SubtitleWorkbenchWorker.exe")), "--pick", kind]
        else:
            command = [sys.executable, str(APP_DIR / "desktop.py"), kind]
        with picker_lock:
            result = subprocess.run(
                command, capture_output=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONUTF8": "1"}, timeout=300, **run_hidden_options(),
            )
        if result.returncode:
            abort(400, "The native file picker is unavailable. Paste the local file path.")
        return jsonify(path=result.stdout.strip())

    @app.get("/api/jobs")
    def job_list():
        return jsonify(jobs.list())

    @app.post("/api/jobs")
    def create_job():
        return jsonify(jobs.create(json_object())), 201

    @app.get("/api/jobs/<job_id>")
    def job_view(job_id):
        with jobs.lock:
            return jsonify(jobs.view(jobs.get(job_id)))

    @app.post("/api/jobs/<job_id>/pause")
    def pause(job_id):
        return jsonify(jobs.pause(job_id))

    @app.post("/api/jobs/<job_id>/resume")
    def resume(job_id):
        return jsonify(jobs.resume(job_id, json_object()))

    @app.get("/api/usage")
    def usage():
        response = jsonify(jobs.usage())
        response.headers.set("Content-Disposition", "attachment", filename="subtitle-usage-total.json")
        return response

    @app.get("/api/jobs/<job_id>/report")
    def report(job_id):
        with jobs.lock:
            response = jsonify(jobs.report(jobs.get(job_id)))
        response.headers.set("Content-Disposition", "attachment", filename="subtitle-job-report.json")
        return response

    @app.get("/api/jobs/<job_id>/alignment")
    @app.get("/api/jobs/<job_id>/source")
    @app.get("/api/jobs/<job_id>/translated")
    def download(job_id):
        kind = request.path.rsplit("/", 1)[1]
        with jobs.lock:
            job = jobs.get(job_id)
            if kind == "alignment":
                name, content_type = "alignment.json", "application/json"
            else:
                name = job["outputs"].get(kind)
                content_type = "text/plain; charset=utf-8"
                if not name:
                    abort(404, "Output does not exist yet.")
            contents = (jobs.path(job) / name).read_bytes()
        return send_file(BytesIO(contents), as_attachment=True, download_name=name, mimetype=content_type)

    @app.get("/api/jobs/<job_id>/cue/<int:number>")
    def cue(job_id, number):
        return jsonify(jobs.cue(job_id, number))

    @app.post("/api/jobs/<job_id>/cue/<int:number>")
    def revise(job_id, number):
        return jsonify(jobs.revise(job_id, number, json_object().get("text")))

    @app.get("/api/jobs/<job_id>/cue/<int:number>/frame/<any(before,during,after):slot>")
    def frame(job_id, number, slot):
        cue = jobs.cue(job_id, number)
        with jobs.lock:
            job = jobs.get(job_id)
            video = Path(job["video"])
            if source_signature(video) != job["signature"]:
                abort(400, "The source file changed. Start a new job to review it.")
        timestamp = f"{cue['frames'][slot] / 1000:.3f}"
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", timestamp, "-i", str(video), "-map", "0:v:0",
             "-frames:v", "1", "-vf", "scale='min(960,iw)':-2", "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "-"],
            capture_output=True, timeout=12, **run_hidden_options(),
        )
        if not result.stdout or result.returncode:
            abort(404, "No video frame is available here.")
        return Response(result.stdout, mimetype="image/jpeg")

    return app


class Server:
    def __init__(self, address, jobs):
        self.jobs = jobs
        self.token = secrets.token_urlsafe(32)
        self.model_download = ModelDownload(jobs.root)
        try:
            self.http = make_server(*address, create_app(self), threaded=True)
        except SystemExit as exc:
            raise OSError(f"Could not open the dashboard on {address[0]}:{address[1]}. Close the other instance or choose another port.") from exc
        self.host_header = f"127.0.0.1:{self.http.server_port}"
        self.url = f"http://{self.host_header}"

    def serve_forever(self):
        self.http.serve_forever()

    def shutdown(self):
        self.http.shutdown()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    installed = bool(getattr(sys, "frozen", False))
    default_data = APP_DIR / ".workbench"
    if installed:
        default_data = Path(os.environ["LOCALAPPDATA"]) / "SubtitleWorkbench" / "data"
        binaries = APP_DIR / ".runtime" / "ffmpeg"
        os.environ["PATH"] = str(binaries) + os.pathsep + os.environ.get("PATH", "")
    parser.add_argument("--data", type=Path, default=Path(os.environ.get("SUBTITLE_WORKBENCH_DATA", default_data)))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    with data_lock(args.data), Server(("127.0.0.1", args.port), Jobs(args.data)) as server:
        if installed and not args.no_browser:
            from desktop import show
            show(server)
            return
        print(f"Subtitle Workbench is running at {server.url}", flush=True)
        if not args.no_browser:
            threading.Thread(target=webbrowser.open, args=(server.url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.jobs.stop()
            server.model_download.stop()


if __name__ == "__main__":
    main()

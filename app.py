"""Run with Python 3.11+ to open the local Subtitle Workbench dashboard."""

import argparse
import hmac
import json
import os
import secrets
import subprocess
import sys
import threading
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

from jobs import APP_DIR, Jobs, source_signature
from workflow import redact


PICK_FILE = """
import tkinter as tk
from tkinter import filedialog
r = tk.Tk()
r.withdraw()
r.attributes('-topmost', True)
p = filedialog.askopenfilename(parent=r, title='Choose a video or audio file',
    filetypes=[('Video and audio', '*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.ts *.wav *.mp3 *.flac *.m4a'), ('All files', '*.*')])
r.destroy()
print(p)
"""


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


class Server(ThreadingHTTPServer):
    def __init__(self, address, jobs):
        super().__init__(address, Handler)
        self.jobs = jobs
        self.token = secrets.token_urlsafe(32)
        self.host_header = f"127.0.0.1:{self.server_port}"
        self.url = f"http://{self.host_header}"
        self.picker_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        if args and len(args) > 1 and str(args[1]) not in {"200", "204", "304"}:
            super().log_message(format, *args)

    def _send(self, body, content_type, status=200, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
        if filename:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename, safe='')}")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, value, status=200, filename=None):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._send(body, "application/json; charset=utf-8", status, filename)

    def _access(self, mutation=False):
        if self.headers.get("Host") != self.server.host_header:
            self._json({"error": "Open the dashboard from its local address."}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin and origin != self.server.url:
            self._json({"error": "Request must come from the local app."}, 403)
            return False
        if mutation and not hmac.compare_digest(self.headers.get("X-Workbench-Token", ""), self.server.token):
            self._json({"error": "Reload the dashboard before submitting changes."}, 403)
            return False
        return True

    def _cue_frame(self, jobs, job_id, cue, slot):
        if slot not in cue["frames"]:
            return self._json({"error": "Unknown frame."}, 404)
        with jobs.lock:
            job = jobs.get(job_id)
            video = Path(job["video"])
            if source_signature(video) != job["signature"]:
                raise ValueError("The source file changed. Start a new job to review it.")
        timecode = f"{cue['frames'][slot] / 1000:.3f}"
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", timecode, "-i", str(video), "-map", "0:v:0",
             "-frames:v", "1", "-vf", "scale='min(960,iw)':-2", "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "-"],
            capture_output=True, timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if not result.stdout or result.returncode:
            return self._json({"error": "No video frame is available here."}, 404)
        self._send(result.stdout, "image/jpeg")

    def do_GET(self):
        if not self._access():
            return
        path = urlsplit(self.path).path
        jobs = self.server.jobs
        try:
            if path == "/":
                html = (APP_DIR / "index.html").read_text(encoding="utf-8").replace("__WORKBENCH_TOKEN__", self.server.token)
                self._send(html.encode("utf-8"), "text/html; charset=utf-8")
            elif path in {"/ui.js", "/style.css"}:
                kind = "text/javascript" if path.endswith(".js") else "text/css"
                self._send((APP_DIR / path[1:]).read_bytes(), kind + "; charset=utf-8")
            elif path == "/api/system":
                self._json(jobs.system())
            elif path == "/api/jobs":
                self._json(jobs.list())
            elif path == "/api/usage":
                self._json(jobs.usage(), filename="subtitle-usage-total.json")
            elif path.startswith("/api/jobs/"):
                parts = path.strip("/").split("/")
                if len(parts) in {5, 7} and parts[3] == "cue":
                    if len(parts) == 7 and parts[5] != "frame":
                        return self._json({"error": "Unknown cue resource."}, 404)
                    cue = jobs.cue(parts[2], int(parts[4]))
                    if len(parts) == 5:
                        return self._json(cue)
                    return self._cue_frame(jobs, parts[2], cue, parts[6])
                with jobs.lock:
                    job = jobs.get(parts[2])
                    if len(parts) == 3:
                        return self._json(jobs.view(job))
                    if len(parts) == 4 and parts[3] == "report":
                        return self._json(jobs.report(job), filename="subtitle-job-report.json")
                    if len(parts) == 4 and parts[3] in job["outputs"]:
                        name = job["outputs"][parts[3]]
                        return self._send((jobs.path(job) / name).read_bytes(), "text/plain; charset=utf-8", filename=name)
                    if len(parts) == 4 and parts[3] == "alignment" and job["alignment"] is not None:
                        return self._send((jobs.path(job) / "alignment.json").read_bytes(), "application/json", filename="subtitle-alignment.json")
                self._json({"error": "Output does not exist yet."}, 404)
            else:
                self._json({"error": "Page not found."}, 404)
        except (KeyError, IndexError, FileNotFoundError):
            self._json({"error": "Job or output not found."}, 404)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self._json({"error": redact(exc)}, 400)

    def do_POST(self):
        if not self._access(mutation=True):
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 128000:
                return self._json({"error": "Request is too large."}, 413)
            body = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object.")
            jobs = self.server.jobs
            path = urlsplit(self.path).path
            if path == "/api/jobs":
                return self._json(jobs.create(body), 201)
            if path == "/api/pick":
                with self.server.picker_lock:
                    result = subprocess.run(
                        [sys.executable, "-c", PICK_FILE], capture_output=True, encoding="utf-8", errors="replace",
                        env={**os.environ, "PYTHONUTF8": "1"}, timeout=300,
                    )
                if result.returncode:
                    raise ValueError("The native file picker is unavailable. Paste the local file path.")
                return self._json({"path": result.stdout.strip()})
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[:2] == ["api", "jobs"] and parts[3] == "cue":
                return self._json(jobs.revise(parts[2], int(parts[4]), body.get("text")))
            if len(parts) == 4 and parts[:2] == ["api", "jobs"]:
                if parts[3] == "pause":
                    return self._json(jobs.pause(parts[2]))
                if parts[3] == "resume":
                    return self._json(jobs.resume(parts[2], body))
            self._json({"error": "Action not found."}, 404)
        except KeyError:
            self._json({"error": "Job does not exist."}, 404)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self._json({"error": redact(exc)}, 400)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", type=Path, default=Path(os.environ.get("SUBTITLE_WORKBENCH_DATA", APP_DIR / ".workbench")))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    with data_lock(args.data), Server(("127.0.0.1", args.port), Jobs(args.data)) as server:
        print(f"Subtitle Workbench is running at {server.url}", flush=True)
        if not args.no_browser:
            threading.Thread(target=webbrowser.open, args=(server.url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.jobs.stop()


if __name__ == "__main__":
    main()

"""Background downloader and verifier for the official whisper.cpp model."""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import socket
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


MODEL_FILENAME = "ggml-large-v3-turbo.bin"
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin"
MODEL_SIZE = 1624555275
MODEL_SHA256 = "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69"

_CHUNK_SIZE = 256 * 1024
_REQUEST_TIMEOUT = 30
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


def _sha256_file(path: Path, stop_event: threading.Event | None = None) -> str | None:
    """Return the hex SHA-256 digest of ``path``, or ``None`` if stopped early."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            if stop_event is not None and stop_event.is_set():
                return None
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _abort_response(response: Any) -> None:
    """Unblock an active HTTP response stream during cancellation."""
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        return
    try:
        response.close()
    except Exception:
        pass


def _parse_content_range(header: str) -> tuple[int, int, int | None] | None:
    """Parse an HTTP ``Content-Range`` header into ``(start, end, total)``."""
    match = _CONTENT_RANGE_RE.fullmatch(header.strip())
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total_raw = match.group(3)
    total = None if total_raw == "*" else int(total_raw)
    if end < start:
        return None
    return start, end, total


class ModelDownload:
    """Manage downloading, resuming, and verifying ``ggml-large-v3-turbo.bin``."""

    def __init__(
        self,
        data: Path | str,
        *,
        url: str | None = None,
        expected_size: int | None = None,
        expected_sha256: str | None = None,
    ) -> None:
        self.data = Path(data)
        self._url_override = url
        self._size_override = expected_size
        self._sha256_override = expected_sha256

        self._models_dir = self.data / "models"
        self._path = self._models_dir / MODEL_FILENAME
        self._part_path = self._models_dir / f"{MODEL_FILENAME}.part"

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_response: Any = None

        self._state = "idle"
        self._received_bytes = 0
        self._error: str | None = None
        self._verified_cache: tuple[tuple[int, int, str], bool] | None = None

    @property
    def path(self) -> Path:
        """Destination path for the verified model file."""
        return self._path

    def _expected_url(self) -> str:
        return MODEL_URL if self._url_override is None else self._url_override

    def _expected_size(self) -> int:
        return MODEL_SIZE if self._size_override is None else self._size_override

    def _expected_sha256(self) -> str:
        value = MODEL_SHA256 if self._sha256_override is None else self._sha256_override
        return value.lower()

    def _is_valid_file(self, path: Path, stop_event: threading.Event | None = None) -> bool:
        expected_size = self._expected_size()
        expected_sha = self._expected_sha256()
        try:
            stat = path.stat()
        except OSError:
            if path == self._path:
                self._verified_cache = None
            return False
        if not path.is_file() or stat.st_size != expected_size:
            if path == self._path:
                self._verified_cache = None
            return False

        sig = (stat.st_size, stat.st_mtime_ns, expected_sha)
        if path == self._path and expected_size >= 1_000_000 and self._verified_cache is not None:
            cached_sig, cached_valid = self._verified_cache
            if cached_sig == sig:
                return cached_valid

        digest = _sha256_file(path, stop_event=stop_event)
        if digest is None:
            return False
        valid = digest == expected_sha
        if path == self._path and expected_size >= 1_000_000:
            self._verified_cache = (sig, valid)
        return valid

    def _record_verified_target(self) -> None:
        try:
            stat = self._path.stat()
        except OSError:
            self._verified_cache = None
            return
        self._verified_cache = ((stat.st_size, stat.st_mtime_ns, self._expected_sha256()), True)

    def _part_bytes(self) -> int:
        expected_size = self._expected_size()
        try:
            size = self._part_path.stat().st_size
        except OSError:
            return 0
        if size < 0 or size > expected_size:
            return 0
        return size

    def status(self) -> dict[str, Any]:
        """Return current model setup state, byte progress, and error."""
        with self._lock:
            total = self._expected_size()
            if self._thread is not None and self._thread.is_alive():
                return {
                    "state": "downloading",
                    "received_bytes": self._received_bytes,
                    "total_bytes": total,
                    "error": None,
                }
            if self._is_valid_file(self._path):
                return {
                    "state": "ready",
                    "received_bytes": total,
                    "total_bytes": total,
                    "error": None,
                }
            if self._state == "failed":
                return {
                    "state": "failed",
                    "received_bytes": self._part_bytes(),
                    "total_bytes": total,
                    "error": self._error,
                }
            return {
                "state": "missing",
                "received_bytes": self._part_bytes(),
                "total_bytes": total,
                "error": None,
            }

    def start(self) -> None:
        """Idempotently start a background daemon thread to download the model."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._is_valid_file(self._path):
                self._state = "idle"
                self._error = None
                self._received_bytes = self._expected_size()
                return

            self._stop_event.clear()
            self._error = None
            self._state = "downloading"
            self._received_bytes = self._part_bytes()
            thread = threading.Thread(
                target=self._download_worker,
                daemon=True,
                name="whisper-model-download",
            )
            self._thread = thread
            thread.start()

    def install_local(self, source: Path | str) -> None:
        """Copy and verify a pre-downloaded official model in a background thread."""
        source_path = Path(source)
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._is_valid_file(self._path):
                self._state = "idle"
                self._error = None
                self._received_bytes = self._expected_size()
                return

            self._stop_event.clear()
            self._error = None
            self._state = "downloading"
            self._received_bytes = 0
            thread = threading.Thread(
                target=self._install_local_worker,
                args=(source_path,),
                daemon=True,
                name="whisper-model-install-local",
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        """Cancel an active download or local copy while retaining partial data."""
        with self._lock:
            self._stop_event.set()
            thread = self._thread
            response = self._active_response
        if response is not None:
            _abort_response(response)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)

    def _finish_stopped(self) -> None:
        with self._lock:
            self._active_response = None
            self._state = "idle"
            self._error = None
            self._received_bytes = self._part_bytes()
            if self._thread is threading.current_thread():
                self._thread = None

    def _finish_ready(self) -> None:
        with self._lock:
            self._active_response = None
            self._record_verified_target()
            self._state = "idle"
            self._error = None
            self._received_bytes = self._expected_size()
            if self._thread is threading.current_thread():
                self._thread = None

    def _finish_failed(self, message: str) -> None:
        with self._lock:
            self._active_response = None
            self._state = "failed"
            self._error = message
            self._received_bytes = self._part_bytes()
            if self._thread is threading.current_thread():
                self._thread = None

    def _unlink_part(self) -> None:
        try:
            self._part_path.unlink()
        except FileNotFoundError:
            pass

    def _open_request(self, offset: int) -> Any:
        headers = {"User-Agent": "video-sub-generator"}
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
        request = urllib.request.Request(self._expected_url(), headers=headers)
        return urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT)

    def _stream_to_part(self, response: Any, offset: int, append: bool) -> int:
        expected_size = self._expected_size()
        written = offset if append else 0
        mode = "r+b" if append else "wb"
        read_chunk = getattr(response, "read1", response.read)
        with self._part_path.open(mode) as handle:
            if append:
                handle.seek(offset)
                handle.truncate(offset)
            while True:
                if self._stop_event.is_set():
                    handle.flush()
                    return written
                chunk = read_chunk(_CHUNK_SIZE)
                if not chunk:
                    break
                if written + len(chunk) > expected_size:
                    raise ValueError(
                        f"Downloaded data exceeded expected size of {expected_size} bytes."
                    )
                handle.write(chunk)
                written += len(chunk)
                with self._lock:
                    self._received_bytes = written
            handle.flush()
        return written

    def _download_worker(self) -> None:
        expected_size = self._expected_size()
        expected_sha = self._expected_sha256()
        try:
            self._models_dir.mkdir(parents=True, exist_ok=True)
            if self._is_valid_file(self._path, stop_event=self._stop_event):
                if self._stop_event.is_set():
                    self._finish_stopped()
                else:
                    self._finish_ready()
                return

            offset = 0
            if self._part_path.exists():
                part_size = self._part_path.stat().st_size
                if part_size == expected_size:
                    if self._is_valid_file(self._part_path, stop_event=self._stop_event):
                        os.replace(self._part_path, self._path)
                        self._finish_ready()
                        return
                    if self._stop_event.is_set():
                        self._finish_stopped()
                        return
                    self._unlink_part()
                    offset = 0
                elif part_size > expected_size or part_size < 0:
                    self._unlink_part()
                    offset = 0
                else:
                    offset = part_size

            with self._lock:
                self._received_bytes = offset

            if self._stop_event.is_set():
                self._finish_stopped()
                return

            response = None
            retried_from_zero = False
            while True:
                try:
                    response = self._open_request(offset)
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code == 416 and offset > 0 and not retried_from_zero:
                        exc.close()
                        self._unlink_part()
                        offset = 0
                        retried_from_zero = True
                        with self._lock:
                            self._received_bytes = 0
                        continue
                    reason = exc.reason or "HTTP error"
                    exc.close()
                    self._finish_failed(f"Model download failed: HTTP {exc.code} {reason}.")
                    return

            with self._lock:
                self._active_response = response

            try:
                status_code = getattr(response, "status", None)
                if status_code is None:
                    status_code = response.getcode()
                headers = response.headers

                append = False
                if offset > 0 and status_code == 206:
                    content_range = headers.get("Content-Range")
                    if content_range:
                        parsed = _parse_content_range(content_range)
                        if parsed is None:
                            raise ValueError(f"Invalid Content-Range header: {content_range}")
                        range_start, _, range_total = parsed
                        if range_start != offset:
                            raise ValueError(
                                f"Server resumed at byte {range_start}, expected {offset}."
                            )
                        if range_total is not None and range_total != expected_size:
                            raise ValueError(
                                f"Remote model size mismatch: expected {expected_size} bytes, got {range_total}."
                            )
                    content_length = headers.get("Content-Length")
                    if content_length is not None and int(content_length) != expected_size - offset:
                        raise ValueError(
                            f"Unexpected Content-Length {content_length} for resume from {offset}."
                        )
                    append = True
                elif status_code in (200, None):
                    content_length = headers.get("Content-Length")
                    if content_length is not None and int(content_length) != expected_size:
                        raise ValueError(
                            f"Remote model size mismatch: expected {expected_size} bytes, got {content_length}."
                        )
                    offset = 0
                    with self._lock:
                        self._received_bytes = 0
                    append = False
                else:
                    raise ValueError(f"Unexpected HTTP status {status_code} while downloading model.")

                written = self._stream_to_part(response, offset, append)
            finally:
                with self._lock:
                    self._active_response = None
                try:
                    response.close()
                except Exception:
                    pass

            if self._stop_event.is_set():
                self._finish_stopped()
                return

            if written != expected_size:
                self._finish_failed(
                    f"Download ended early after {written} of {expected_size} bytes."
                )
                return

            actual_size = self._part_path.stat().st_size
            if actual_size != expected_size:
                self._unlink_part()
                self._finish_failed(
                    f"Downloaded file size mismatch: expected {expected_size} bytes, got {actual_size}."
                )
                return

            digest = _sha256_file(self._part_path, stop_event=self._stop_event)
            if digest is None:
                self._finish_stopped()
                return
            if digest != expected_sha:
                self._unlink_part()
                self._finish_failed(
                    f"Downloaded file SHA-256 mismatch: expected {expected_sha}, got {digest}."
                )
                return

            os.replace(self._part_path, self._path)
            self._finish_ready()
        except Exception as exc:
            if self._stop_event.is_set():
                self._finish_stopped()
                return
            if isinstance(exc, ValueError) and "exceeded expected size" in str(exc):
                self._unlink_part()
            self._finish_failed(self._format_error(exc))

    def _install_local_worker(self, source_path: Path) -> None:
        expected_size = self._expected_size()
        expected_sha = self._expected_sha256()
        try:
            self._models_dir.mkdir(parents=True, exist_ok=True)
            if self._is_valid_file(self._path, stop_event=self._stop_event):
                if self._stop_event.is_set():
                    self._finish_stopped()
                else:
                    self._finish_ready()
                return

            if not source_path.is_file():
                self._finish_failed(f"Local model file not found: {source_path}")
                return
            if source_path.resolve() == self._part_path.resolve():
                self._finish_failed("Local model source cannot be the temporary .part file.")
                return

            source_size = source_path.stat().st_size
            if source_size != expected_size:
                self._finish_failed(
                    f"Local model size mismatch: expected {expected_size} bytes, got {source_size}."
                )
                return

            digest = hashlib.sha256()
            copied = 0
            with source_path.open("rb") as src, self._part_path.open("wb") as dst:
                while True:
                    if self._stop_event.is_set():
                        dst.flush()
                        self._finish_stopped()
                        return
                    chunk = src.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    if copied + len(chunk) > expected_size:
                        raise ValueError(
                            f"Local model exceeded expected size of {expected_size} bytes."
                        )
                    dst.write(chunk)
                    digest.update(chunk)
                    copied += len(chunk)
                    with self._lock:
                        self._received_bytes = copied
                dst.flush()

            if copied != expected_size:
                self._unlink_part()
                self._finish_failed(
                    f"Local model copy incomplete: copied {copied} of {expected_size} bytes."
                )
                return

            actual_hash = digest.hexdigest()
            if actual_hash != expected_sha:
                self._unlink_part()
                self._finish_failed(
                    f"Local model SHA-256 mismatch: expected {expected_sha}, got {actual_hash}."
                )
                return

            os.replace(self._part_path, self._path)
            self._finish_ready()
        except Exception as exc:
            if self._stop_event.is_set():
                self._finish_stopped()
                return
            self._unlink_part()
            self._finish_failed(self._format_error(exc))

    @staticmethod
    def _format_error(exc: Exception) -> str:
        if isinstance(exc, urllib.error.URLError):
            return f"Model download network error: {exc.reason}"
        if isinstance(exc, (http.client.HTTPException, TimeoutError, OSError)):
            return f"Model download error: {exc}"
        return str(exc) or exc.__class__.__name__

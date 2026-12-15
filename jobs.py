"""Local queue, job lifecycle, and exports."""

import copy
import json
import os
import queue
import re
import shutil
import statistics
import subprocess
import threading
import time
import uuid
from functools import partial
from pathlib import Path

import media
import providers
from workflow import (
    CHUNK_SIZE,
    Paused,
    batch_prompt,
    compare_burned,
    copy_beside_video,
    glossary_for,
    name_warnings,
    normalize_cues,
    read_json,
    redact,
    run_command,
    save_json,
    srt_text,
    usage_summary,
    validate_translation,
    write_text,
)

APP_DIR = Path(__file__).resolve().parent
WORKSPACE = APP_DIR.parent
PROVIDERS = ("claude", "codex", "opencode", "custom")
JOB_ID = re.compile(r"[0-9a-f]{12}")
LANG = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})?")


def discover_config(data):
    defaults = {
        "whisper": str(APP_DIR / ".runtime" / "whisper" / ("whisper-cli.exe" if os.name == "nt" else "whisper-cli")),
        "whisper_model": str(APP_DIR / ".runtime" / "models" / "ggml-large-v3-turbo.bin"),
        "custom_command": [],
    }
    executable = "whisper-cli.exe" if os.name == "nt" else "whisper-cli"
    if not Path(defaults["whisper"]).is_file():
        defaults["whisper"] = shutil.which("whisper-cli") or str(WORKSPACE / "whisper.cpp" / "build" / "bin" / executable)
    if not Path(defaults["whisper_model"]).is_file():
        profile_model = data / "models" / "ggml-large-v3-turbo.bin"
        workspace_model = WORKSPACE / "models" / "ggml-large-v3-turbo.bin"
        defaults["whisper_model"] = str(workspace_model if workspace_model.is_file() else profile_model)
    path = data / "config.json"
    if path.exists():
        values = read_json(path)
        for key in defaults:
            if key in values:
                defaults[key] = values[key]
    return defaults


def source_signature(path):
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]


def choices(data, options):
    for name in ("provider", "fallback"):
        value = data.get(name, options.get(name) or "")
        if value and value not in PROVIDERS:
            raise ValueError(f"Unknown translation CLI: {value}")
        options[name] = value
    if options["provider"] and options["provider"] == options["fallback"]:
        raise ValueError("Choose a different fallback CLI.")
    for name in ("model", "fallback_model"):
        value = str(data.get(name, options.get(name) or "")).strip()
        if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+@#-]{0,127}", value):
            raise ValueError(f"Enter a model ID, such as provider/model, for {name.replace('_', ' ')}.")
        options[name] = value
    return options


class Jobs:
    def __init__(self, data):
        self.root = data.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.directory = self.root / "jobs"
        self.directory.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.pending = queue.Queue()
        self.jobs = {}
        self.active = {}
        self.stopping = threading.Event()
        for path in self.directory.glob("*/job.json"):
            if not JOB_ID.fullmatch(path.parent.name):
                continue
            job = read_json(path)
            if job["status"] in {"queued", "running", "pausing"}:
                job.update(status="paused", error="App closed before this job finished. Resume to continue.", started=None)
                save_json(path, job)
            self.jobs[job["id"]] = job
        threading.Thread(target=self._worker, daemon=True, name="subtitle-worker").start()

    def system(self):
        config = discover_config(self.root)
        return {
            "whisper": str(config["whisper"]),
            "whisper_model": str(config["whisper_model"]),
            "whisper_ready": bool(shutil.which(config["whisper"]) or Path(config["whisper"]).is_file()),
            "model_ready": Path(config["whisper_model"]).is_file(),
            "ffmpeg_ready": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
            "providers": {**{provider: bool(shutil.which(provider)) for provider in PROVIDERS[:-1]}, "custom": bool(config["custom_command"])},
            "data": str(self.root),
        }

    def path(self, job):
        return self.directory / job["id"]

    def _persist(self, job):
        save_json(self.path(job) / "job.json", job)

    def _update(self, job, **changes):
        with self.lock:
            job.update(**changes, updated=time.time())
            self._persist(job)

    def _log(self, job, message):
        with self.lock:
            logs = [*job["log"][-99:], {"time": time.time(), "text": redact(message)[:500]}]
            self._update(job, log=logs)

    def create(self, data):
        raw_path = str(data.get("video", "")).strip().strip('"')
        if not raw_path:
            raise ValueError("Choose a video or audio file.")
        video = Path(raw_path).expanduser().resolve()
        if not video.is_file():
            raise ValueError("The video path does not point to a local file.")
        source = str(data.get("source") or "auto").lower()
        target = str(data.get("target") or "").lower()
        if (source != "auto" and not LANG.fullmatch(source)) or (target and not LANG.fullmatch(target)):
            raise ValueError("Use a language code such as tr, en, or pt-br.")
        options = choices(data, {})
        if target and not options["provider"]:
            raise ValueError("Choose a translation CLI or set target to Transcription only.")
        config = discover_config(self.root)
        if options["provider"] == "custom" or options["fallback"] == "custom":
            if not config["custom_command"]:
                raise ValueError("Set custom_command in config.json before selecting the custom CLI.")
        names = glossary_for(video, str(data.get("glossary", "")))
        names_path = video.parent / "names.json"
        job = {
            "id": uuid.uuid4().hex[:12], "video": str(video), "title": video.stem,
            "signature": source_signature(video), "source": source, "target": target,
            "gpu": bool(data.get("gpu", True)), "ocr": bool(data.get("ocr")), "beside": bool(data.get("beside")),
            "translation_notes": str(data.get("translation_notes", "")).strip()[:4000],
            "names": names, "glossary_path": str(names_path) if names_path.is_file() else None, **options,
            "status": "queued", "stage": "queued", "done": 0, "total": 1, "detail": "Waiting for the worker",
            "created": time.time(), "updated": time.time(), "started": None, "active_seconds": 0,
            "duration": 0, "cues": 0, "ocr_cues": 0, "attempts": [], "flags": [], "log": [],
            "outputs": {}, "exported": {}, "alignment": None, "error": None,
        }
        with self.lock:
            self.path(job).mkdir()
            self._persist(job)
            self.jobs[job["id"]] = job
            self.pending.put(job["id"])
            return self.view(job)

    def view(self, job):
        cleaned = {key: value for key, value in job.items() if key not in {"signature", "names", "attempts"}}
        cleaned["usage"] = usage_summary(job["attempts"])
        cleaned["attempts_count"] = len(job["attempts"])
        cleaned["names_count"] = len(job["names"])
        return copy.deepcopy(cleaned)

    def list(self):
        with self.lock:
            keys = ("id", "title", "status", "stage", "done", "total", "detail", "created", "source", "target")
            return [{key: job[key] for key in keys} for job in sorted(self.jobs.values(), key=lambda row: -row["created"])]

    def get(self, job_id):
        if not JOB_ID.fullmatch(job_id) or job_id not in self.jobs:
            raise KeyError("Job does not exist.")
        return self.jobs[job_id]

    def pause(self, job_id):
        with self.lock:
            job = self.get(job_id)
            if job["status"] == "queued":
                self._update(job, status="paused", detail="Paused before processing")
            if job["status"] == "running":
                self._update(job, status="pausing", detail="Stopping the current process")
                self.active[job_id].set()
            return self.view(job)

    def resume(self, job_id, data):
        with self.lock:
            job = self.get(job_id)
            if job["status"] not in {"paused", "failed"}:
                raise ValueError("Resume is available for paused or failed jobs.")
            if source_signature(Path(job["video"])) != job["signature"]:
                raise ValueError("This video changed on disk. Start a new job for the updated file.")
            updated = choices(data, {key: job[key] for key in ("provider", "fallback", "model", "fallback_model")})
            if job["target"] and not updated["provider"]:
                raise ValueError("Choose a translation CLI.")
            if data.get("skip_ocr"):
                updated["ocr"] = False
            self._update(job, **updated, status="queued", detail="Waiting for the worker", error=None)
            self.pending.put(job_id)
            return self.view(job)

    def report(self, job):
        return {**self.view(job), "attempts": copy.deepcopy(job["attempts"])}

    def usage(self):
        with self.lock:
            attempts = sorted(
                (attempt for job in self.jobs.values() for attempt in job["attempts"]),
                key=lambda attempt: attempt["time"],
            )
            return {"jobs": len(self.jobs), "attempts_count": len(attempts), "usage": usage_summary(attempts)}

    def output(self, job_id, kind):
        with self.lock:
            job = self.get(job_id)
            name = "alignment.json" if kind == "alignment" else job["outputs"].get(kind)
            if not name:
                raise FileNotFoundError("Output does not exist yet.")
            return name, (self.path(job) / name).read_bytes()

    def cue(self, job_id, number):
        with self.lock:
            job = self.get(job_id)
            folder = self.path(job)
            if not (folder / "source.json").is_file():
                raise ValueError("Wait for Whisper to finish before reviewing a cue.")
            cues = read_json(folder / "source.json")
            if not 1 <= number <= len(cues):
                raise ValueError(f"Enter a cue from 1 to {len(cues)}.")
            cue = cues[number - 1]
            before = cues[number - 2] if number > 1 else None
            after = cues[number] if number < len(cues) else None
            batch = folder / f"batch-{(number - 1) // CHUNK_SIZE + 1:05}.json"
            translated = next((row["text"] for row in read_json(batch) if row["id"] == number), None) if batch.exists() else None
            upper = max(0, round(job["duration"] * 1000) - 50)
            frames = {
                "before": max(0, cue["start_ms"] - 2500),
                "during": (cue["start_ms"] + cue["end_ms"]) // 2,
                "after": min(upper, cue["end_ms"] + 2500),
            }
            return {**cue, "before": before, "after": after, "translated": translated,
                    "editable": job["status"] == "complete" and translated is not None, "frames": frames}

    def scene_frame(self, job_id, timestamp):
        with self.lock:
            job = self.get(job_id)
            video = Path(job["video"])
            if source_signature(video) != job["signature"]:
                raise ValueError("The source file changed. Start a new job to review it.")
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{timestamp / 1000:.3f}", "-i", str(video),
             "-map", "0:v:0", "-frames:v", "1", "-vf", "scale='min(960,iw)':-2", "-c:v", "mjpeg",
             "-q:v", "4", "-f", "image2pipe", "-"],
            capture_output=True, check=False, timeout=12, **options,
        )
        return result.stdout if result.returncode == 0 else b""

    def revise(self, job_id, number, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 1500:
            raise ValueError("Enter a non-empty subtitle under 1,500 characters.")
        text = " ".join(text.split())
        with self.lock:
            job = self.get(job_id)
            current = self.cue(job_id, number)
            if not current["editable"]:
                raise ValueError("Finish translation before editing this cue.")
            folder = self.path(job)
            cues = read_json(folder / "source.json")
            pairs = [(path, read_json(path)) for path in sorted(folder.glob("batch-*.json"))]
            translations = {row["id"]: row["text"] for _, rows in pairs for row in rows}
            if translations[number] == text:
                return current
            translations[number] = text
            contents = srt_text(cues, translations)
            track = folder / job["outputs"]["translated"]
            previous = track.read_bytes()
            for path, rows in pairs:
                if any(row["id"] == number for row in rows):
                    updated = [{**row, "text": text} if row["id"] == number else row for row in rows]
                    save_json(path, updated)
                    try:
                        write_text(track, contents)
                    except OSError:
                        save_json(path, rows)
                        raise
                    break
            exported = job["exported"].get("translated")
            if exported:
                destination = Path(exported)
                try:
                    if destination.read_bytes() != previous:
                        raise OSError("The exported file changed after the app wrote it.")
                    write_text(destination, contents)
                except OSError:
                    try:
                        exported = copy_beside_video(track, Path(job["video"]))
                    except OSError as exc:
                        exported = None
                        self._log(job, f"Edited cue {number}. Download the revised subtitle from the app. {exc}")
                export_list = {key: value for key, value in job["exported"].items() if key != "translated"}
                if exported:
                    export_list["translated"] = exported
                self._update(job, exported=export_list)
            flags = [flag for flag in job["flags"] if flag["cue"] != number]
            flags.extend(name_warnings([current], [{"id": number, "text": text}], job["names"], job["target"]))
            self._update(job, flags=flags)
            self._log(job, f"Edited translated cue {number}")
            save_json(folder / "report.json", self.report(job))
            return self.cue(job_id, number)

    def stop(self):
        with self.lock:
            self.stopping.set()
            for event in self.active.values():
                event.set()
        deadline = time.monotonic() + 15
        while self.active and time.monotonic() < deadline:
            time.sleep(.1)

    def _worker(self):
        while True:
            job_id = self.pending.get()
            with self.lock:
                if self.stopping.is_set():
                    return
                job = self.get(job_id)
                if job["status"] != "queued":
                    continue
                cancel = threading.Event()
                self.active[job_id] = cancel
                self._update(job, status="running", started=time.time())
            status, error = "complete", None
            try:
                self._process(job, cancel)
                if cancel.is_set():
                    raise Paused()
            except Paused:
                status = "paused"
            except Exception as exc:
                status, error = "failed", redact(exc)[-1600:]
                self._log(job, error)
            with self.lock:
                active = job["active_seconds"] + (time.time() - job["started"])
                self._update(job, status=status, error=error, started=None, active_seconds=round(active, 2))
                self.active.pop(job_id, None)
                save_json(self.path(job) / "report.json", self.report(job))

    def _progress(self, job, stage, done, total, detail):
        self._update(job, stage=stage, done=done, total=max(1, total), detail=detail)

    def _process(self, job, cancel):
        video = Path(job["video"])
        if source_signature(video) != job["signature"]:
            raise ValueError("This video changed on disk. Start a new job for the updated file.")
        folder = self.path(job)
        media_folder = folder / "media"
        media_folder.mkdir(exist_ok=True)
        run = partial(run_command, cancel=cancel)
        config = discover_config(self.root)
        duration = job["duration"]
        if not duration:
            self._progress(job, "inspect", 0, 1, "Reading the audio and video streams")
            duration = media.probe(video, run)
            self._update(job, duration=duration)
        source_cache = folder / "source.json"
        if source_cache.exists():
            cues = read_json(source_cache)
        else:
            self._progress(job, "transcribe", 0, 1, "Starting Whisper")
            names = list(job["names"])
            raw = media.transcribe(
                video, media_folder, duration, job["source"], config["whisper"], config["whisper_model"],
                job["gpu"], names, run, partial(self._progress, job, "transcribe"),
            )
            cues = normalize_cues(raw, duration)
            if not cues:
                raise ValueError("Whisper found no usable dialogue. Check that the file has speech and the source language is correct.")
            save_json(source_cache, cues)
        self._update(job, cues=len(cues))
        self._write_output(job, "source", f"{video.stem}.{job['source'] if job['source'] != 'auto' else 'source'}.srt", srt_text(cues))
        ocr = []
        if job["ocr"]:
            scan_cache = folder / "burned.json"
            if scan_cache.exists():
                ocr = read_json(scan_cache)
            else:
                self._progress(job, "ocr", 0, 1, "Scanning the lower part of the video")
                ocr = media.scan_burned(video, media_folder, duration, run, partial(self._progress, job, "ocr"))
                save_json(scan_cache, ocr)
            self._update(job, ocr_cues=len(ocr))
        translated = {}
        if job["target"]:
            translated = self._translate(job, run, cues, ocr, cancel, config)
            suffix = job["target"] if job["target"] != job["source"] else f"{job['target']}.translated"
            self._write_output(job, "translated", f"{video.stem}.{suffix}.srt", srt_text(cues, translated))
        if job["ocr"]:
            matches = compare_burned(cues, translated, ocr)
            alignment = {
                "matched": len(matches),
                "median_offset_ms": round(statistics.median(item["offset_ms"] for item in matches)) if matches else None,
                "over_2_seconds": sum(abs(item["offset_ms"]) > 2000 for item in matches),
            }
            save_json(folder / "alignment.json", {"summary": alignment, "matches": matches})
            self._update(job, alignment=alignment)
        self._progress(job, "export", 1, 1, "Subtitle files are ready")

    def _write_output(self, job, kind, filename, content):
        path = self.path(job) / filename
        write_text(path, content)
        self._update(job, outputs={**job["outputs"], kind: filename})
        if job["beside"]:
            copied = copy_beside_video(path, Path(job["video"]))
            self._update(job, exported={**job["exported"], kind: copied})

    def _translate(self, job, run, cues, ocr, cancel, config):
        result = {}
        folder = self.path(job)
        cli_dir = folder / "cli"
        cli_dir.mkdir(exist_ok=True)
        total = (len(cues) + CHUNK_SIZE - 1) // CHUNK_SIZE
        preferred = job["provider"]
        flags = []
        for index, start in enumerate(range(0, len(cues), CHUNK_SIZE)):
            if cancel.is_set():
                raise Paused()
            batch = cues[start:start + CHUNK_SIZE]
            checkpoint = folder / f"batch-{index + 1:05}.json"
            self._progress(job, "translate", index, total, f"Batch {index + 1} of {total}")
            if checkpoint.exists():
                saved = read_json(checkpoint)
                rows = validate_translation(json.dumps(saved), batch)
            else:
                rows, used = self._request_batch(
                    job, index + 1, batch, cues[max(0, start - 3):start], cues[start + len(batch):start + len(batch) + 3],
                    ocr, config, run, cli_dir, preferred,
                )
                preferred = used
                save_json(checkpoint, rows)
            flags.extend(name_warnings(batch, rows, job["names"], job["target"]))
            result.update({row["id"]: row["text"] for row in rows})
        self._update(job, flags=flags)
        return result

    def _request_batch(self, job, index, batch, before, after, ocr, config, run, cli_dir, preferred):
        fallback = job["fallback"]
        providers_to_try = [preferred]
        if fallback and fallback != preferred:
            providers_to_try.append(fallback)
        for provider in providers_to_try:
            model = job["model"] if provider == job["provider"] else job["fallback_model"]
            correction = ""
            for retry in range(2):
                prompt = batch_prompt(batch, before, after, job["names"], job["source"], job["target"], ocr, correction,
                                      translation_notes=job.get("translation_notes", ""))
                started = time.monotonic()
                usage = {}
                status = "failed"
                error = None
                self._log(job, f"{provider} started batch {index}" + (" (repair)" if retry else ""))
                try:
                    answer, usage = providers.translate(provider, prompt, model, config["custom_command"], run, cli_dir, timeout=240)
                    rows = validate_translation(answer, batch)
                    status = "ok"
                    return rows, provider
                except Paused:
                    status = "paused"
                    raise
                except ValueError as exc:
                    correction = str(exc)
                    error = correction
                except (RuntimeError, OSError) as exc:
                    usage = getattr(exc, "usage", {}) or usage
                    error = redact(exc)[-1500:]
                    correction = ""
                finally:
                    attempt = {
                        "provider": provider, "model": model or None, "batch": index, "status": status,
                        "seconds": round(time.monotonic() - started, 2), "time": time.time(), "usage": usage,
                        "repair": bool(retry), "error": error,
                    }
                    self._update(job, attempts=[*job["attempts"], attempt])
                self._log(job, f"{provider} batch {index}: {error}")
                if not correction:
                    break
        raise RuntimeError(f"Batch {index} stopped. {error} Resume with the same CLI after it recovers or select another CLI.")

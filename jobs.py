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
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import media
import providers
from local_mt import LocalTranslator, Unavailable
from workflow import (
    CHUNK_SIZE,
    Paused,
    batch_prompt,
    compare_burned,
    copy_beside_video,
    glossary_for,
    language_prompt,
    name_warnings,
    normalize_cues,
    read_json,
    redact,
    review_flags,
    review_prompt,
    run_command,
    save_json,
    screen_cues,
    screen_prompt,
    srt_text,
    usage_summary,
    validate_language,
    validate_screen,
    validate_translation,
    write_text,
)

APP_DIR = Path(__file__).resolve().parent
WORKSPACE = APP_DIR.parent
PROVIDERS = ("claude", "codex", "opencode", "t3code", "custom")
MODES = ("review", "all")
REVIEW_SIZE = 40
FINISHED = {"complete", "failed", "paused"}
SETTINGS_DEFAULTS = {"provider": "", "model": "", "mode": "review", "parallel": 2}
# Most videos processed at once. Whisper, the burned-in text scan, and offline drafts still take turns
# (they saturate the GPU or CPU on their own); AI translation, which mostly waits on the network, overlaps.
MAX_PARALLEL = 4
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
        # Wakes workers when a slot frees up. Shares the job lock so counting and claiming a slot is atomic.
        self.slots = threading.Condition(self.lock)
        self.whisper_gate = threading.Lock()
        self.ocr_gate = threading.Lock()
        self.drafts_gate = threading.Lock()
        self.stopping = threading.Event()
        self.local = LocalTranslator(self.root)
        for path in self.directory.glob("*/job.json"):
            if not JOB_ID.fullmatch(path.parent.name):
                continue
            job = read_json(path)
            job.setdefault("settled", None)
            if job["status"] in {"queued", "running", "pausing"}:
                job.update(status="paused", error="App closed before this job finished. Resume to continue.", started=None)
                save_json(path, job)
            self.jobs[job["id"]] = job
        for number in range(MAX_PARALLEL):
            threading.Thread(target=self._worker, daemon=True, name=f"subtitle-worker-{number + 1}").start()

    def system(self):
        config = discover_config(self.root)
        return {
            "whisper": str(config["whisper"]),
            "whisper_model": str(config["whisper_model"]),
            "whisper_ready": bool(shutil.which(config["whisper"]) or Path(config["whisper"]).is_file()),
            "model_ready": Path(config["whisper_model"]).is_file(),
            "ffmpeg_ready": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
            "providers": {
                **{provider: bool(shutil.which(provider)) for provider in ("claude", "codex", "opencode")},
                "t3code": bool(providers.t3_cli()), "custom": bool(config["custom_command"]),
            },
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
        self.require_tools()
        options = choices(data, {})
        mode = str(data.get("mode") or self.settings()["mode"])
        if mode not in MODES:
            raise ValueError("Choose how translation uses AI.")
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
            "screen": bool(data.get("screen")) and bool(target), "screen_cues": 0,
            "translation_notes": str(data.get("translation_notes", "")).strip()[:4000],
            "names": names, "glossary_path": str(names_path) if names_path.is_file() else None, **options,
            "mode": mode, "reviewed": None, "settled": None,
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

    # Settings and the work record ------------------------------------------------

    def settings(self):
        path = self.root / "settings.json"
        values = read_json(path) if path.is_file() else {}
        return {**SETTINGS_DEFAULTS, **{key: values[key] for key in SETTINGS_DEFAULTS if key in values}}

    def save_settings(self, values):
        current = self.settings()
        provider = str(values.get("provider", current["provider"]) or "")
        if provider and provider not in PROVIDERS:
            raise ValueError(f"Unknown translation CLI: {provider}")
        model = str(values.get("model", current["model"]) or "").strip()
        if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+@#-]{0,127}", model):
            raise ValueError("Enter a model ID such as provider/model.")
        mode = values.get("mode", current["mode"])
        if mode not in MODES:
            raise ValueError("Choose how translation uses AI.")
        try:
            parallel = int(values.get("parallel", current["parallel"]))
        except (TypeError, ValueError):
            parallel = 0
        if not 1 <= parallel <= MAX_PARALLEL:
            raise ValueError(f"Choose between 1 and {MAX_PARALLEL} videos at once.")
        updated = {"provider": provider, "model": model, "mode": mode, "parallel": parallel}
        with self.slots:
            self.slots.notify_all()  # a higher limit can start waiting jobs right away
        save_json(self.root / "settings.json", updated)
        return updated

    @staticmethod
    def _record(job):
        """What the work record keeps about a job once its files are cleared."""
        return {
            "id": job["id"], "title": job["title"], "video": job["video"], "status": job["status"],
            "created": job["created"], "updated": job["updated"], "source": job["source"], "target": job["target"],
            "duration": job["duration"], "cues": job["cues"], "active_seconds": job["active_seconds"],
            "translated": bool(job["target"]) and job["status"] == "complete",
            "reviewed": job.get("reviewed"), "mode": job.get("mode", "all"), "attempts": job["attempts"],
        }

    def _archive(self):
        path = self.root / "records.json"
        return read_json(path) if path.is_file() else {"reset": 0, "jobs": []}

    def work_record(self):
        archive = self._archive()
        with self.lock:
            live = [self._record(job) for job in self.jobs.values() if job["created"] >= archive["reset"]]
        rows = [*archive["jobs"], *live]
        attempts = [attempt for row in rows for attempt in row["attempts"]]
        complete = [row for row in rows if row["status"] == "complete"]
        return {
            "jobs": len(rows), "complete": len(complete), "cleared": len(archive["jobs"]),
            "media_seconds": sum(row["duration"] for row in complete),
            "cues": sum(row["cues"] for row in complete),
            "translated_cues": sum(row["cues"] for row in complete if row["translated"]),
            "ai_reviewed": sum(row["reviewed"]["flagged"] for row in complete if row.get("reviewed")),
            "ai_skipped": sum(row["reviewed"]["total"] - row["reviewed"]["flagged"] for row in complete if row.get("reviewed")),
            "active_seconds": sum(row["active_seconds"] for row in rows),
            "requests": len(attempts), "usage": usage_summary(attempts),
            "since": archive["reset"] or min((row["created"] for row in rows), default=None),
        }

    def clear_finished(self):
        """Remove finished, failed, and paused jobs and their files. Their totals stay in the work record."""
        archive = self._archive()
        with self.lock:
            done = [job for job in self.jobs.values() if job["status"] in FINISHED and job["id"] not in self.active]
            archive["jobs"].extend(self._record(job) for job in done if job["created"] >= archive["reset"])
            save_json(self.root / "records.json", archive)
            for job in done:
                del self.jobs[job["id"]]
        for job in done:
            shutil.rmtree(self.path(job), ignore_errors=True)
        return len(done)

    def reset_record(self):
        save_json(self.root / "records.json", {"reset": time.time(), "jobs": []})

    def view(self, job):
        cleaned = {key: value for key, value in job.items() if key not in {"signature", "names", "attempts"}}
        cleaned["usage"] = usage_summary(job["attempts"])
        cleaned["attempts_count"] = len(job["attempts"])
        cleaned["names_count"] = len(job["names"])
        return copy.deepcopy(cleaned)

    def list(self):
        with self.lock:
            keys = ("id", "title", "video", "status", "stage", "done", "total", "detail", "created", "updated",
                    "source", "target", "settled")
            extra = ("spoken",)
            return [{**{key: job[key] for key in keys}, **{key: job.get(key) for key in extra}}
                    for job in sorted(self.jobs.values(), key=lambda row: -row["created"])]

    def settle(self, job_id, settled=True):
        """File a job under Settled, or bring it back to the queue. Its files and outputs stay as they are."""
        with self.lock:
            job = self.get(job_id)
            if settled and job["status"] not in FINISHED:
                raise ValueError("Pause this job before marking it as settled.")
            self._update(job, settled=time.time() if settled else None)
            return self.view(job)

    def list_full(self):
        with self.lock:
            return [{key: job[key] for key in ("id", "video", "target", "status")} for job in self.jobs.values()]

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

    def require_tools(self):
        """Stop a job before it starts when transcription cannot run, with what to fix."""
        system = self.system()
        missing = [text for key, text in (
            ("model_ready", "the Whisper model (use Download model at the top of the window)"),
            ("whisper_ready", "whisper-cli"),
            ("ffmpeg_ready", "FFmpeg and ffprobe"),
        ) if not system[key]]
        if missing:
            raise ValueError("Transcription needs " + " and ".join(missing) + ".")

    def resume(self, job_id, data):
        self.require_tools()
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
            self._update(job, **updated, status="queued", detail="Waiting for the worker", error=None, settled=None)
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
            screen_path = folder / "screen-cues.json"
            contents = srt_text(cues, translations, read_json(screen_path) if screen_path.exists() else ())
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
            with self.slots:
                # Hold the job until a slot is free; the settings file can change the limit at any time.
                while not self.stopping.is_set() and len(self.active) >= self.settings()["parallel"]:
                    self.slots.wait(1)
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
                self.slots.notify_all()
                save_json(self.path(job) / "report.json", self.report(job))

    @contextmanager
    def _turn(self, gate, job, cancel, stage, waiting):
        """Run one heavy step at a time across jobs. A waiting job says why and can still be paused."""
        if not gate.acquire(blocking=False):
            self._progress(job, stage, 0, 1, waiting)
            while not gate.acquire(timeout=.5):
                if cancel.is_set():
                    raise Paused()
        try:
            yield
        finally:
            gate.release()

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
            with self._turn(self.whisper_gate, job, cancel, "transcribe", "Waiting for Whisper, another video is transcribing"):
                raw = media.transcribe(
                    video, media_folder, duration, job["source"], config["whisper"], config["whisper_model"],
                    job["gpu"], names, run, partial(self._progress, job, "transcribe"),
                )
            cues = normalize_cues(raw, duration)
            if not cues:
                raise ValueError("Whisper found no usable dialogue. Check that the file has speech and the source language is correct.")
            save_json(source_cache, cues)
        self._verify_language(job, cues, media_folder, config, run, cancel)
        self._update(job, cues=len(cues))
        self._write_output(job, "source", f"{video.stem}.{job['source'] if job['source'] != 'auto' else 'source'}.srt", srt_text(cues))
        ocr = []
        if job["ocr"]:
            scan_cache = folder / "burned.json"
            if scan_cache.exists():
                ocr = read_json(scan_cache)
            else:
                self._progress(job, "ocr", 0, 1, "Scanning the lower part of the video")
                with self._turn(self.ocr_gate, job, cancel, "ocr", "Waiting to read burned-in text, another video is being scanned"):
                    ocr = media.scan_burned(video, media_folder, duration, run, partial(self._progress, job, "ocr"))
                save_json(scan_cache, ocr)
            self._update(job, ocr_cues=len(ocr))
        translated = {}
        if job["target"]:
            if job.get("mode", "all") == "review":
                try:
                    translated = self._translate_review(job, run, cues, ocr, cancel, config)
                except Unavailable as exc:
                    self._log(job, f"Offline drafts unavailable, so AI translates every line. {exc}")
                    self._update(job, mode="all")
                    translated = self._translate(job, run, cues, ocr, cancel, config)
            else:
                translated = self._translate(job, run, cues, ocr, cancel, config)
            screen = self._screen_text(job, video, media_folder, duration, cues, run, cancel, config) if job.get("screen") else []
            suffix = job["target"] if job["target"] != self._spoken(job) else f"{job['target']}.translated"
            self._write_output(job, "translated", f"{video.stem}.{suffix}.srt", srt_text(cues, translated, screen))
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

    @staticmethod
    def _spoken(job):
        """The spoken language: what the user chose, or for auto-detect, the language confirmed after transcription."""
        return job.get("spoken") or job["source"]

    def _verify_language(self, job, cues, media_folder, config, run, cancel):
        """For auto-detect jobs, have the translator AI confirm Whisper's language guess from a transcript sample.

        The answer lets auto-detect jobs use offline drafts and the right on-screen text model. If the check
        cannot run, Whisper's guess is used, so a failed check never stops the job.
        """
        if job["source"] != "auto" or job.get("spoken"):
            return
        checkpoint = media_folder / "transcribe_checkpoint.json"
        guess = (read_json(checkpoint).get("detected_language") or "") if checkpoint.exists() else ""
        guess = guess.lower() if LANG.fullmatch(guess.lower()) else ""
        spoken = guess
        if job["target"] and job["provider"] and cues:
            step = max(1, len(cues) // 40)
            sample = [cue for cue in cues[::step] if len(cue["text"]) > 12][:40] or cues[:40]
            self._progress(job, "transcribe", 1, 1, "Checking the spoken language with the translator")
            cli_dir = self.path(job) / "cli"
            cli_dir.mkdir(exist_ok=True)
            try:
                spoken, _ = self._request_batch(
                    job, 0, sample, lambda correction: language_prompt(sample, guess, correction), config, run, cli_dir,
                    job["provider"], cancel, validate=validate_language, label="language check",
                )
            except RuntimeError as exc:
                self._log(job, f"Language check unavailable, using Whisper's guess {guess or 'none'}. {exc}")
                spoken = guess
        if spoken:
            note = f"Spoken language: {spoken}" + (f" (Whisper guessed {guess})" if guess and guess != spoken else "")
            self._log(job, note)
            self._update(job, spoken=spoken)

    def _screen_text(self, job, video, media_folder, duration, cues, run, cancel, config):
        """Read text shown in the picture, let the AI keep what matters to the story, and return it as
        translated top-of-screen cues. Each step is cached, so a resumed job does not repeat it."""
        folder = self.path(job)
        finished = folder / "screen-cues.json"
        if finished.exists():
            return read_json(finished)
        scanned = folder / "screen.json"
        if scanned.exists():
            items = read_json(scanned)
        else:
            language = "" if self._spoken(job) == "auto" else self._spoken(job)
            with self._turn(self.ocr_gate, job, cancel, "screen", "Waiting to read on-screen text, another video is being scanned"):
                self._progress(job, "screen", 0, 1, "Reading on-screen text")
                raw = media.scan_screen(video, media_folder, duration, language, run, partial(self._progress, job, "screen"))
            items = [{"id": number, **row} for number, row in enumerate(raw, 1)]
            save_json(scanned, items)
        verdicts = []
        cli_dir = folder / "cli"
        cli_dir.mkdir(exist_ok=True)
        size = 40
        total = (len(items) + size - 1) // size
        for index, start in enumerate(range(0, len(items), size), 1):
            chunk = items[start:start + size]
            self._progress(job, "screen", start, len(items), f"Translating on-screen text: {start:,} of {len(items):,} found")

            def make_prompt(correction, chunk=chunk):
                return screen_prompt(chunk, cues, job["names"], self._spoken(job), job["target"], correction,
                                     job.get("translation_notes", ""))

            rows, _ = self._request_batch(job, index, chunk, make_prompt, config, run, cli_dir, job["provider"], cancel,
                                          validate=validate_screen, label=f"on-screen text {index} of {total}")
            verdicts.extend(rows)
        result = screen_cues(items, verdicts)
        save_json(finished, result)
        self._update(job, screen_cues=len(result))
        self._log(job, f"On-screen text: kept {len(result)} of {len(items)} found")
        return result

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
                before, after = cues[max(0, start - 3):start], cues[start + len(batch):start + len(batch) + 3]
                rows, used = self._request_batch(
                    job, index + 1, batch, lambda correction, batch=batch, before=before, after=after: batch_prompt(
                        batch, before, after, job["names"], self._spoken(job), job["target"], ocr, correction,
                        translation_notes=job.get("translation_notes", "")),
                    config, run, cli_dir, preferred, cancel,
                )
                preferred = used
                save_json(checkpoint, rows)
            flags.extend(name_warnings(batch, rows, job["names"], job["target"]))
            result.update({row["id"]: row["text"] for row in rows})
        self._update(job, flags=flags)
        return result

    def _translate_review(self, job, run, cues, ocr, cancel, config):
        """Draft every line offline, then send only the lines that look wrong to the AI."""
        folder = self.path(job)
        cli_dir = folder / "cli"
        cli_dir.mkdir(exist_ok=True)
        drafts_path, flags_path = folder / "drafts.json", folder / "review-flags.json"
        source = self._spoken(job)
        if drafts_path.exists():
            saved = read_json(drafts_path)
            drafts, backs = {int(key): value for key, value in saved["drafts"].items()}, saved["backs"]
        else:
            def downloading(received, total, pair):
                mib = 1024 ** 2
                self._progress(job, "translate", received, total or 1,
                               f"Downloading the offline {pair} model: {received / mib:,.0f} of {total / mib:,.0f} MiB")

            with self._turn(self.drafts_gate, job, cancel, "translate", "Waiting for the offline translator, another video is drafting"):
                self._progress(job, "translate", 0, 1, "Preparing the offline translator")
                self.local.ensure(source, job["target"], downloading, cancel)
                self.local.ensure(job["target"], source, downloading, cancel)
                drafts, backs = {}, []
                step = 120
                for start in range(0, len(cues), step):
                    if cancel.is_set():
                        raise Paused()
                    chunk = cues[start:start + step]
                    self._progress(job, "translate", start, len(cues), f"Drafting lines offline: {start:,} of {len(cues):,}")
                    texts = self.local.translate([cue["text"] for cue in chunk], source, job["target"])
                    backs.extend(self.local.translate(texts, job["target"], source))
                    drafts.update({cue["id"]: text for cue, text in zip(chunk, texts, strict=True)})
            save_json(drafts_path, {"drafts": drafts, "backs": backs})
        if flags_path.exists():
            flags = {int(key): value for key, value in read_json(flags_path).items()}
        else:
            flags = review_flags(cues, [drafts[cue["id"]] for cue in cues], backs, job["names"], source, job["target"])
            save_json(flags_path, flags)
            self._log(job, f"Offline drafts done. {len(flags):,} of {len(cues):,} lines need an AI check.")
        self._update(job, reviewed={"total": len(cues), "flagged": len(flags)})

        flagged = [cue for cue in cues if cue["id"] in flags]
        position = {cue["id"]: index for index, cue in enumerate(cues)}
        final = dict(drafts)
        total = (len(flagged) + REVIEW_SIZE - 1) // REVIEW_SIZE
        preferred = job["provider"]
        for index, start in enumerate(range(0, len(flagged), REVIEW_SIZE)):
            if cancel.is_set():
                raise Paused()
            batch = flagged[start:start + REVIEW_SIZE]
            checkpoint = folder / f"review-{index + 1:05}.json"
            self._progress(job, "translate", index, total, f"AI check {index + 1} of {total}: {len(batch)} flagged lines")
            if checkpoint.exists():
                rows = validate_translation(json.dumps(read_json(checkpoint)), batch)
            else:
                first, last = position[batch[0]["id"]], position[batch[-1]["id"]]
                before = [{"id": cue["id"], "text": cue["text"], "draft": drafts[cue["id"]]} for cue in cues[max(0, first - 3):first]]
                after = [{"id": cue["id"], "text": cue["text"], "draft": drafts[cue["id"]]} for cue in cues[last + 1:last + 4]]
                rows, preferred = self._request_batch(
                    job, index + 1, batch, lambda correction, batch=batch, before=before, after=after: review_prompt(
                        batch, drafts, flags, before, after, job["names"], source, job["target"], ocr, correction,
                        translation_notes=job.get("translation_notes", "")),
                    config, run, cli_dir, preferred, cancel,
                )
                save_json(checkpoint, rows)
            final.update({row["id"]: row["text"] for row in rows})
        if total:
            self._progress(job, "translate", total, total, f"AI checked {len(flagged):,} lines")

        # Store the result in the same batch files as full AI translation, so review and editing work alike.
        rows_all = [{"id": cue["id"], "text": final[cue["id"]]} for cue in cues]
        for index, start in enumerate(range(0, len(cues), CHUNK_SIZE)):
            save_json(folder / f"batch-{index + 1:05}.json", rows_all[start:start + CHUNK_SIZE])
        self._update(job, flags=name_warnings(cues, rows_all, job["names"], job["target"]))
        return final

    def _request_batch(self, job, index, batch, make_prompt, config, run, cli_dir, preferred, cancel,
                       validate=validate_translation, label=None):
        label = label or f"batch {index} of {job['total']}"
        fallback = job["fallback"]
        providers_to_try = [preferred]
        if fallback and fallback != preferred:
            providers_to_try.append(fallback)
        for provider in providers_to_try:
            model = job["model"] if provider == job["provider"] else job["fallback_model"]
            correction = ""
            waits = 0
            retry = 0
            while retry < 2:
                prompt = make_prompt(correction)
                started = time.monotonic()
                usage = {}
                status = "failed"
                error = None
                self._log(job, f"{provider} started {label}" + (" (repair)" if retry else ""))
                try:
                    answer, usage = providers.translate(
                        provider, prompt, model, config["custom_command"], run, cli_dir,
                        timeout=900 if provider == "t3code" else 240, project=self.root,
                        title=f"{job['title']} · {label}" + (" (repair)" if retry else ""),
                    )
                    rows = validate(answer, batch)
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
                self._log(job, f"{provider} {label}: {error}")
                if not correction and waits < 3 and re.search(r"\b429\b|rate.?limit|too many requests", error or "", re.I):
                    waits += 1
                    delay = 60 * waits
                    self._progress(job, "translate", job["done"], job["total"], f"{provider} is rate limited. Waiting {delay} s before retrying")
                    if cancel.wait(delay):
                        raise Paused()
                    continue
                if not correction:
                    break
                retry += 1
        raise RuntimeError(f"{label[0].upper()}{label[1:]} stopped. {error} Resume with the same CLI after it recovers or select another CLI.")

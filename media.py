"""Media probing, windowed whisper.cpp transcription, and burned-subtitle OCR."""

from __future__ import annotations

import importlib.util
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

WINDOW_SEC = 150.0
MAX_WINDOW_SEC = 180.0
OVERLAP_SEC = 4.0

GROSS_SEGMENT_MS = 6500
FALLBACK_MAX_SEGMENT_MS = 10000
TOKEN_GAP_SPLIT_MS = 2500
TOKEN_ALIGN_TOLERANCE_MS = 350

_PROGRESS_RE = re.compile(r"progress\s*=\s*(\d{1,3})%")
_DETECTED_LANG_RE = re.compile(r"auto-detected\s+language:\s*([a-zA-Z_-]+)")
_OCR_PROGRESS_RE = re.compile(r"OCR_PROGRESS\s+(\d+)\s+(\d+)")
_SCREEN_PROGRESS_RE = re.compile(r"SCREEN_PROGRESS\s+(\d+)\s+(\d+)")
_HMS_RE = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)\s*$")
_BLANK_MARKERS = {"[BLANK_AUDIO]", "(BLANK_AUDIO)", "[SILENCE]", "(SILENCE)"}


def _default_run(
    args: list[str],
    *,
    cwd: str | None = None,
    stdin: str | None = None,
    timeout: float = 900,
    on_line: Callable[[str], None] | None = None,
) -> str:
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        completed = subprocess.run(
            [os.fspath(arg) for arg in args],
            cwd=cwd,
            input=stdin,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            shell=False,
            check=False,
            timeout=timeout,
            **options,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Failed to execute {args[0]}: {exc}") from exc
    if on_line and completed.stderr:
        for line in completed.stderr.splitlines():
            if line.strip():
                on_line(line)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or f"exit code {completed.returncode}").strip()
        raise RuntimeError(f"{Path(args[0]).name} exited with code {completed.returncode}. {failure_lines(detail)}")
    return completed.stdout


def failure_lines(detail, limit=2000):
    """The lines that say what went wrong, not the usage text some tools print after them."""
    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    marked = [line for line in lines if re.match(r"(?i)^(error|fatal|failed|exception)\b|^\S+: error", line)
              or re.search(r"(?i)\b(not found|no such file|cannot open|failed to)\b", line)]
    return "\n".join(marked[:6]) if marked else detail[-limit:]


def _invoke_run(
    run: Callable[..., str] | None,
    args: list[str],
    *,
    cwd: str | None = None,
    stdin: str | None = None,
    timeout: float = 900,
    on_line: Callable[[str], None] | None = None,
) -> str:
    runner = run if run is not None else _default_run
    candidates: dict[str, Any] = {"timeout": timeout}
    if cwd is not None:
        candidates["cwd"] = cwd
    if stdin is not None:
        candidates["stdin"] = stdin
    if on_line is not None:
        candidates["on_line"] = on_line

    try:
        params = inspect.signature(runner).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not has_var_kw:
            candidates = {k: v for k, v in candidates.items() if k in params}
    except (TypeError, ValueError):
        pass

    result = runner(args, **candidates)
    if not isinstance(result, str):
        raise RuntimeError("Command runner returned non-string output.")
    return result


def _emit_progress(progress: Callable[[int, int, str], None] | None, done: int, total: int, detail: str) -> None:
    if progress is not None:
        progress(int(done), int(total), str(detail))


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _find_tool(name: str) -> str:
    if shutil.which(name):
        return name
    if os.name == "nt":
        winget_root = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        if winget_root.is_dir():
            for match in winget_root.glob(f"Gyan.FFmpeg*/ffmpeg-*/bin/{name}.exe"):
                if match.is_file():
                    return str(match)
    return name


def _parse_duration_value(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        val = float(value)
        return val if math.isfinite(val) and val > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text or text.upper() == "N/A":
            return None
        try:
            val = float(text)
            return val if math.isfinite(val) and val > 0 else None
        except ValueError:
            match = _HMS_RE.match(text)
            if match:
                hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
                val = hours * 3600.0 + minutes * 60.0 + seconds
                return val if math.isfinite(val) and val > 0 else None
    return None


def probe(video: str | os.PathLike[str], run: Callable[..., str] | None = None) -> float:
    """Inspect media with ffprobe, verify an audio stream exists, and return duration in seconds."""
    args = [
        _find_tool("ffprobe"),
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        os.fspath(Path(video)),
    ]
    raw = _invoke_run(run, args, timeout=60)
    try:
        info = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned invalid JSON: {exc}") from exc

    if not isinstance(info, Mapping):
        raise RuntimeError("ffprobe returned unexpected JSON structure.")

    streams = info.get("streams")
    if not isinstance(streams, list):
        raise ValueError("Media file contains no stream metadata.")

    audio_streams = [s for s in streams if isinstance(s, Mapping) and s.get("codec_type") == "audio"]
    if not audio_streams:
        raise ValueError("Media file has no audio stream.")

    fmt = info.get("format") if isinstance(info.get("format"), Mapping) else {}
    candidates: list[Any] = [fmt.get("duration")]
    for stream in audio_streams:
        candidates.append(stream.get("duration"))
        tags = stream.get("tags")
        if isinstance(tags, Mapping):
            candidates.append(tags.get("DURATION") or tags.get("duration"))
    for stream in streams:
        if isinstance(stream, Mapping):
            candidates.append(stream.get("duration"))
            tags = stream.get("tags")
            if isinstance(tags, Mapping):
                candidates.append(tags.get("DURATION") or tags.get("duration"))

    for item in candidates:
        duration = _parse_duration_value(item)
        if duration is not None:
            return duration

    raise ValueError("Could not determine positive media duration from ffprobe output.")


def _format_names_prompt(names: Any) -> str:
    if not names:
        return ""
    raw_items: list[str] = []
    if isinstance(names, Mapping):
        raw_items = [str(k).strip() for k in names.keys() if str(k).strip()]
    elif isinstance(names, str):
        raw_items = [part.strip() for part in re.split(r"[\r\n,;]+", names) if part.strip()]
    elif isinstance(names, Iterable):
        raw_items = [str(item).strip() for item in names if str(item).strip()]

    unique: list[str] = []
    seen: set[str] = set()
    total_chars = 0
    for item in raw_items:
        key = item.casefold()
        if key in seen:
            continue
        added_len = len(item) + (2 if unique else 0)
        if len(unique) >= 24 or total_chars + added_len > 240:
            break
        seen.add(key)
        unique.append(item)
        total_chars += added_len
    return ", ".join(unique)


def _plan_windows(duration_sec: float) -> list[tuple[int, float, float]]:
    windows: list[tuple[int, float, float]] = []
    start = 0.0
    idx = 0
    while start < duration_sec - 1e-6 or idx == 0:
        remaining = duration_sec - start
        if remaining <= MAX_WINDOW_SEC:
            windows.append((idx, start, duration_sec))
            break
        end = start + WINDOW_SEC
        windows.append((idx, start, end))
        start = end - OVERLAP_SEC
        idx += 1
    return windows


def _parse_timestamp_ms(stamp: Any) -> int | None:
    if not isinstance(stamp, str):
        return None
    match = _HMS_RE.match(stamp.replace(",", "."))
    if not match:
        return None
    hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return int(round((hours * 3600.0 + minutes * 60.0 + seconds) * 1000.0))


def _segment_bounds_ms(seg: Mapping[str, Any]) -> tuple[int, int] | None:
    offsets = seg.get("offsets")
    if isinstance(offsets, Mapping):
        raw_from = offsets.get("from")
        raw_to = offsets.get("to")
        if isinstance(raw_from, (int, float)) and isinstance(raw_to, (int, float)):
            return max(0, int(raw_from)), max(0, int(raw_to))
    stamps = seg.get("timestamps")
    if isinstance(stamps, Mapping):
        t_from = _parse_timestamp_ms(stamps.get("from"))
        t_to = _parse_timestamp_ms(stamps.get("to"))
        if t_from is not None and t_to is not None:
            return max(0, t_from), max(0, t_to)
    return None


def _extract_valid_tokens(seg: Mapping[str, Any], seg_from: int, seg_to: int) -> list[tuple[int, int, str]] | None:
    tokens = seg.get("tokens")
    if not isinstance(tokens, list) or not tokens:
        return None
    extracted: list[tuple[int, int, str]] = []
    prev_from = -1
    for tok in tokens:
        if not isinstance(tok, Mapping):
            continue
        tok_text = str(tok.get("text", ""))
        if tok_text.startswith("[_"):
            continue
        if not any(ch.isalnum() for ch in tok_text):
            continue
        offsets = tok.get("offsets")
        if not isinstance(offsets, Mapping):
            return None
        t_from = offsets.get("from")
        t_to = offsets.get("to")
        if not isinstance(t_from, (int, float)) or not isinstance(t_to, (int, float)):
            return None
        t_from_i = int(t_from)
        t_to_i = int(t_to)
        if t_from_i < 0 or t_to_i < t_from_i:
            return None
        if t_from_i < seg_from - TOKEN_ALIGN_TOLERANCE_MS or t_to_i > seg_to + TOKEN_ALIGN_TOLERANCE_MS:
            return None
        if prev_from >= 0 and t_from_i < prev_from - 250:
            return None
        prev_from = t_from_i
        extracted.append((t_from_i, t_to_i, tok_text.strip()))

    if not extracted:
        return None
    if max(t[1] for t in extracted) <= min(t[0] for t in extracted):
        return None
    return extracted


def _tokens_globally_aligned(transcription: list[Any]) -> bool:
    """Reject token offsets across the whole output if any segment shows shifted/compressed token timeline."""
    checked = 0
    for seg in transcription:
        if not isinstance(seg, Mapping):
            continue
        bounds = _segment_bounds_ms(seg)
        if bounds is None:
            continue
        seg_from, seg_to = bounds
        tokens = seg.get("tokens")
        if not isinstance(tokens, list):
            continue
        for tok in tokens:
            if not isinstance(tok, Mapping):
                continue
            tok_text = str(tok.get("text", ""))
            if tok_text.startswith("[_") or not any(ch.isalnum() for ch in tok_text):
                continue
            offsets = tok.get("offsets")
            if not isinstance(offsets, Mapping):
                continue
            t_from, t_to = offsets.get("from"), offsets.get("to")
            if isinstance(t_from, (int, float)) and isinstance(t_to, (int, float)):
                checked += 1
                if t_from < seg_from - 500 or t_to > seg_to + 500:
                    return False
    return checked > 0


def _tighten_with_tokens(
    start: int,
    end: int,
    text: str,
    tokens: list[tuple[int, int, str]],
) -> tuple[int, int]:
    clusters: list[list[tuple[int, int, str]]] = [[tokens[0]]]
    for tok in tokens[1:]:
        if tok[0] - clusters[-1][-1][1] > TOKEN_GAP_SPLIT_MS:
            clusters.append([tok])
        else:
            clusters[-1].append(tok)

    best_cluster = max(clusters, key=lambda grp: (sum(len(t[2]) for t in grp), grp[-1][1] - grp[0][0]))
    anchor = max(start, best_cluster[0][0] - 80)
    duration_cap = min(FALLBACK_MAX_SEGMENT_MS, max(2500, len(text) * 140))
    stop = min(end, max(anchor + 900, min(best_cluster[-1][1] + 200, anchor + duration_cap)))
    if anchor < stop:
        return anchor, stop
    return start, min(end, start + duration_cap)


def _parse_whisper_segments(
    data: Mapping[str, Any],
    win_start_ms: int,
    win_end_ms: int,
    total_ms: int,
) -> list[dict[str, Any]]:
    transcription = data.get("transcription")
    if not isinstance(transcription, list):
        raise RuntimeError("whisper.cpp JSON output is missing 'transcription' list.")

    tokens_aligned = _tokens_globally_aligned(transcription)
    win_len_ms = max(1, win_end_ms - win_start_ms)
    cues: list[dict[str, Any]] = []

    for seg in transcription:
        if not isinstance(seg, Mapping):
            continue
        text = " ".join(str(seg.get("text", "")).split()).strip()
        if not text or text.upper() in _BLANK_MARKERS:
            continue
        bounds = _segment_bounds_ms(seg)
        if bounds is None:
            continue
        start, end = bounds
        start = min(start, win_len_ms)
        end = min(max(start, end), win_len_ms)

        if end - start > GROSS_SEGMENT_MS:
            valid_tokens = _extract_valid_tokens(seg, start, end) if tokens_aligned else None
            if valid_tokens is not None:
                start, end = _tighten_with_tokens(start, end, text, valid_tokens)
            elif end - start > FALLBACK_MAX_SEGMENT_MS:
                cap = min(FALLBACK_MAX_SEGMENT_MS, max(3000, len(text) * 140))
                end = min(end, start + cap)

        if end <= start:
            end = min(win_len_ms, start + 1000)

        abs_start = max(0, win_start_ms + start)
        abs_end = min(total_ms, win_end_ms, win_start_ms + end)
        if abs_end > abs_start:
            cues.append({"start_ms": int(abs_start), "end_ms": int(abs_end), "text": text})

    return cues


def _norm_text(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def _merge_window_cues(window_records: list[dict[str, Any]], total_ms: int) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for idx, record in enumerate(window_records):
        win_start = int(record["start_ms"])
        cues = [dict(c) for c in record["cues"]]
        if idx == 0:
            merged.extend(cues)
            continue

        prev_win_end = int(window_records[idx - 1]["end_ms"])
        for cue in cues:
            c_start, c_end, c_text = cue["start_ms"], cue["end_ms"], cue["text"]
            c_norm = _norm_text(c_text)
            replaced_or_skipped = False

            # Compare with recent cues near or inside the overlap zone.
            for m_idx in range(len(merged) - 1, -1, -1):
                existing = merged[m_idx]
                if existing["end_ms"] < win_start - 2000:
                    break
                e_start, e_end, e_text = existing["start_ms"], existing["end_ms"], existing["text"]
                overlap_ms = min(e_end, c_end) - max(e_start, c_start)
                if overlap_ms < -1500:
                    continue

                e_norm = _norm_text(e_text)
                sim = SequenceMatcher(None, e_norm, c_norm, autojunk=False).ratio() if (e_norm or c_norm) else 0.0
                contains = (
                    min(len(e_norm), len(c_norm)) >= 6
                    and (e_norm in c_norm or c_norm in e_norm)
                    and overlap_ms >= -800
                )
                if sim >= 0.72 or contains:
                    prev_clipped = e_end >= prev_win_end - 350
                    cur_clean = c_start >= win_start + 350
                    if prev_clipped and cur_clean and len(c_text) >= len(e_text):
                        merged[m_idx] = cue
                    replaced_or_skipped = True
                    break

                # Drop tiny clipped edge fragments at window start when already covered.
                if c_start <= win_start + 300 and c_end <= prev_win_end and overlap_ms >= 200:
                    if c_end <= e_end + 300:
                        replaced_or_skipped = True
                        break

            if not replaced_or_skipped:
                merged.append(cue)

    merged.sort(key=lambda row: (row["start_ms"], row["end_ms"]))
    final_cues: list[dict[str, Any]] = []
    for row in merged:
        start_ms = max(0, int(row["start_ms"]))
        end_ms = min(total_ms, int(row["end_ms"]))
        text = " ".join(str(row["text"]).split()).strip()
        if not text or end_ms <= start_ms:
            continue
        if final_cues and start_ms < final_cues[-1]["end_ms"]:
            prev = final_cues[-1]
            if start_ms - prev["start_ms"] >= 300:
                prev["end_ms"] = start_ms
            else:
                start_ms = prev["end_ms"]
        if end_ms > start_ms:
            final_cues.append({"start_ms": start_ms, "end_ms": end_ms, "text": text})
    return final_cues


def transcribe(
    video: str | os.PathLike[str],
    workdir: str | os.PathLike[str],
    duration: float,
    language: str | None,
    whisper: str | os.PathLike[str],
    model: str | os.PathLike[str],
    gpu: bool,
    names: Any,
    run: Callable[..., str] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Transcribe video audio in 120-180s overlapping windows with whisper.cpp and per-window checkpoints."""
    dur = float(duration)
    if not math.isfinite(dur) or dur <= 0:
        raise ValueError("duration must be a positive number.")

    video_str = os.fspath(Path(video))
    work = Path(workdir)
    work.mkdir(parents=True, exist_ok=True)
    whisper_bin = os.fspath(Path(whisper))
    model_str = os.fspath(Path(model))
    if not whisper_bin.strip() or not model_str.strip():
        raise ValueError("whisper executable and model path must be non-empty.")

    req_lang = language.strip() if isinstance(language, str) else ""
    if not req_lang or req_lang.lower() == "auto":
        req_lang = "auto"

    prompt_text = _format_names_prompt(names)
    total_ms = max(1, int(round(dur * 1000)))
    windows = _plan_windows(dur)
    total_progress = len(windows) * 100

    checkpoint_path = work / "transcribe_checkpoint.json"
    signature = {
        "video": os.path.abspath(video_str),
        "duration_ms": total_ms,
        "language": req_lang,
        "model": os.path.abspath(model_str),
        "window_sec": WINDOW_SEC,
        "overlap_sec": OVERLAP_SEC,
    }

    completed: dict[str, dict[str, Any]] = {}
    detected_lang: str | None = None if req_lang == "auto" else req_lang

    if checkpoint_path.is_file():
        try:
            saved = json.loads(checkpoint_path.read_text(encoding="utf-8-sig"))
            if isinstance(saved, dict) and saved.get("signature") == signature:
                raw_completed = saved.get("completed_windows")
                if isinstance(raw_completed, dict):
                    completed = {str(k): v for k, v in raw_completed.items() if isinstance(v, dict)}
                saved_lang = saved.get("detected_language")
                if req_lang == "auto" and isinstance(saved_lang, str) and saved_lang.strip() and saved_lang != "auto":
                    detected_lang = saved_lang.strip()
        except (OSError, json.JSONDecodeError):
            completed = {}

    ffmpeg_bin = _find_tool("ffmpeg")
    last_done = 0

    for idx, start_sec, end_sec in windows:
        key = str(idx)
        win_start_ms = int(round(start_sec * 1000))
        win_end_ms = min(total_ms, int(round(end_sec * 1000)))

        if key in completed:
            last_done = max(last_done, (idx + 1) * 100)
            _emit_progress(progress, last_done, total_progress, f"Resumed window {idx + 1}/{len(windows)}")
            continue

        _emit_progress(
            progress,
            max(last_done, idx * 100),
            total_progress,
            f"Extracting audio window {idx + 1}/{len(windows)}",
        )

        wav_path = work / f"window_{idx:04d}.wav"
        win_len_sec = max(0.05, end_sec - start_sec)
        ffmpeg_args = [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            f"{win_len_sec:.3f}",
            "-i",
            video_str,
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            os.fspath(wav_path),
        ]
        _invoke_run(run, ffmpeg_args, timeout=300)

        out_prefix = work / f"window_{idx:04d}"
        json_path = work / f"window_{idx:04d}.json"
        win_lang = req_lang if req_lang != "auto" else (detected_lang or "auto")

        whisper_args = [
            whisper_bin,
            "-m",
            model_str,
            "-f",
            os.fspath(wav_path),
            "-l",
            win_lang,
            "-ojf",
            "-of",
            os.fspath(out_prefix),
            "-ml",
            "64",
            "-sow",
            "-pp",
        ]
        if not gpu:
            whisper_args.append("-ng")
        if prompt_text:
            whisper_args.extend(["--prompt", prompt_text])

        stderr_lang: str | None = None

        def handle_whisper_line(line: str) -> None:
            nonlocal last_done, stderr_lang
            lang_match = _DETECTED_LANG_RE.search(line)
            if lang_match:
                stderr_lang = lang_match.group(1).strip()
            prog_match = _PROGRESS_RE.search(line)
            if prog_match:
                pct = min(99, max(0, int(prog_match.group(1))))
                cur_done = min(total_progress, max(last_done, idx * 100 + pct))
                if cur_done > last_done:
                    last_done = cur_done
                    _emit_progress(
                        progress,
                        last_done,
                        total_progress,
                        f"Transcribing window {idx + 1}/{len(windows)} ({pct}%)",
                    )

        _invoke_run(run, whisper_args, timeout=1200, on_line=handle_whisper_line)

        if not json_path.is_file():
            raise RuntimeError(f"whisper.cpp did not produce expected JSON file: {json_path.name}")
        try:
            whisper_data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON from whisper.cpp ({json_path.name}): {exc}") from exc

        if req_lang == "auto" and not detected_lang:
            result_obj = whisper_data.get("result")
            json_lang = result_obj.get("language") if isinstance(result_obj, Mapping) else None
            candidate_lang = json_lang or stderr_lang
            if isinstance(candidate_lang, str) and candidate_lang.strip() and candidate_lang.strip().lower() != "auto":
                detected_lang = candidate_lang.strip()

        cues = _parse_whisper_segments(whisper_data, win_start_ms, win_end_ms, total_ms)
        completed[key] = {"index": idx, "start_ms": win_start_ms, "end_ms": win_end_ms, "cues": cues}
        _write_json_atomic(
            checkpoint_path,
            {
                "signature": signature,
                "detected_language": detected_lang,
                "completed_windows": completed,
            },
        )
        wav_path.unlink(missing_ok=True)

        last_done = max(last_done, (idx + 1) * 100)
        _emit_progress(progress, last_done, total_progress, f"Completed window {idx + 1}/{len(windows)}")

    ordered_records = [completed[str(idx)] for idx, _, _ in windows]
    return _merge_window_cues(ordered_records, total_ms)


def _has_ocr_packages_in_current_env() -> bool:
    return all(importlib.util.find_spec(pkg) is not None for pkg in ("numpy", "cv2", "rapidocr"))


def _find_ocr_python() -> str:
    if _has_ocr_packages_in_current_env():
        return sys.executable

    here = Path(__file__).resolve()
    candidates = [
        here.parent / ".venv" / "Scripts" / "python.exe",
        here.parent / ".venv" / "bin" / "python",
        here.parent.parent / "venv" / "Scripts" / "python.exe",
        here.parent.parent / "venv" / "bin" / "python",
        Path.cwd() / "venv" / "Scripts" / "python.exe",
        Path.cwd() / "venv" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    raise RuntimeError(
        "Burned-subtitle OCR requires numpy, opencv-python (cv2), and rapidocr, "
        "which are not installed in the current Python environment and no sibling venv was found. "
        "Install them with: pip install numpy opencv-python rapidocr"
    )


def _normalize_ocr_items(raw_items: Any, total_ms: int) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list):
        raise RuntimeError("Burned-subtitle OCR output must be a JSON list.")
    items: list[dict[str, Any]] = []
    for row in raw_items:
        if not isinstance(row, Mapping):
            continue
        if "start_ms" in row and "end_ms" in row:
            start_ms = int(row["start_ms"])
            end_ms = int(row["end_ms"])
        elif "start" in row and "end" in row:
            start_ms = int(round(float(row["start"]) * 1000))
            end_ms = int(round(float(row["end"]) * 1000))
        else:
            continue
        text = " ".join(str(row.get("text", "")).split()).strip()
        start_ms = max(0, start_ms)
        end_ms = min(total_ms, end_ms) if total_ms > 0 else end_ms
        if end_ms > start_ms and text:
            items.append({"start_ms": start_ms, "end_ms": end_ms, "text": text})
    return items


def scan_burned(
    video: str | os.PathLike[str],
    workdir: str | os.PathLike[str],
    duration: float,
    run: Callable[..., str] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Scan burned-in subtitles via the optional OCR worker process (context only)."""
    dur = float(duration)
    if not math.isfinite(dur) or dur <= 0:
        raise ValueError("duration must be a positive number.")

    video_str = os.fspath(Path(video))
    work = Path(workdir)
    work.mkdir(parents=True, exist_ok=True)
    total_ms = max(1, int(round(dur * 1000)))

    out_json = work / "burned_ocr.json"
    meta_json = work / "burned_ocr.meta.json"
    meta_signature = {"video": os.path.abspath(video_str), "duration_ms": total_ms}

    if out_json.is_file() and meta_json.is_file():
        try:
            saved_meta = json.loads(meta_json.read_text(encoding="utf-8-sig"))
            if isinstance(saved_meta, dict) and saved_meta.get("signature") == meta_signature:
                cached = _normalize_ocr_items(json.loads(out_json.read_text(encoding="utf-8-sig")), total_ms)
                _emit_progress(progress, total_ms, total_ms, f"Loaded cached burned subtitles ({len(cached)} cues)")
                return cached
        except (OSError, json.JSONDecodeError, RuntimeError):
            pass

    if getattr(sys, "frozen", False):
        worker = [os.fspath(Path(sys.executable).with_name("SubtitleWorkbenchWorker.exe")), "--ocr-worker"]
    else:
        worker = [_find_ocr_python(), os.fspath(Path(__file__).resolve().with_name("scan_text.py"))]
    args = [
        *worker,
        video_str,
        os.fspath(out_json),
        "--ffmpeg",
        _find_tool("ffmpeg"),
    ]

    last_done = 0
    _emit_progress(progress, 0, total_ms, "Scanning burned subtitles")

    def handle_ocr_line(line: str) -> None:
        nonlocal last_done
        match = _OCR_PROGRESS_RE.search(line)
        if match:
            frames = int(match.group(1))
            count = int(match.group(2))
            done_ms = min(total_ms, max(last_done, int(round((frames / 5.0) * 1000))))
            last_done = done_ms
            _emit_progress(
                progress,
                done_ms,
                total_ms,
                f"Scanning burned subtitles ({done_ms / 1000:.0f}s / {dur:.0f}s, {count} cues)",
            )

    stdout = _invoke_run(run, args, timeout=max(900, int(dur * 2) + 120), on_line=handle_ocr_line)

    if out_json.is_file():
        raw_data = json.loads(out_json.read_text(encoding="utf-8-sig"))
    elif stdout.strip():
        raw_data = json.loads(stdout)
    else:
        raise RuntimeError("OCR worker completed without producing output JSON.")

    items = _normalize_ocr_items(raw_data, total_ms)
    _write_json_atomic(meta_json, {"signature": meta_signature, "count": len(items)})
    _emit_progress(progress, total_ms, total_ms, f"Scanned burned subtitles ({len(items)} cues)")
    return items


def scan_screen(
    video: str | os.PathLike[str],
    workdir: str | os.PathLike[str],
    duration: float,
    language: str,
    run: Callable[..., str] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Read text shown in the picture (letters, notes, phone screens, signs) via the OCR worker process."""
    dur = float(duration)
    if not math.isfinite(dur) or dur <= 0:
        raise ValueError("duration must be a positive number.")
    video_str = os.fspath(Path(video))
    work = Path(workdir)
    work.mkdir(parents=True, exist_ok=True)
    total_ms = max(1, int(round(dur * 1000)))
    out_json = work / "screen_ocr.json"
    meta_json = work / "screen_ocr.meta.json"
    signature = {"video": os.path.abspath(video_str), "duration_ms": total_ms, "language": language, "version": 1}
    if out_json.is_file() and meta_json.is_file():
        try:
            if json.loads(meta_json.read_text(encoding="utf-8-sig")).get("signature") == signature:
                cached = _normalize_ocr_items(json.loads(out_json.read_text(encoding="utf-8-sig")), total_ms)
                _emit_progress(progress, total_ms, total_ms, f"Loaded on-screen text ({len(cached)} items)")
                return cached
        except (OSError, json.JSONDecodeError, RuntimeError, AttributeError):
            pass

    if getattr(sys, "frozen", False):
        worker = [os.fspath(Path(sys.executable).with_name("SubtitleWorkbenchWorker.exe")), "--ocr-worker"]
    else:
        worker = [_find_ocr_python(), os.fspath(Path(__file__).resolve().with_name("scan_text.py"))]
    args = [*worker, video_str, os.fspath(out_json), "--screen", "--language", language, "--ffmpeg", _find_tool("ffmpeg")]
    last_done = 0
    _emit_progress(progress, 0, total_ms, "Reading on-screen text")

    def handle_line(line: str) -> None:
        nonlocal last_done
        match = _SCREEN_PROGRESS_RE.search(line)
        if match:
            frames, found = int(match.group(1)), int(match.group(2))
            done_ms = min(total_ms, max(last_done, frames * 2000))  # the worker samples a frame every 2 s
            last_done = done_ms
            _emit_progress(progress, done_ms, total_ms,
                           f"Reading on-screen text ({done_ms / 1000:.0f}s / {dur:.0f}s, {found} with text)")

    _invoke_run(run, args, timeout=max(900, int(dur * 2) + 120), on_line=handle_line)
    if not out_json.is_file():
        raise RuntimeError("The on-screen text scan finished without producing output.")
    items = _normalize_ocr_items(json.loads(out_json.read_text(encoding="utf-8-sig")), total_ms)
    _write_json_atomic(meta_json, {"signature": signature, "count": len(items)})
    _emit_progress(progress, total_ms, total_ms, f"Read on-screen text ({len(items)} items)")
    return items

"""Worker script to scan burned-in subtitles via FFmpeg and RapidOCR.

Scales and pads arbitrary input resolutions into a 1280x720 canvas, crops the
bottom subtitle band, detects changed text masks, and OCRs each event.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import subprocess
import sys
from pathlib import Path

FPS = 5
FRAME_W = 1280
FRAME_H = 720
CROP_H = 200
CROP_Y0 = 520


def _import_ocr_deps():
    missing: list[tuple[str, str]] = []
    np_mod = cv2_mod = rapidocr_cls = None
    try:
        import numpy as np_mod  # type: ignore[no-redef]
    except ImportError:
        missing.append(("numpy", "numpy"))
    try:
        import cv2 as cv2_mod  # type: ignore[no-redef]
    except ImportError:
        missing.append(("cv2", "opencv-python"))
    try:
        from rapidocr import RapidOCR as rapidocr_cls  # type: ignore[no-redef]
    except ImportError:
        missing.append(("rapidocr", "rapidocr"))
    if missing:
        mod_names = ", ".join(mod for mod, _ in missing)
        pip_names = " ".join(pkg for _, pkg in missing)
        raise RuntimeError(
            f"Missing OCR dependencies ({mod_names}). "
            f"Install them into the OCR environment with: pip install {pip_names}"
        )
    return np_mod, cv2_mod, rapidocr_cls


def _read_exact(stream, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _text_mask(np, cv2, gray, kernel):
    white = gray > 210
    dark = cv2.dilate((gray < 70).astype(np.uint8), kernel) > 0
    return (white & dark).astype(np.uint8)


def _line_boxes(np, mask):
    rows = mask.sum(1) > 4
    boxes: list[tuple[int, int, int, int]] = []
    y = 0
    while y < CROP_H:
        if rows[y]:
            start = y
            while y < CROP_H and rows[y]:
                y += 1
            if 18 <= y - start <= 70:
                cols = np.nonzero(mask[start:y].sum(0) > 0)[0]
                if len(cols) and int(cols[-1] - cols[0]) > 20:
                    boxes.append((start, y, int(cols[0]), int(cols[-1])))
        y += 1
    return boxes


def _ocr_boxes(cv2, engine, gray, boxes: list[tuple[int, int, int, int]]) -> tuple[str, float]:
    parts: list[str] = []
    scores: list[float] = []
    for y0, y1, x0, x1 in boxes:
        crop = gray[max(0, y0 - 8):min(CROP_H, y1 + 8), max(0, x0 - 12):min(FRAME_W, x1 + 12)]
        result = engine(cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False)
        txts = getattr(result, "txts", None)
        res_scores = getattr(result, "scores", None)
        if txts and res_scores and isinstance(txts[0], str) and txts[0].strip():
            parts.append(" ".join(txts[0].split()))
            scores.append(float(res_scores[0]))
    return " ".join(parts), (min(scores) if scores else 0.0)


def scan_video(video: str, out_json: Path, *, fps: int = FPS, ffmpeg: str = "ffmpeg") -> list[dict]:
    np, cv2, RapidOCR = _import_ocr_deps()
    engine = RapidOCR()
    kernel = np.ones((5, 5), np.uint8)

    vf = (
        f"fps={fps},"
        f"scale={FRAME_W}:{FRAME_H}:force_original_aspect_ratio=decrease,"
        f"pad={FRAME_W}:{FRAME_H}:(ow-iw)/2:(oh-ih)/2:black,"
        f"crop={FRAME_W}:{CROP_H}:0:{CROP_Y0},"
        "format=gray"
    )
    cmd = [ffmpeg, "-v", "error", "-i", video, "-vf", vf, "-f", "rawvideo", "-"]
    popen_opts = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    frame_bytes = FRAME_W * CROP_H

    events: list[dict] = []
    cur: dict | None = None
    prev_mask = None
    frame_idx = 0

    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=max(frame_bytes * 4, 1024 * 1024),
        **popen_opts,
    ) as proc:
        assert proc.stdout is not None and proc.stderr is not None
        while True:
            buf = _read_exact(proc.stdout, frame_bytes)
            if len(buf) < frame_bytes:
                break
            gray = np.frombuffer(buf, np.uint8).reshape(CROP_H, FRAME_W)
            t_sec = frame_idx / fps
            mask = _text_mask(np, cv2, gray, kernel)
            boxes = _line_boxes(np, mask) if int(mask.sum()) > 300 else []
            has_text = bool(boxes)

            changed = True
            if prev_mask is not None and has_text and cur is not None:
                inter = int((mask & prev_mask).sum())
                uni = int((mask | prev_mask).sum())
                changed = uni == 0 or (inter / uni) < 0.55

            if not has_text:
                if cur is not None:
                    cur["end"] = t_sec
                    events.append(cur)
                    cur = None
            elif changed:
                if cur is not None:
                    cur["end"] = t_sec
                    events.append(cur)
                txt, score = _ocr_boxes(cv2, engine, gray, boxes)
                cur = {"start": t_sec, "end": t_sec, "text": txt, "score": score} if txt else None

            prev_mask = mask
            frame_idx += 1
            if frame_idx % (fps * 5) == 0:
                print(f"OCR_PROGRESS {frame_idx} {len(events)}", file=sys.stderr, flush=True)

        stderr_bytes = proc.stderr.read()
        returncode = proc.wait()
        if returncode != 0:
            detail = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg exited with code {returncode}: {detail}")

    if cur is not None:
        cur["end"] = frame_idx / fps
        events.append(cur)

    # Merge consecutive events with near-identical text (flicker / OCR jitter).
    merged: list[dict] = []
    for ev in events:
        if (
            merged
            and ev["start"] - merged[-1]["end"] <= 0.6
            and difflib.SequenceMatcher(None, ev["text"].lower(), merged[-1]["text"].lower()).ratio() > 0.8
        ):
            last = merged[-1]
            last["end"] = ev["end"]
            if ev["score"] > last["score"]:
                last["text"], last["score"] = ev["text"], ev["score"]
            continue
        merged.append(ev)

    items: list[dict] = []
    for ev in merged:
        if ev["end"] - ev["start"] < 0.3 or ev["score"] <= 0.6:
            continue
        start_ms = int(round(ev["start"] * 1000))
        end_ms = int(round(ev["end"] * 1000))
        text = " ".join(str(ev["text"]).split()).strip()
        if end_ms > start_ms and text:
            items.append({"start_ms": start_ms, "end_ms": end_ms, "text": text})

    out_json.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_json.with_name(out_json.name + ".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out_json)
    print(f"OCR_PROGRESS {frame_idx} {len(items)}", file=sys.stderr, flush=True)
    return items


# ── On-screen text: letters, notes, phone screens, signs ─────────────────────────────────────────

SCREEN_W, SCREEN_H = 1280, 720
SCREEN_FPS = 0.5  # letters, notes, and phone screens stay up longer than 2 s
SCREEN_TOP = int(SCREEN_H * 0.78)  # below this line sit burned-in subtitles, read by scan_video instead
SCREEN_RECHECK = 4.0  # seconds: re-read a still shot this often, in case text appears without a cut
SCREEN_CHANGE = 7.0  # mean grey-level change on a thumbnail that counts as a new picture
STATIC_SHARE = 0.15  # a line seen in more of the read frames than this is a logo or watermark

# Recognition model by the script of the spoken language. Latin covers Turkish ğ/ş/ı and most of Europe.
SCRIPT_LANGS = {
    "cyrillic": {"ru", "uk", "bg", "sr", "mk", "be", "kk", "ky", "mn", "tg"},
    "arabic": {"ar", "fa", "ur", "ps", "ug"},
    "korean": {"ko"},
    "ch": {"zh", "ja"},
}


def _screen_engine(RapidOCR, language: str):
    from rapidocr import LangRec, ModelType, OCRVersion

    script = next((name for name, langs in SCRIPT_LANGS.items() if language in langs), "latin")
    params = {
        "Global.use_cls": False,
        "Global.log_level": "error",
        # The default upscales the short side to 736 px; capping the long side keeps detection fast.
        "Det.limit_type": "max",
        "Det.limit_side_len": 640,
    }
    if script != "ch":
        params.update({"Rec.lang_type": getattr(LangRec, script.upper()), "Rec.ocr_version": OCRVersion.PPOCRV5,
                       "Rec.model_type": ModelType.MOBILE})
    return RapidOCR(params=params)


def _norm(text: str) -> str:
    return " ".join("".join(ch for ch in text.casefold() if ch.isalnum() or ch.isspace()).split())


def scan_screen(video: str, out_json: Path, *, fps: float = SCREEN_FPS, ffmpeg: str = "ffmpeg", language: str = "") -> list[dict]:
    """Read text shown in the picture outside the subtitle band, such as letters, notes, and phone screens.

    Reads a frame when the picture changes or every few seconds of a still shot, groups repeated readings
    into timed events, and drops lines that stay on screen through much of the video (logos, watermarks).
    """
    np, cv2, RapidOCR = _import_ocr_deps()
    engine = _screen_engine(RapidOCR, (language or "").split("-")[0].lower())
    vf = (
        f"fps={fps},"
        f"scale={SCREEN_W}:{SCREEN_H}:force_original_aspect_ratio=decrease,"
        f"pad={SCREEN_W}:{SCREEN_H}:(ow-iw)/2:(oh-ih)/2:black"
    )
    cmd = [ffmpeg, "-v", "error", "-i", video, "-vf", vf, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    popen_opts = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    frame_bytes = SCREEN_W * SCREEN_H * 3

    readings: list[tuple[float, list[tuple[str, float, float, float]]]] = []  # time, [(text, score, y, x)]
    last_thumb = None
    last_read = -1e9
    frame_idx = 0
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=frame_bytes, **popen_opts) as proc:
        assert proc.stdout is not None and proc.stderr is not None
        while True:
            buf = _read_exact(proc.stdout, frame_bytes)
            if len(buf) < frame_bytes:
                break
            t_sec = frame_idx / fps
            frame_idx += 1
            frame = np.frombuffer(buf, np.uint8).reshape(SCREEN_H, SCREEN_W, 3)
            thumb = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (64, 36), interpolation=cv2.INTER_AREA).astype(np.int16)
            changed = last_thumb is None or float(np.abs(thumb - last_thumb).mean()) >= SCREEN_CHANGE
            if not changed and t_sec - last_read < SCREEN_RECHECK:
                continue
            last_thumb, last_read = thumb, t_sec
            result = engine(np.ascontiguousarray(frame[:SCREEN_TOP]))
            lines = []
            for text, score, box in zip(result.txts or (), result.scores or (), result.boxes if result.boxes is not None else ()):
                clean = " ".join(str(text).split())
                if score >= 0.8 and sum(ch.isalpha() for ch in clean) >= 3:
                    lines.append((clean, float(score), float(box[0][1]), float(box[0][0])))
            readings.append((t_sec, lines))
            if frame_idx % 30 == 0:
                print(f"SCREEN_PROGRESS {frame_idx} {sum(1 for _, found in readings if found)}", file=sys.stderr, flush=True)
        stderr_bytes = proc.stderr.read()
        if proc.wait() != 0:
            raise RuntimeError(f"ffmpeg exited with code {proc.returncode}: {stderr_bytes.decode('utf-8', errors='replace').strip()}")

    # Lines present in a large share of the read frames are channel logos, clocks, or watermarks.
    seen: dict[str, int] = {}
    for _, lines in readings:
        for key in {_norm(text) for text, *_ in lines}:
            seen[key] = seen.get(key, 0) + 1
    static = {key for key, count in seen.items() if len(readings) >= 20 and count / len(readings) > STATIC_SHARE}

    events: list[dict] = []
    for index, (t_sec, lines) in enumerate(readings):
        kept = sorted((line for line in lines if _norm(line[0]) not in static), key=lambda line: (round(line[2] / 12), line[3]))
        text = " | ".join(line[0] for line in kept)  # line breaks do not survive later clean-up
        until = readings[index + 1][0] if index + 1 < len(readings) else frame_idx / fps
        if not text:
            continue
        score = min(line[1] for line in kept)
        last = events[-1] if events else None
        if last and t_sec - last["end"] <= 1.5 and difflib.SequenceMatcher(None, _norm(text), _norm(last["text"])).ratio() > 0.7:
            last["end"] = until
            if len(text) > len(last["text"]) or score > last["score"]:
                last["text"], last["score"] = text, max(score, last["score"])
            continue
        events.append({"start": t_sec, "end": until, "text": text, "score": score})

    items = [
        {"start_ms": int(round(ev["start"] * 1000)), "end_ms": int(round(ev["end"] * 1000)), "text": ev["text"]}
        for ev in events if ev["end"] > ev["start"]
    ]
    out_json.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_json.with_name(out_json.name + ".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out_json)
    print(f"SCREEN_PROGRESS {frame_idx} {len(items)}", file=sys.stderr, flush=True)
    return items


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan burned-in subtitles, or other on-screen text, from video.")
    parser.add_argument("video", help="Input video path")
    parser.add_argument("out_json", type=Path, help="Output JSON path")
    parser.add_argument("--fps", type=float, default=None, help="Sample frames per second")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable")
    parser.add_argument("--screen", action="store_true", help="Read on-screen text outside the subtitle band")
    parser.add_argument("--language", default="", help="Spoken language code, to pick the text recognition model")
    args = parser.parse_args(argv)
    try:
        if args.screen:
            scan_screen(args.video, args.out_json, fps=args.fps or SCREEN_FPS, ffmpeg=args.ffmpeg, language=args.language)
            return 0
        scan_video(args.video, args.out_json, fps=int(args.fps or FPS), ffmpeg=args.ffmpeg)
    except Exception as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

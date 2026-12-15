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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan burned-in subtitles from video.")
    parser.add_argument("video", help="Input video path")
    parser.add_argument("out_json", type=Path, help="Output JSON path")
    parser.add_argument("--fps", type=int, default=FPS, help="Sample frames per second")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable")
    args = parser.parse_args(argv)
    try:
        scan_video(args.video, args.out_json, fps=args.fps, ffmpeg=args.ffmpeg)
    except Exception as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

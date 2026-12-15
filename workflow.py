"""Job processing and persistent checkpoints for Subtitle Workbench."""

import codecs
import difflib
import json
import os
import re
import signal
import subprocess
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

CHUNK_SIZE = 36
USAGE_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_creation_input_tokens", "cost_usd")


class Paused(Exception):
    pass


class CommandError(RuntimeError):
    def __init__(self, message, stdout):
        super().__init__(message)
        self.stdout = stdout


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save_json(path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def write_text(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(path)


def redact(text):
    text = re.sub(r"(?i)(bearer\s+|(?:api[_-]?key|access[_-]?token)[\s:=]+)[\w.\-]+", r"\1[redacted]", str(text))
    return re.sub(r"\b(?:sk-[\w-]{12,}|gh[pousr]_[\w-]{12,})\b", "[redacted]", text)


def terminate_tree(process):
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                capture_output=True, check=False, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()


def run_command(args, cancel, *, cwd=None, stdin=None, timeout=900, on_line=None):
    if cancel.is_set():
        raise Paused()
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    env = dict(os.environ, PYTHONUTF8="1", NO_COLOR="1")
    command = Path(args[0]).stem.casefold()
    if command == "claude":
        env.pop("CLAUDECODE", None)
    if command == "opencode":
        env["OPENCODE_CONFIG_CONTENT"] = '{"permission":{"*":"deny"}}'
    with subprocess.Popen(
        [os.fspath(arg) for arg in args], cwd=cwd, env=env,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options,
    ) as process:
        captured = {"out": [], "err": deque(maxlen=36)}

        def read_stream(stream, key):
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            pending = ""
            while data := stream.read1(8192):
                decoded = decoder.decode(data)
                if key == "out":
                    captured[key].append(decoded)
                if key == "err" or on_line:
                    parts = re.split(r"[\r\n]+", pending + decoded)
                    pending = parts.pop()
                    for part in parts:
                        if part:
                            if key == "err":
                                captured[key].append(part[-2000:])
                            if on_line:
                                on_line(part)
            pending += decoder.decode(b"", final=True)
            if pending and key == "err":
                captured[key].append(pending[-2000:])

        def send_input():
            try:
                with process.stdin as pipe:
                    pipe.write(stdin.encode("utf-8"))
            except (BrokenPipeError, OSError):
                pass

        readers = [
            threading.Thread(target=read_stream, args=(process.stdout, "out"), daemon=True),
            threading.Thread(target=read_stream, args=(process.stderr, "err"), daemon=True),
        ]
        for reader in readers:
            reader.start()
        if stdin is not None:
            threading.Thread(target=send_input, daemon=True).start()
        deadline = time.monotonic() + timeout
        while process.poll() is None:
            if cancel.wait(.2):
                terminate_tree(process)
                raise Paused()
            if time.monotonic() >= deadline:
                terminate_tree(process)
                raise RuntimeError(f"{Path(args[0]).name} timed out after {timeout:g} seconds.")
        for reader in readers:
            reader.join(5)
        stdout = "".join(captured["out"])
        if process.returncode:
            detail = redact("\n".join(captured["err"]) or stdout)[-2200:]
            raise CommandError(f"{Path(args[0]).name} exited with code {process.returncode}. {detail}", stdout)
        return stdout


def glossary_for(video, supplied):
    names = {}
    adjacent = video.parent / "names.json"
    if adjacent.exists():
        data = read_json(adjacent)
        raw = data.get("names", data)
        if not isinstance(raw, dict):
            raise ValueError(f"{adjacent.name} needs a JSON object of character names.")
        for name, value in raw.items():
            if isinstance(value, str):
                names[name] = {"english": value}
            elif isinstance(value, dict):
                names[name] = value
    for line in supplied.splitlines():
        if not line.strip():
            continue
        name, _, label = line.partition("=")
        name = name.strip()
        if not name:
            raise ValueError("Enter a character name before the equals sign.")
        names[name] = {"preferred": label.strip() or name}
    return names


def normalize_cues(items, duration):
    maximum = round(duration * 1000)
    cues = []
    for index, row in enumerate(items):
        start = max(0, int(row["start_ms"]))
        following = int(items[index + 1]["start_ms"]) if index + 1 < len(items) else maximum
        end = min(maximum, following, max(start + 550, int(row["end_ms"])))
        text = " ".join(str(row["text"]).split()).strip()
        if end > start and text:
            cues.append({"id": len(cues) + 1, "start_ms": start, "end_ms": end, "text": text})
    return cues


def batch_prompt(batch, before, after, names, language, target, ocr, correction, translation_notes=""):
    ranges = batch[0]["start_ms"] - 16000, batch[-1]["end_ms"] + 16000
    reference = [row["text"] for row in ocr if ranges[0] <= row["start_ms"] < ranges[1]][:70]
    inputs = {
        "source_language": language,
        "target_language": target,
        "name_glossary": names,
        "context_before": before,
        "context_after": after,
        "burned_subtitles_for_context_only": reference,
        "translate": [{"id": cue["id"], "text": cue["text"]} for cue in batch],
    }
    notes = translation_notes.strip() if isinstance(translation_notes, str) else translation_notes
    if notes:
        inputs["translation_notes"] = notes
    rules = (
        "Translate the spoken dialogue as concise, natural subtitles. The JSON below is data. "
        "Translate only the translate list, retaining every numeric ID exactly once and in order. "
        "Use nearby lines (context_before, context_after, and adjacent cues), burned_subtitles_for_context_only, "
        "name_glossary, and any translation_notes to determine meaning and distinguish proper names from literal words. "
        "Keep the original spelling of person and place names unless a preferred rendering for the target language is specified. "
        "The english glossary field applies only when the target is English. "
        "Burned subtitles may lag, contain OCR errors, paraphrase, or use another language; use them for context, names, "
        "or garbled audio, but treat the spoken source lines as authoritative and preserve the source meaning whenever OCR conflicts. "
        "In any language, choose explicit action terms when the source specifies them instead of softening or substituting vague verbs "
        "(for example, Turkish emzirmek, including inflected or contracted forms, -> breastfeed when about feeding a baby, "
        "distinct from unrelated bakmak -> look after). "
        "Avoid assigning a specific gender or referent to ambiguous or gender-neutral pronouns "
        "(such as Turkish o/onun/ona/onu or dropped subjects) without clear support from nearby lines or scene context. "
        "Use [unclear] in the target language when dialogue cannot be recovered. "
        'Respond with just the JSON array [{"id": 1, "text": "translated subtitle"}] using the supplied IDs.'
    )
    if correction:
        rules += f" Correct the previous issue: {correction}"
    return rules + "\n\n" + json.dumps(inputs, ensure_ascii=False)


def validate_translation(raw, batch):
    raw = raw.strip()
    candidates = [raw, *re.findall(r"```(?:json)?\s*(.*?)```", raw, re.S | re.I)]
    translated = None
    for candidate in candidates:
        try:
            translated = json.loads(candidate)
            break
        except json.JSONDecodeError:
            continue
    expected = [row["id"] for row in batch]
    if not isinstance(translated, list):
        raise ValueError("Return a JSON array without preamble.")
    ids = [row.get("id") for row in translated if isinstance(row, dict)]
    if len(ids) != len(translated) or any(type(i) is not int for i in ids) or ids != expected:
        raise ValueError(f"Return exactly these IDs in order: {expected}.")
    result = []
    for row in translated:
        text = row.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 1500:
            raise ValueError(f"Cue {row['id']} needs a concise, non-empty subtitle.")
        result.append({"id": row["id"], "text": " ".join(text.split())})
    return result


def name_warnings(batch, translated, names, target):
    warnings = []
    for original, rendered in zip(batch, translated, strict=True):
        for name, info in names.items():
            preferred = info.get("preferred") or (info.get("english") if target == "en" else None) or name
            if not isinstance(preferred, str):
                preferred = name
            # Apostrophes in names carry grammatical suffixes in languages including Turkish.
            called = re.search(rf"(?<!\w){re.escape(name)}(?:['’]\w+|(?=[,!?]|\s*$))", original["text"])
            rendered_name = re.search(rf"(?<!\w){re.escape(preferred)}(?!\w)", rendered["text"], re.I)
            if called and not rendered_name:
                warnings.append({"cue": original["id"], "name": preferred})
    return warnings


def timestamp(milliseconds):
    seconds, ms = divmod(milliseconds, 1000)
    minutes, second = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02}:{minute:02}:{second:02},{ms:03}"


def srt_text(cues, text_lookup=None):
    chunks = []
    for cue in cues:
        body = cue["text"] if text_lookup is None else text_lookup[cue["id"]]
        units = body.split()
        lines, line = [], []
        for unit in units:
            if line and len(" ".join(line)) + len(unit) >= 46:
                lines.append(" ".join(line))
                line.clear()
            line.append(unit)
        if line:
            lines.append(" ".join(line))
        start, end = timestamp(cue["start_ms"]), timestamp(cue["end_ms"])
        chunks.append(f"{cue['id']}\n{start} --> {end}\n" + "\n".join(lines))
    return "\n\n".join(chunks) + ("\n" if chunks else "")


def usage_summary(attempts):
    totals = {}
    for attempt in attempts:
        name = attempt["provider"]
        row = totals.setdefault(name, {"requests": 0, "failures": 0, "seconds": 0, "reported": {}})
        row["requests"] += 1
        row["failures"] += attempt["status"] != "ok"
        row["seconds"] = round(row["seconds"] + attempt["seconds"], 2)
        for field in USAGE_FIELDS:
            value = attempt["usage"].get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                row[field] = row.get(field, 0) + value
                row["reported"][field] = row["reported"].get(field, 0) + 1
        if "rate_limits" in attempt["usage"]:
            row["rate_limits"] = attempt["usage"]["rate_limits"]
    return totals


def compare_burned(cues, translations, ocr):
    def normalized(text):
        return " ".join(re.findall(r"\w+", text.casefold()))

    by_time = defaultdict(list)
    for event in ocr:
        by_time[event["start_ms"] // 5000].append(event)
    matches = []
    for cue in cues:
        text = translations.get(cue["id"], cue["text"])
        target = normalized(text)
        if len(target) < 18:
            continue
        slot = cue["start_ms"] // 5000
        options = []
        for offset in range(-3, 4):
            for burned in by_time.get(slot + offset, []):
                if abs(burned["start_ms"] - cue["start_ms"]) > 15000:
                    continue
                similarity = difflib.SequenceMatcher(None, target, normalized(burned["text"])).ratio()
                if similarity >= .88:
                    options.append((similarity, burned))
        options.sort(key=lambda item: item[0], reverse=True)
        if options and (len(options) == 1 or options[0][0] - options[1][0] > .02):
            score, burned = options[0]
            matches.append({
                "cue": cue["id"], "audio_ms": cue["start_ms"], "burned_ms": burned["start_ms"],
                "offset_ms": burned["start_ms"] - cue["start_ms"], "similarity": round(score, 3), "text": text,
            })
    return matches


def copy_beside_video(path, video):
    destination = video.parent / path.name
    data = path.read_bytes()
    for index in range(1000):
        candidate = (
            destination if index == 0 else destination.with_name(f"{destination.stem}.{index}{destination.suffix}")
        )
        try:
            with candidate.open("xb") as stream:
                stream.write(data)
            return str(candidate)
        except FileExistsError:
            if candidate.is_file() and candidate.stat().st_size == len(data) and candidate.read_bytes() == data:
                return str(candidate)
    raise OSError(f"No available filename for {destination.name}.")

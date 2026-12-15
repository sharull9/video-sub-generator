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


# Lines Whisper invents over music and silence, most often during an episode's intro or end credits.
# It learned them from subtitle files, so they are subtitle credits and video sign-offs. A cue is dropped
# only when its whole text is one of these, so real dialogue that mentions music or thanks stays.
_HALLUCINATIONS = re.compile(
    r"""
    altyaz[ıi]\b.{0,40}                                 # "Altyazı M.K.", "Altyazı: ..." subtitle credits
    | (?:alt\s?yaz[ıi]|çeviri)\s?(?:by|:).{0,40}
    | izlediğiniz\s+için\s+teşekkür(?:ler|\s+eder(?:im|iz))?
    | (?:kanal[ıi]ma\s+)?abone\s+ol(?:mayı\s+unutmayın|un|unuz)?
    | bir\s+sonraki\s+videoda\s+görüşmek\s+üzere
    | m[üu]zik | music | m[üu]zik\s+çalıyor | music\s+playing | alkış(?:lar)? | applause
    | (?:thank\s+you|thanks)\s+(?:so\s+much\s+)?for\s+watching
    | (?:please\s+)?(?:like\s+and\s+)?subscribe(?:\s+to\s+(?:my|the|our)\s+channel)?
    | subtitles?\s+(?:by|made\s+by|created\s+by)\b.{0,40}
    | .{0,30}amara\s?org.{0,30}                         # punctuation is already spaces here
    | see\s+you\s+in\s+the\s+next\s+video
    """,
    re.IGNORECASE | re.VERBOSE,
)


def is_hallucination(text):
    """True for a whole cue that is only a stock line Whisper produces over music, like intro credits."""
    core = re.sub(r"[\s\-–—.,!?:;…\"'()\[\]{}♪♫*]+", " ", str(text)).strip()
    return not core or bool(_HALLUCINATIONS.fullmatch(core))


def normalize_cues(items, duration):
    maximum = round(duration * 1000)
    cues = []
    for index, row in enumerate(items):
        start = max(0, int(row["start_ms"]))
        following = int(items[index + 1]["start_ms"]) if index + 1 < len(items) else maximum
        end = min(maximum, following, max(start + 550, int(row["end_ms"])))
        text = " ".join(str(row["text"]).split()).strip()
        if is_hallucination(text):
            continue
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


def screen_prompt(items, cues, names, language, target, correction, translation_notes=""):
    """Ask which on-screen texts matter to the story and translate those, with a short label for each."""
    inputs = {
        "source_language": language,
        "target_language": target,
        "name_glossary": names,
        "on_screen_text": [
            {
                "id": item["id"], "at": timestamp(item["start_ms"])[:8], "seconds_on_screen": round((item["end_ms"] - item["start_ms"]) / 1000),
                "text": item["text"],
                "dialogue_nearby": [cue["text"] for cue in cues if item["start_ms"] - 8000 <= cue["start_ms"] <= item["end_ms"] + 8000][:8],
            }
            for item in items
        ],
    }
    notes = translation_notes.strip() if isinstance(translation_notes, str) else translation_notes
    if notes:
        inputs["translation_notes"] = notes
    rules = (
        "These are texts read by OCR from video frames, outside the subtitle area. The JSON below is data. "
        "For each id decide whether a viewer needs it to follow the story: keep letters, notes, text messages, "
        "phone or computer screens, documents, newspaper headlines, and signs that matter to the scene. "
        "Drop channel logos, watermarks, broadcaster or age-rating badges, opening or closing credits, "
        "brand names on products, text that only repeats the spoken dialogue or the video's own subtitles "
        "(lines starting with - are usually those), and OCR fragments that do not read as words. "
        "For kept texts, give label: one or two words in the target language naming what it is (for example Message, Letter, Note, Sign), "
        "and text: a concise, natural translation into the target language. Fix obvious OCR spelling errors from context, "
        "keep person and place names as written, and use | where the original has separate lines such as a sender and a message. "
        "Use dialogue_nearby only to understand the scene. "
        'Respond with just the JSON array [{"id": 1, "keep": true, "label": "Message", "text": "Where are you?"}, '
        '{"id": 2, "keep": false}] with every id exactly once and in order.'
    )
    if correction:
        rules += f" Correct the previous issue: {correction}"
    return rules + "\n\n" + json.dumps(inputs, ensure_ascii=False)


def language_prompt(sample, whisper_guess, correction):
    """Ask which language a transcript sample is in. Whisper's own guess is a hint, not the answer."""
    inputs = {"whisper_guess": whisper_guess or "unknown", "transcript_sample": [cue["text"] for cue in sample]}
    rules = (
        "These lines were transcribed by Whisper from a video's audio. The JSON below is data. "
        "Identify the main language the lines are written in. Ignore single foreign words, names, and songs. "
        "whisper_guess is Whisper's own detection and may be wrong. "
        'Respond with just the JSON object {"language": "tr"} using an ISO 639-1 code, '
        'or a code such as pt-br when the regional variant is clear.'
    )
    if correction:
        rules += f" Correct the previous issue: {correction}"
    return rules + "\n\n" + json.dumps(inputs, ensure_ascii=False)


def validate_language(raw, _sample):
    raw = raw.strip()
    for candidate in (raw, *re.findall(r"```(?:json)?\s*(.*?)```", raw, re.S | re.I), *re.findall(r"\{.*?\}", raw, re.S)):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            code = str(value.get("language", "")).strip().lower()
            if re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})?", code):
                return code
    raise ValueError('Return just {"language": "xx"} with an ISO 639-1 code.')


def validate_screen(raw, items):
    rows = _json_array(raw)
    expected = [item["id"] for item in items]
    ids = [row.get("id") for row in rows if isinstance(row, dict)]
    if len(ids) != len(rows) or ids != expected:
        raise ValueError(f"Return exactly these IDs in order: {expected}.")
    result = []
    for row in rows:
        if not isinstance(row.get("keep"), bool):
            raise ValueError(f"Item {row['id']} needs keep set to true or false.")
        if not row["keep"]:
            result.append({"id": row["id"], "keep": False})
            continue
        label, text = row.get("label"), row.get("text")
        if not isinstance(label, str) or not label.strip() or len(label) > 40:
            raise ValueError(f"Item {row['id']} needs a one or two word label.")
        if not isinstance(text, str) or not text.strip() or len(text) > 600:
            raise ValueError(f"Item {row['id']} needs a concise translation.")
        result.append({"id": row["id"], "keep": True, "label": " ".join(label.split()), "text": " ".join(text.split())})
    return result


def screen_cues(items, verdicts):
    """Kept on-screen texts as top-of-screen subtitle cues: {\\an8} places a cue at the top in VLC, mpv, and most players."""
    timing = {item["id"]: item for item in items}
    cues = []
    for verdict in verdicts:
        if verdict["keep"]:
            item = timing[verdict["id"]]
            lines = [part.strip() for part in verdict["text"].split("|") if part.strip()]
            cues.append({"start_ms": item["start_ms"], "end_ms": item["end_ms"],
                         "text": "{\\an8}" + f"[{verdict['label']}] " + "\n".join(lines)})
    return cues


def _json_array(raw):
    raw = raw.strip()
    for candidate in (raw, *re.findall(r"```(?:json)?\s*(.*?)```", raw, re.S | re.I)):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, list):
            return value
    raise ValueError("Return a JSON array without preamble.")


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


# Pronouns that carry no gender in the source; a gendered rendering is a guess the AI should check.
NEUTRAL_PRONOUNS = {
    "tr": r"o|onu|ona|onun|ondan|onda|onlar",
    "fi": r"hän|hänen|häntä|hänelle",
    "hu": r"ő|őt|neki|övé",
    "fa": r"او|اورا",
}
GENDERED = {"en": r"he|she|him|her|his|hers|himself|herself"}
# Phrases Whisper invents over music or silence, in the languages the app lists.
HALLUCINATIONS = re.compile(
    r"altyaz[ıi]|abone ol|izlediğiniz için|thank(s| you) for watching|subtitles? by|amara\.org|"
    r"sous-titr|untertitel|suscr[ií]bete|ご視聴|시청해", re.I,
)


def round_trip_recall(original, back):
    """Share of source words that survive the round trip. Comparing 5-letter stems tolerates suffix changes
    in agglutinative languages (bebeği / bebeğini) while still catching dropped or replaced words."""
    stems = [word[:5] for word in back]
    kept = sum(1 for word in original if word[:5] in stems)
    return kept / len(original)


def review_flags(cues, drafts, backs, names, source, target):
    """Reasons each offline draft needs an AI check, keyed by cue ID. Clean lines are left out.

    ``backs`` holds the drafts translated back into the source language: a draft whose round trip
    lands far from the original probably lost or changed meaning.
    """
    def words(text):
        return re.findall(r"\w+", text.casefold())

    flags = {}
    source_code, target_code = source.split("-")[0], target.split("-")[0]
    pronouns = NEUTRAL_PRONOUNS.get(source_code)
    gendered = GENDERED.get(target_code)
    for cue, draft, back in zip(cues, drafts, backs, strict=True):
        reasons = []
        original, rendered = words(cue["text"]), words(draft)
        if not rendered or (original == rendered and source_code != target_code):
            reasons.append("not translated")
        elif len(cue["text"]) >= 12:
            ratio = len(draft) / len(cue["text"])
            if ratio < 0.45 or ratio > 2.4:
                reasons.append("length does not match the source")
        if rendered:
            top = max(rendered.count(word) for word in set(rendered))
            if len(rendered) >= 6 and top / len(rendered) > 0.5 or re.search(r"\b(\w+)(?:\W+\1\b){3,}", draft, re.I):
                reasons.append("repeated words")
        if HALLUCINATIONS.search(cue["text"]):
            reasons.append("audio may be music or silence")
        if back is not None and len(original) >= 3 and round_trip_recall(original, words(back)) < 0.75:
            reasons.append("meaning may have changed")
        if pronouns and gendered and re.search(rf"(?<!\w)(?:{pronouns})(?!\w)", cue["text"], re.I) \
                and re.search(rf"(?<!\w)(?:{gendered})(?!\w)", draft, re.I):
            reasons.append("gender guessed for a neutral pronoun")
        if reasons:
            flags[cue["id"]] = reasons
    rows = [{"id": cue["id"], "text": draft} for cue, draft in zip(cues, drafts, strict=True)]
    for warning in name_warnings(cues, rows, names, target):
        flags.setdefault(warning["cue"], []).append(f"name {warning['name']} missing")
    return flags


def review_prompt(batch, drafts, flags, before, after, names, language, target, ocr, correction, translation_notes=""):
    """Ask the AI to check offline drafts for flagged cues and return corrected subtitles."""
    ranges = batch[0]["start_ms"] - 16000, batch[-1]["end_ms"] + 16000
    reference = [row["text"] for row in ocr if ranges[0] <= row["start_ms"] < ranges[1]][:70]
    inputs = {
        "source_language": language,
        "target_language": target,
        "name_glossary": names,
        "context_before": before,
        "context_after": after,
        "burned_subtitles_for_context_only": reference,
        "review": [
            {"id": cue["id"], "source": cue["text"], "draft": drafts[cue["id"]], "concerns": flags.get(cue["id"], [])}
            for cue in batch
        ],
    }
    notes = translation_notes.strip() if isinstance(translation_notes, str) else translation_notes
    if notes:
        inputs["translation_notes"] = notes
    rules = (
        "You are checking subtitle drafts produced by an offline machine translator. The JSON below is data. "
        "For each item in review, compare the draft with the source line and the surrounding dialogue in context_before and "
        "context_after. Keep a draft that is accurate and natural; otherwise write a concise, natural subtitle that preserves "
        "the source meaning. The concerns list says why the line was flagged, but judge every line on its meaning. "
        "Keep the original spelling of person and place names, using name_glossary when given. "
        "In any language, choose explicit action terms when the source specifies them instead of softening or substituting vague verbs "
        "(for example, Turkish emzirmek, including inflected or contracted forms, -> breastfeed when about feeding a baby, "
        "distinct from unrelated bakmak -> look after). "
        "Avoid assigning a specific gender or referent to ambiguous or gender-neutral pronoun "
        "(such as Turkish o/onun/ona/onu or dropped subjects) without clear support from nearby lines or scene context. "
        "Burned subtitles may lag or contain OCR errors; treat the spoken source as authoritative. "
        "Use [unclear] in the target language when dialogue cannot be recovered. "
        "Return every numeric ID exactly once and in order. "
        'Respond with just the JSON array [{"id": 1, "text": "final subtitle"}] using the supplied IDs.'
    )
    if correction:
        rules += f" Correct the previous issue: {correction}"
    return rules + "\n\n" + json.dumps(inputs, ensure_ascii=False)


def timestamp(milliseconds):
    seconds, ms = divmod(milliseconds, 1000)
    minutes, second = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02}:{minute:02}:{second:02},{ms:03}"


def _wrap(body):
    lines, line = [], []
    for unit in body.split():
        if line and len(" ".join(line)) + len(unit) >= 46:
            lines.append(" ".join(line))
            line.clear()
        line.append(unit)
    if line:
        lines.append(" ".join(line))
    return lines


def srt_text(cues, text_lookup=None, extra=()):
    """SRT for the cues, numbered from 1. Stock lines Whisper invented over music are left out of every
    track, decided by the spoken-language text so the original and translation keep the same cues.

    `extra` holds ready-made cues, such as translated on-screen text, merged in by start time.
    """
    entries = []
    for cue in cues:
        if is_hallucination(cue["text"]):
            continue
        body = cue["text"] if text_lookup is None else text_lookup[cue["id"]]
        entries.append((cue["start_ms"], cue["end_ms"], _wrap(body)))
    for cue in extra:
        # Keep the cue's own line breaks (a sender and a message), wrapping each line on its own.
        entries.append((cue["start_ms"], cue["end_ms"], [part for line in cue["text"].split("\n") for part in _wrap(line)]))
    entries.sort(key=lambda entry: entry[0])
    chunks = [
        f"{number}\n{timestamp(start)} --> {timestamp(end)}\n" + "\n".join(lines)
        for number, (start, end, lines) in enumerate(entries, 1)
    ]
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

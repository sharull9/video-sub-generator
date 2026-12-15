"""Provider runners and structured output/usage parsers for subtitle translation."""

from __future__ import annotations

import inspect
import json
import math
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

SUPPORTED_PROVIDERS = ("codex", "claude", "opencode", "t3code", "custom")

# T3 Code runs the request as an agent thread. Models are "<provider instance>/<model>" as T3 Code lists them.
T3_MODELS = (
    "claudeAgent/claude-sonnet-5-5", "claudeAgent/claude-haiku-5-5", "claudeAgent/claude-opus-5-5", "codex/gpt-6-luna",
    "codex/gpt-6.2-sol", "antigravity/gemini-4-hydrogen", "opencode/opencode/deepseek-v4.1-flash",
)
T3_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["cues"],
    "properties": {"cues": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "text"],
        "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
    }}},
}
_t3_projects: set[str] = set()


def t3_cli() -> str | None:
    """The T3 Code command-line launcher, when T3 Code is installed."""
    candidates = [os.environ.get("T3CODE_CLI_PATH"), shutil.which("t3")]
    home = os.environ.get("T3CODE_HOME") or os.path.join(os.path.expanduser("~"), ".t3")
    candidates.append(os.path.join(home, "bin", "t3.cmd" if os.name == "nt" else "t3"))
    return next((path for path in candidates if path and os.path.isfile(path)), None)


def executable(name: str) -> str:
    """Full path for a CLI. On Windows, npm and fnm install CLIs as .cmd shims that a bare name cannot launch."""
    return shutil.which(name) or name


CLAUDE_MODELS = (("sonnet", "Claude Sonnet (latest)"), ("haiku", "Claude Haiku (latest)"), ("opus", "Claude Opus (latest)"))
T3_LABELS = {
    "claudeAgent/claude-sonnet-5-5": "Claude Sonnet 5.5", "claudeAgent/claude-haiku-5-5": "Claude Haiku 5.5",
    "claudeAgent/claude-opus-5-5": "Claude Opus 5.5", "codex/gpt-6-luna": "GPT-6-Luna (Codex)",
    "codex/gpt-6.2-sol": "GPT-6.2-Sol (Codex)", "antigravity/gemini-4-hydrogen": "Gemini 4 Hydrogen (Antigravity)",
    "opencode/opencode/deepseek-v4.1-flash": "DeepSeek V4.1 Flash (OpenCode)",
}


def available_models(provider: str) -> tuple[tuple[str, str], ...]:
    """Return ``(model ID, label)`` pairs advertised by the installed translation CLI."""
    if provider == "claude":
        return CLAUDE_MODELS
    if provider == "t3code":
        return tuple((model, T3_LABELS.get(model, model)) for model in T3_MODELS)
    commands = {"codex": ["codex", "debug", "models"], "opencode": ["opencode", "models"]}
    if provider not in commands:
        return ()
    args = [executable(commands[provider][0]), *commands[provider][1:]]
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        result = subprocess.run(args, capture_output=True, check=True, encoding="utf-8", errors="replace", timeout=20, **options)
        if provider == "opencode":
            return tuple(
                (line, line) for line in map(str.strip, result.stdout.splitlines())
                if "/" in line and not any(char.isspace() for char in line)
            )
        payload = json.loads(result.stdout)
        models = payload.get("models", []) if isinstance(payload, dict) else []
        if not isinstance(models, list):
            return ()
        return tuple(
            (model["slug"], str(model.get("display_name") or model["slug"])) for model in models
            if isinstance(model, dict) and model.get("visibility") == "list" and isinstance(model.get("slug"), str)
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return ()


_STANDARD_USAGE_KEYS = (
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("cached_input_tokens", "cached_input_tokens"),
    ("cache_read_input_tokens", "cached_input_tokens"),
    ("cache_creation_input_tokens", "cache_creation_input_tokens"),
)

_OPENCODE_TOKEN_KEYS = (
    ("input", "input_tokens"),
    ("input_tokens", "input_tokens"),
    ("output", "output_tokens"),
    ("output_tokens", "output_tokens"),
    ("cached_input_tokens", "cached_input_tokens"),
    ("cache_read_input_tokens", "cached_input_tokens"),
    ("cache_creation_input_tokens", "cache_creation_input_tokens"),
)

_CLAUDE_MODEL_USAGE_KEYS = (
    ("inputTokens", "input_tokens"),
    ("outputTokens", "output_tokens"),
    ("cacheReadInputTokens", "cached_input_tokens"),
    ("cacheCreationInputTokens", "cache_creation_input_tokens"),
)


class ProviderError(RuntimeError):
    """Raised when a translation provider fails or emits a malformed response."""

    def __init__(self, message: str, *, usage: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.usage: dict[str, Any] = dict(usage) if usage else {}


class ReportedProviderError(ProviderError):
    """An error message returned in a provider's structured response."""


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _record_token_count(usage: dict[str, Any], key: str, value: Any) -> None:
    if _is_number(value):
        usage[key] = int(value)


def _record_cost(usage: dict[str, Any], value: Any) -> None:
    if _is_number(value):
        usage["cost_usd"] = float(value)


def _record_rate_limits(usage: dict[str, Any], raw: Any) -> None:
    if raw is None:
        return
    try:
        serialized = json.dumps(raw, allow_nan=False)
        usage["rate_limits"] = json.loads(serialized)
    except (TypeError, ValueError):
        return


def _update_usage_from_mapping(
    usage: dict[str, Any],
    source: Mapping[str, Any] | None,
    key_map: Sequence[tuple[str, str]] = _STANDARD_USAGE_KEYS,
) -> None:
    if not isinstance(source, Mapping):
        return
    for src_key, dst_key in key_map:
        if src_key in source:
            _record_token_count(usage, dst_key, source[src_key])
    for cost_key in ("cost_usd", "total_cost_usd", "cost"):
        if cost_key in source:
            _record_cost(usage, source[cost_key])
    for rate_key in ("rate_limits", "rate_limit_info"):
        if rate_key in source:
            _record_rate_limits(usage, source[rate_key])


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping):
            block_type = block.get("type")
            if block_type in (None, "text", "output_text") and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "".join(parts)


def _extract_error_message(payload: Any, default: str) -> str:
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    if isinstance(payload, Mapping):
        for key in ("message", "result", "error"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, Mapping):
                nested = _extract_error_message(val, "")
                if nested:
                    return nested
        data = payload.get("data")
        if isinstance(data, Mapping):
            nested = _extract_error_message(data, "")
            if nested:
                return nested
        errors = payload.get("errors")
        if isinstance(errors, list):
            msgs = [str(item) for item in errors if item]
            if msgs:
                return "; ".join(msgs)
    return default


def _default_run(
    args: Sequence[str],
    *,
    cwd: str | None = None,
    stdin: str | None = None,
    timeout: float | None = 300.0,
) -> str:
    try:
        completed = subprocess.run(
            list(args),
            cwd=cwd,
            input=stdin,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            shell=False,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Failed to execute {args[0]}: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or f"exit code {completed.returncode}").strip()
        raise RuntimeError(detail)
    return completed.stdout


def _call_runner(
    run: Callable[..., str],
    args: list[str],
    *,
    cwd: str | None,
    stdin: str,
    timeout: float | None = None,
) -> str:
    kwargs: dict[str, Any] = {"cwd": cwd, "stdin": stdin}
    if timeout is not None:
        kwargs["timeout"] = timeout
    else:
        try:
            param = inspect.signature(run).parameters.get("timeout")
            if param is not None and param.default is inspect.Parameter.empty:
                kwargs["timeout"] = 300.0
        except (TypeError, ValueError):
            pass
    try:
        stdout = run(args, **kwargs)
    except ProviderError:
        raise
    except RuntimeError as exc:
        raise ProviderError(str(exc)) from exc
    if not isinstance(stdout, str):
        raise ProviderError("Provider runner returned non-string output")
    return stdout


def _build_command(
    provider: str,
    model: str | None,
    custom_command: Sequence[str] | None,
) -> list[str]:
    cleaned_model = model.strip() if isinstance(model, str) and model.strip() else None

    if provider == "codex":
        cmd = [
            executable("codex"),
            "exec",
            "--sandbox",
            "read-only",
            # exec is non-interactive: a saved "ask a human" policy makes it reject every request and exit 1.
            "--config",
            'approval_policy="never"',
            "--ephemeral",
            "--skip-git-repo-check",
            "--json",
            "--color",
            "never",
        ]
        if cleaned_model:
            cmd.extend(["--model", cleaned_model])
        cmd.append("-")
        return cmd

    if provider == "claude":
        cmd = [
            executable("claude"),
            "-p",
            "--output-format",
            "json",
            "--tools",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--permission-mode",
            "dontAsk",
            "--safe-mode",
        ]
        if cleaned_model:
            cmd.extend(["--model", cleaned_model])
        return cmd

    if provider == "opencode":
        cmd = [
            executable("opencode"),
            "run",
            "--standalone",
            "--format",
            "json",
            "--archived",
        ]
        if cleaned_model:
            cmd.extend(["--model", cleaned_model])
        return cmd

    if provider == "custom":
        if (
            custom_command is None
            or isinstance(custom_command, (str, bytes))
            or not isinstance(custom_command, Sequence)
            or len(custom_command) == 0
        ):
            raise ValueError("custom_command must be a non-empty sequence of command arguments")
        cmd = [os.fspath(part) if isinstance(part, os.PathLike) else str(part) for part in custom_command]
        if not cmd[0].strip():
            raise ValueError("custom_command executable must be non-empty")
        return cmd

    raise ValueError(f"Unsupported provider: {provider!r}")


def _update_claude_usage(usage: dict[str, Any], event: Mapping[str, Any]) -> None:
    _update_usage_from_mapping(usage, event.get("usage"))
    if "total_cost_usd" in event:
        _record_cost(usage, event["total_cost_usd"])
    elif "cost_usd" in event:
        _record_cost(usage, event["cost_usd"])
    for rate_key in ("rate_limits", "rate_limit_info"):
        if rate_key in event:
            _record_rate_limits(usage, event[rate_key])

    model_usage = event.get("modelUsage")
    if isinstance(model_usage, Mapping) and len(model_usage) == 1:
        only_entry = next(iter(model_usage.values()))
        if isinstance(only_entry, Mapping):
            for src_key, dst_key in _CLAUDE_MODEL_USAGE_KEYS:
                if dst_key not in usage and src_key in only_entry:
                    _record_token_count(usage, dst_key, only_entry[src_key])
            if "cost_usd" not in usage and "costUSD" in only_entry:
                _record_cost(usage, only_entry["costUSD"])


def _iter_jsonl_events(stdout: str, provider: str, usage: dict[str, Any]) -> Iterator[Mapping[str, Any]]:
    saw_any = False
    for line_no, raw_line in enumerate(stdout.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        saw_any = True
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"Malformed JSONL line {line_no} from {provider}: {exc}",
                usage=usage,
            ) from exc
        if not isinstance(obj, Mapping):
            raise ProviderError(
                f"Expected JSON object on line {line_no} from {provider}",
                usage=usage,
            )
        yield obj
    if not saw_any:
        raise ProviderError(f"{provider} returned empty output", usage=usage)


def _parse_claude_events(events: Iterator[Any] | Sequence[Any], usage: dict[str, Any]) -> str:
    result_text: str | None = None
    assistant_text: str | None = None

    for index, event in enumerate(events, start=1):
        if not isinstance(event, Mapping):
            raise ProviderError(
                f"Expected JSON object in claude output item {index}",
                usage=usage,
            )

        event_type = event.get("type")
        subtype = event.get("subtype")

        if event_type == "rate_limit_event":
            raw_rate = (
                event.get("rate_limit_info")
                if event.get("rate_limit_info") is not None
                else event.get("rate_limits")
            )
            _record_rate_limits(usage, raw_rate)
            continue

        if event_type == "assistant" and isinstance(event.get("message"), Mapping):
            message = event["message"]
            _update_usage_from_mapping(usage, message.get("usage"))
            _update_claude_usage(usage, event)
            text = _extract_text_from_content(message.get("content"))
            if text:
                assistant_text = text
            continue

        _update_claude_usage(usage, event)

        if event_type == "error" or event.get("is_error") is True or (
            isinstance(subtype, str) and subtype.startswith("error")
        ):
            msg = _extract_error_message(event, "Claude returned an error response")
            raise ReportedProviderError(msg, usage=usage)

        if event_type == "result" or "result" in event:
            raw_result = event.get("result")
            if raw_result is not None and not isinstance(raw_result, str):
                raise ProviderError("Claude result field is not a string", usage=usage)
            if isinstance(raw_result, str):
                result_text = raw_result
        elif "message" in event and isinstance(event["message"], Mapping):
            text = _extract_text_from_content(event["message"].get("content"))
            if text:
                assistant_text = text
        elif "content" in event:
            text = _extract_text_from_content(event["content"])
            if text:
                assistant_text = text

    answer = result_text if result_text is not None else assistant_text
    if answer is None or not answer.strip():
        raise ProviderError("Claude response contained no answer text", usage=usage)
    return answer


def _parse_claude_output(stdout: str) -> tuple[str, dict[str, Any]]:
    stripped = stdout.strip()
    if not stripped:
        raise ProviderError("Claude returned empty output")

    usage: dict[str, Any] = {}
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return _parse_claude_events(_iter_jsonl_events(stdout, "claude", usage), usage), usage

    if isinstance(parsed, Mapping):
        return _parse_claude_events([parsed], usage), usage
    if isinstance(parsed, list):
        return _parse_claude_events(parsed, usage), usage
    raise ProviderError("Unexpected JSON root type from claude")


def _extract_codex_item_text(item: Mapping[str, Any]) -> str:
    if isinstance(item.get("text"), str):
        return item["text"]
    if "content" in item:
        return _extract_text_from_content(item["content"])
    if isinstance(item.get("message"), str):
        return item["message"]
    return ""


def _parse_codex_output(stdout: str) -> tuple[str, dict[str, Any]]:
    usage: dict[str, Any] = {}
    answer: str | None = None
    pending_error: str | None = None

    for event in _iter_jsonl_events(stdout, "codex", usage):

        _update_usage_from_mapping(usage, event.get("usage"))
        for rate_key in ("rate_limits", "rate_limit_info"):
            if rate_key in event:
                _record_rate_limits(usage, event[rate_key])

        event_type = event.get("type")

        if event_type == "event_msg" and isinstance(event.get("payload"), Mapping):
            payload = event["payload"]
            if payload.get("type") == "token_count":
                info = payload.get("info")
                if isinstance(info, Mapping):
                    _update_usage_from_mapping(
                        usage,
                        info.get("total_token_usage") or info.get("last_token_usage"),
                    )
                    if "rate_limits" in info:
                        _record_rate_limits(usage, info["rate_limits"])
                if "rate_limits" in payload:
                    _record_rate_limits(usage, payload["rate_limits"])
            continue

        if event_type == "token_count":
            info = event.get("info")
            if isinstance(info, Mapping):
                _update_usage_from_mapping(
                    usage,
                    info.get("total_token_usage") or info.get("last_token_usage"),
                )
                if "rate_limits" in info:
                    _record_rate_limits(usage, info["rate_limits"])
            continue

        if event_type == "turn.failed":
            msg = _extract_error_message(event, "Codex turn failed")
            raise ProviderError(msg, usage=usage)

        if event_type == "error":
            pending_error = _extract_error_message(event, "Codex error")
            continue

        if event_type == "item.completed" and isinstance(event.get("item"), Mapping):
            item = event["item"]
            item_type = item.get("type")
            if item_type == "agent_message" or (
                item_type in ("assistant_message", "message")
                and item.get("role") in (None, "assistant")
            ):
                text = _extract_codex_item_text(item)
                if text:
                    answer = text
                    pending_error = None
            continue

        if event_type == "turn.completed":
            pending_error = None
            continue

        if event_type == "response.completed" and isinstance(event.get("response"), Mapping):
            response = event["response"]
            _update_usage_from_mapping(usage, response.get("usage"))
            output_items = response.get("output")
            if isinstance(output_items, list):
                for out_item in output_items:
                    if isinstance(out_item, Mapping) and out_item.get("type") in (
                        "message",
                        "agent_message",
                    ):
                        text = _extract_codex_item_text(out_item)
                        if text:
                            answer = text
                            pending_error = None

    if pending_error is not None:
        raise ProviderError(pending_error, usage=usage)
    if answer is None or not answer.strip():
        raise ProviderError("Codex response contained no agent message", usage=usage)
    return answer, usage


def _update_opencode_usage(usage: dict[str, Any], container: Mapping[str, Any] | None) -> None:
    if not isinstance(container, Mapping):
        return
    _update_usage_from_mapping(usage, container)
    tokens = container.get("tokens")
    if isinstance(tokens, Mapping):
        _update_usage_from_mapping(usage, tokens, _OPENCODE_TOKEN_KEYS)
        cache = tokens.get("cache")
        if isinstance(cache, Mapping):
            if "read" in cache:
                _record_token_count(usage, "cached_input_tokens", cache["read"])
            if "write" in cache:
                _record_token_count(usage, "cache_creation_input_tokens", cache["write"])


def _parse_opencode_output(stdout: str) -> tuple[str, dict[str, Any]]:
    usage: dict[str, Any] = {}
    text_parts: dict[str, str] = {}
    anon_index = 0

    for event in _iter_jsonl_events(stdout, "opencode", usage):

        _update_opencode_usage(usage, event)
        part = event.get("part")
        if isinstance(part, Mapping):
            _update_opencode_usage(usage, part)

        event_type = event.get("type")

        if event_type in ("error", "session.error"):
            msg = _extract_error_message(event, "OpenCode returned an error")
            raise ProviderError(msg, usage=usage)

        if event_type == "text":
            part_id: str | None = None
            part_text: str | None = None
            if isinstance(part, Mapping):
                if isinstance(part.get("id"), str):
                    part_id = part["id"]
                if isinstance(part.get("text"), str):
                    part_text = part["text"]
            elif isinstance(event.get("text"), str):
                part_text = event["text"]
            if part_text is not None:
                key = part_id or f"__anon_{anon_index}"
                if part_id is None:
                    anon_index += 1
                text_parts[key] = part_text
            continue

        if event_type == "message.part.updated" and isinstance(event.get("properties"), Mapping):
            props = event["properties"]
            prop_part = props.get("part")
            if isinstance(prop_part, Mapping) and prop_part.get("type") == "text":
                _update_opencode_usage(usage, prop_part)
                part_id = prop_part.get("id") if isinstance(prop_part.get("id"), str) else None
                if isinstance(prop_part.get("text"), str):
                    key = part_id or f"__anon_{anon_index}"
                    if part_id is None:
                        anon_index += 1
                    text_parts[key] = prop_part["text"]
                elif isinstance(props.get("delta"), str):
                    key = part_id or "__delta"
                    text_parts[key] = text_parts.get(key, "") + props["delta"]
            continue

        if event_type == "message.updated" and isinstance(event.get("properties"), Mapping):
            info = event["properties"].get("info")
            if isinstance(info, Mapping):
                _update_opencode_usage(usage, info)
                if info.get("error"):
                    msg = _extract_error_message(info["error"], "OpenCode message failed")
                    raise ProviderError(msg, usage=usage)

    answer = "".join(text_parts.values())
    if not answer.strip():
        raise ProviderError("OpenCode response contained no text", usage=usage)
    return answer, usage


def translate(
    provider: str,
    prompt: str,
    model: str | None = None,
    custom_command: Sequence[str] | None = None,
    run: Callable[..., str] | None = None,
    workdir: str | os.PathLike[str] | None = None,
    *,
    timeout: float | None = None,
    project: str | os.PathLike[str] | None = None,
    title: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run a translation prompt through a CLI provider and return ``(text, usage_dict)``."""
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError(f"Unsupported provider: {provider!r}")
    if not isinstance(prompt, str):
        raise TypeError("prompt must be a string")

    provider_id = provider.strip().lower()
    if provider_id == "t3code":
        return _translate_t3(prompt, model, run or _default_run, workdir, project, timeout, title)
    args = _build_command(provider_id, model, custom_command)
    cwd = os.fspath(workdir) if workdir is not None else None
    runner = run if run is not None else _default_run

    parsers = {"claude": _parse_claude_output, "codex": _parse_codex_output, "opencode": _parse_opencode_output}
    parse = parsers.get(provider_id)
    try:
        stdout = _call_runner(runner, args, cwd=cwd, stdin=prompt, timeout=timeout)
    except ProviderError as exc:
        partial = getattr(exc.__cause__, "stdout", "")
        if parse and partial:
            try:
                _, exc.usage = parse(partial)
            except ReportedProviderError as parsed_error:
                raise parsed_error from exc
            except ProviderError as parsed_error:
                exc.usage = parsed_error.usage
        raise
    if parse:
        return parse(stdout)

    # custom provider emits raw response text and unknown usage.
    text = stdout.strip()
    if not text:
        raise ProviderError("Custom provider returned empty output")
    return text, {}


def _translate_t3(prompt, model, run, workdir, project, timeout, title):
    """Hand one batch to a fresh T3 Code thread in the app's own, empty T3 project.

    A thread per batch keeps each request short and independent. The dedicated project keeps
    translation agents away from user code and their threads out of other projects' sidebars.
    """
    cli = t3_cli()
    if cli is None:
        raise ProviderError("T3 Code is not installed. Open T3 Code once so it writes its t3 command.")
    if workdir is None:
        raise ProviderError("T3 Code needs a job folder to work in")
    folder = os.fspath(workdir)
    os.makedirs(folder, exist_ok=True)
    schema = os.path.join(folder, "t3-schema.json")
    with open(schema, "w", encoding="utf-8") as handle:
        json.dump(T3_SCHEMA, handle)
    root = os.path.join(os.fspath(project or folder), "t3-translations")
    if root not in _t3_projects:
        os.makedirs(root, exist_ok=True)
        # Adding an existing project fails harmlessly; either way the folder is a project afterwards.
        try:
            _call_runner(run, [cli, "project", "add", root, "--title", "Subtitle Workbench translations"],
                         cwd=root, stdin="", timeout=60)
        except ProviderError:
            pass
        _t3_projects.add(root)
    instance, _, model_id = (model or T3_MODELS[0]).partition("/")
    if not model_id:
        raise ProviderError("For T3 Code, enter the model as instance/model, for example claudeAgent/claude-sonnet-5-5")
    args = [
        cli, "thread", "start", root, "-", "--title", title or "Subtitle Workbench translation",
        "--provider", instance, "--model", model_id, "--output-schema", schema, "--wait", "--json",
    ]
    instructions = (
        "You are translating subtitles for Subtitle Workbench. Do not edit files or run commands. "
        "Submit the result through the output schema as {\"cues\": [...]}, with the same IDs.\n\n"
    )
    stdout = _call_runner(run, args, cwd=root, stdin=instructions + prompt, timeout=timeout or 900)
    try:
        result = json.loads(stdout[stdout.index("{"):])
    except ValueError as exc:
        raise ProviderError(f"T3 Code returned unreadable output: {stdout.strip()[:300]}") from exc
    if result.get("status") != "completed":
        raise ProviderError(f"T3 Code thread {result.get('status')}: {result.get('error') or result.get('reply') or 'no reply'}")
    output = result.get("output")
    if not isinstance(output, dict) or not isinstance(output.get("cues"), list):
        raise ProviderError("T3 Code finished without returning the cues")
    return json.dumps(output["cues"], ensure_ascii=False), {}

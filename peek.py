"""Compact previews of worker output files."""

import json
from collections import deque
from pathlib import Path
from typing import Iterator


_FORMATS = {
    "codex": "codex-jsonl",
    "antigravity": "agy-stream",
    "claude": "claude-stream",
}
_EVENT_LIMIT = 240
_INVALID_JSON = object()


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _line(prefix: str, *parts) -> str | None:
    text = " ".join(" ".join(part.split()) for part in parts if isinstance(part, str) and part.strip())
    if not text:
        return None
    event = f"{prefix}: {text}"
    return event if len(event) <= _EVENT_LIMIT else event[:_EVENT_LIMIT - 3] + "..."


def _error_message(value) -> str | None:
    message = value.get("message") if isinstance(value, dict) else value
    return message if isinstance(message, str) else None


def _usage(value) -> str | None:
    return _line("usage", *(
        f"{key}={count}" for key, count in _object(value).items()
        if key.endswith("_tokens") and type(count) is int
    ))


def _codex(obj: dict) -> str | None:
    event_type = obj.get("type")
    if event_type == "turn.completed":
        return _usage(obj.get("usage"))
    if event_type in ("turn.failed", "error"):
        detail = _error_message(obj.get("error")) or _error_message(obj.get("message"))
        return _line("error", detail or event_type)
    if event_type not in ("item.started", "item.completed"):
        return None

    item = _object(obj.get("item"))
    match item.get("type"):
        case "agent_message":
            return _line("msg", item.get("text"))
        case "command_execution":
            return _line("cmd", item.get("command"))
        case "file_change":
            return _line("edit", *(_object(change).get("path") for change in _list(item.get("changes"))))
        case "mcp_tool_call":
            server, tool = item.get("server"), item.get("tool")
            if isinstance(server, str) and server and isinstance(tool, str):
                return _line("tool", f"{server}/{tool}")
            return _line("tool", tool)
        case "web_search":
            return _line("web", item.get("query"))
        case "error":
            return _line("error", _error_message(item.get("message")))
        case "collab_tool_call":
            return _line("tool", item.get("tool"))
    return None


def _agy(obj: dict) -> str | None:
    match obj.get("event"):
        case "step_update":
            step = _object(obj.get("step_update"))
            if step.get("step_type") == "agent_response":
                return _line("msg", step.get("text_delta"))
            if step.get("step_type") == "tool":
                info = _object(step.get("tool_info"))
                name = step.get("tool_name") or info.get("name")
                error = _error_message(info.get("error"))
                if error:
                    return _line("error", f"{name}:" if isinstance(name, str) and name else None, error)
                return _line("tool", name)
        case "result":
            result = _object(obj.get("result"))
            error = _error_message(result.get("error"))
            if error or result.get("status") not in (None, "SUCCESS"):
                return _line("error", error or result.get("response") or result.get("status"))
            return _line("result", result.get("response")) or _usage(result.get("usage"))
    return None


def _claude_blocks(obj: dict) -> Iterator[str]:
    role = obj.get("type")
    content = _object(obj.get("message")).get("content")
    for block in _list(content):
        block = _object(block)
        match role, block.get("type"):
            case "assistant", "text":
                event = _line("msg", block.get("text"))
            case "assistant", "tool_use":
                name = block.get("name")
                command = _object(block.get("input")).get("command")
                event = (_line("cmd", command) if name == "Bash" else None) or _line("tool", name)
            case "user", "tool_result":
                result = block.get("content")
                parts = (result,) if isinstance(result, str) else (
                    part.get("text") for part in _list(result)
                    if isinstance(part, dict) and part.get("type") == "text"
                )
                prefix = "error" if block.get("is_error") else "result"
                event = _line(prefix, *parts) or _line(prefix, block.get("tool_use_id"))
            case _:
                continue
        if event:
            yield event


def summarize(agent: str, obj: dict) -> str | None:
    """Return one compact summary of a worker event."""
    if agent == "codex":
        return _codex(obj)
    if agent == "antigravity":
        return _agy(obj)
    if agent == "claude":
        if obj.get("type") == "result":
            if obj.get("is_error"):
                return _line("error", obj.get("result")) or _line("error", obj.get("subtype"))
            return _line("result", obj.get("result")) or _usage(obj.get("usage"))
        return next(_claude_blocks(obj), None)
    return None


def _read_tail(events_path: Path, limit: int) -> tuple[bytes, int, bool]:
    if limit <= 0:
        return b"", 0, False
    try:
        with events_path.open("rb") as stream:
            start = max(0, stream.seek(0, 2) - limit)
            partial = False
            if start:
                # One byte of lookbehind distinguishes a full first line from a fragment.
                stream.seek(start - 1)
                partial = stream.read(1) != b"\n"
            else:
                stream.seek(0)
            data = stream.read(limit)
    except FileNotFoundError:
        return b"", 0, False
    if partial:
        return data.partition(b"\n")[2], len(data), True
    return data, len(data), bool(start)


def _parse(text: str):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return _INVALID_JSON


def peek(agent: str, events_path: Path, lines: int = 40, tail_bytes: int = 262144) -> dict:
    """Read the latest summaries from a bounded tail of a worker's output."""
    data, size, clipped = _read_tail(events_path, tail_bytes)
    if not size:
        return {"format": "empty", "events": [], "bytes": 0}

    content = data.decode("utf-8-sig" if not clipped else "utf-8", errors="replace")
    limit = max(0, lines)
    if agent == "claude" and not clipped:
        blob = _object(_parse(content))
        if "result" in blob and "type" not in blob:
            events = ["output arrives when the job ends"] if limit else []
            return {"format": "claude-json", "events": events, "bytes": size}

    events: deque[str] = deque(maxlen=limit)
    raw: deque[str] = deque(maxlen=limit)
    stream_format = _FORMATS.get(agent)
    event_key = "event" if agent == "antigravity" else "type"
    detected = False
    for line in content.split("\n"):
        obj = _parse(line)
        if isinstance(obj, dict) and isinstance(obj.get(event_key), str) and stream_format:
            detected = True
            if agent == "claude" and obj["type"] in ("assistant", "user"):
                events.extend(_claude_blocks(obj))
            elif event := summarize(agent, obj):
                events.append(event)
        elif obj is _INVALID_JSON and not line.lstrip().startswith("{"):
            if event := _line("msg", line):
                raw.append(event)

    return {
        "format": stream_format if detected else "raw",
        "events": list(events if detected else raw),
        "bytes": size,
    }

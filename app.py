from __future__ import annotations

import gzip
import hashlib
import json
import os
import queue
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, render_template, request

from filler import generate_filler


BASE_DIR = Path(__file__).resolve().parent
API_KEY = os.environ.get("MOCK_API_KEY", "test-key")
AUTO_DEFAULT_TEXT = "Mock response: request received. Change the response in the dashboard by switching to manual mode."
DEFAULT_THINKING_TEXT = "Let me think through the request step by step.\n1. Understand the user's intent.\n2. Draft a concise mock answer."
MANUAL_TIMEOUT_SECONDS = 180
MAX_FILLER_LENGTH = 20000
MAX_OUTPUT_SPEED = 5000
MAX_THINKING_LENGTH = 8000
FILLER_TYPES = ("lorem", "chinese")
MODES = ("auto", "manual", "error", "tool_call")

app = Flask(__name__, template_folder=str(BASE_DIR / "templates"), static_folder=str(BASE_DIR / "static"))
# Compact, unsorted JSON with raw UTF-8 is smaller and faster to produce than
# Flask's sorted/escaped defaults, which matters for repeated /api/state polls.
app.json.ensure_ascii = False
app.json.sort_keys = False
app.json.compact = True

lock = threading.RLock()
state: dict[str, Any] = {
    "mode": "auto",
    "delay_ms": 300,
    "failure_status": 503,
    "failure_message": "Simulated provider error",
    "tool_name": "get_weather",
    "tool_arguments": {"city": "Shanghai", "unit": "celsius"},
    "tool_final_text": "Mock final response after tool result: {tool_result}",
    "filler_enabled": False,
    "filler_type": "lorem",
    "filler_length": 240,
    "output_speed": 0,
    "thinking_enabled": False,
    "thinking_text": DEFAULT_THINKING_TEXT,
    "models": [
        {"id": "mock-chat", "object": "model", "created": int(time.time()), "owned_by": "mock-provider"},
        {"id": "mock-reasoner", "object": "model", "created": int(time.time()), "owned_by": "mock-provider"},
    ],
    "requests": deque(maxlen=100),
    "pending": {},
}
# Cache the serialized dashboard state while nothing visible has changed. The
# fingerprint covers all mutable fields and per-request status fields so direct
# test/state edits also invalidate the cache.
_state_cache: dict[str, Any] = {"fingerprint": None, "body": None, "etag": None}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def auth_ok() -> bool:
    header = request.headers.get("Authorization", "")
    return header == f"Bearer {API_KEY}"


def openai_error(message: str, error_type: str = "invalid_request_error", code: str | None = None, status: int = 400):
    return jsonify({"error": {"message": message, "type": error_type, "param": None, "code": code}}), status


def estimate_tokens(text: str) -> int:
    """Cheap token estimate: CJK characters count as one token, other text as four chars per token."""
    if not text:
        return 0
    cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
    return max(1, cjk + (len(text) - cjk) // 4)


def prompt_tokens_for(messages: list[dict[str, Any]]) -> int:
    serialized = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
    return estimate_tokens(serialized)


def record_request(payload: dict[str, Any]) -> dict[str, Any]:
    entry = {
        "id": f"req_{uuid.uuid4().hex[:12]}",
        "created_at": now_iso(),
        "status": "pending",
        "model": payload.get("model", ""),
        "stream": bool(payload.get("stream", False)),
        "messages": payload.get("messages", []),
        "payload": payload,
        "response": None,
        "error": None,
    }
    with lock:
        state["requests"].appendleft(entry)
    return entry


def reasoning_fields(thinking: str) -> dict[str, str]:
    """Common compatibility fields for providers that expose reasoning text."""
    if not thinking:
        return {}
    return {"reasoning_content": thinking, "reasoning": thinking}


def choices_for(text: str, model: str, prompt_tokens: int = 0, thinking: str = "") -> dict[str, Any]:
    thinking_tokens = estimate_tokens(thinking) if thinking else 0
    completion_tokens = max(1, estimate_tokens(text) + thinking_tokens)
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if thinking:
        message.update(reasoning_fields(thinking))
    usage: dict[str, Any] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens}
    if thinking:
        usage["completion_tokens_details"] = {"reasoning_tokens": thinking_tokens}
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": usage,
    }


def complete_request(entry: dict[str, Any], text: str, thinking: str = "") -> dict[str, Any]:
    result = choices_for(text, entry["model"], prompt_tokens_for(entry["messages"]), thinking)
    with lock:
        entry["status"] = "completed"
        entry["response"] = text
        entry["response_kind"] = "text"
        entry["finished_at"] = now_iso()
        if thinking:
            entry["thinking"] = thinking
    return result


def requested_tool(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Choose a declared client function when available, then use configured arguments."""
    with lock:
        configured_name = state["tool_name"]
        configured_arguments = dict(state["tool_arguments"])
    for tool in payload.get("tools") or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and name.strip():
            return name.strip(), configured_arguments
    return configured_name, configured_arguments


def tool_call_for(entry: dict[str, Any], name: str, arguments: dict[str, Any], thinking: str = "") -> dict[str, Any]:
    call = {
        "id": f"call_{uuid.uuid4().hex[:16]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))},
    }
    prompt_tokens = prompt_tokens_for(entry["messages"])
    thinking_tokens = estimate_tokens(thinking) if thinking else 0
    completion_tokens = 1 + thinking_tokens
    message: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": [call]}
    if thinking:
        message.update(reasoning_fields(thinking))
    usage: dict[str, Any] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens}
    if thinking:
        usage["completion_tokens_details"] = {"reasoning_tokens": thinking_tokens}
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": entry["model"],
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
        "usage": usage,
    }
    with lock:
        entry["status"] = "tool_call"
        entry["response_kind"] = "tool_call"
        entry["response"] = json.dumps(call, ensure_ascii=False)
        entry["tool_call"] = call
        entry["finished_at"] = now_iso()
        if thinking:
            entry["thinking"] = thinking
    return result


def final_tool_text(messages: list[dict[str, Any]]) -> str:
    tool_message = messages[-1] if messages and isinstance(messages[-1], dict) else {}
    tool_result = str(tool_message.get("content", ""))
    with lock:
        template = state["tool_final_text"]
    return template.replace("{tool_result}", tool_result)


def sse_event(data: dict[str, Any]) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def paced_chunks(text: str, speed: int):
    """Yield text pieces, optionally paced at ``speed`` characters per second."""
    if speed <= 0:
        for start in range(0, len(text), 24):
            yield text[start:start + 24]
        if not text:
            yield ""
        return
    if not text:
        yield ""
        return

    # Aim for roughly 20-30 updates per second regardless of the chosen speed.
    chunk_size = max(1, min(128, int(speed * 0.03)))
    start_time = time.monotonic()
    sent = 0
    total = len(text)
    while sent < total:
        piece = text[sent:sent + chunk_size]
        sent += len(piece)
        yield piece
        if sent < total:
            remaining = start_time + sent / speed - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)


def stream_response(entry: dict[str, Any], text: str, speed: int = 0, thinking: str = ""):
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    created = int(time.time())
    model = entry["model"]
    first = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
    try:
        yield sse_event(first)
        if thinking:
            for piece in paced_chunks(thinking, speed):
                chunk = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": reasoning_fields(piece), "finish_reason": None}]}
                yield sse_event(chunk)
        for piece in paced_chunks(text, speed):
            chunk = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
            yield sse_event(chunk)
        final = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        yield sse_event(final)
        yield "data: [DONE]\n\n"
    except GeneratorExit:
        with lock:
            if entry.get("status") == "streaming":
                entry["status"] = "cancelled"
                entry["error"] = "Client disconnected before the stream finished"
                entry["finished_at"] = now_iso()
        raise
    else:
        if speed > 0:
            with lock:
                if entry.get("status") == "streaming":
                    entry["status"] = "completed"
                    entry["finished_at"] = now_iso()


def tool_stream_response(entry: dict[str, Any], name: str, arguments: dict[str, Any], speed: int = 0, thinking: str = ""):
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    created = int(time.time())
    model = entry["model"]
    call_id = f"call_{uuid.uuid4().hex[:16]}"
    tool_header = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": ""}}]}, "finish_reason": None}]}
    try:
        if thinking:
            yield sse_event({"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            for piece in paced_chunks(thinking, speed):
                chunk = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": reasoning_fields(piece), "finish_reason": None}]}
                yield sse_event(chunk)
            yield sse_event(tool_header)
        else:
            yield sse_event(tool_header)
        argument_text = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        for start in range(0, len(argument_text), 24):
            piece = argument_text[start:start + 24]
            chunk = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": piece}}]}, "finish_reason": None}]}
            yield sse_event(chunk)
        if not argument_text:
            chunk = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": ""}}]}, "finish_reason": None}]}
            yield sse_event(chunk)
        final = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
        yield sse_event(final)
        yield "data: [DONE]\n\n"
    except GeneratorExit:
        with lock:
            if entry.get("status") == "streaming":
                entry["status"] = "cancelled"
                entry["error"] = "Client disconnected before the stream finished"
                entry["finished_at"] = now_iso()
        raise
    else:
        if entry.get("status") == "streaming":
            with lock:
                entry["status"] = "tool_call"
                entry["finished_at"] = now_iso()


SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def as_stream(entry: dict[str, Any], text: str, speed: int = 0, thinking: str = ""):
    paced = speed > 0
    with lock:
        entry["status"] = "streaming" if paced else "completed"
        entry["response"] = text
        entry["response_kind"] = "text"
        entry["finished_at"] = None if paced else now_iso()
        if thinking:
            entry["thinking"] = thinking
    return Response(stream_response(entry, text, speed, thinking), mimetype="text/event-stream", headers=SSE_HEADERS)


def as_tool_stream(entry: dict[str, Any], name: str, arguments: dict[str, Any], speed: int = 0, thinking: str = ""):
    paced = speed > 0 and bool(thinking)
    with lock:
        entry["status"] = "streaming" if paced else "tool_call"
        entry["response_kind"] = "tool_call"
        entry["tool_call"] = {"type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
        entry["finished_at"] = None if paced else now_iso()
        if thinking:
            entry["thinking"] = thinking
    return Response(tool_stream_response(entry, name, arguments, speed, thinking), mimetype="text/event-stream", headers=SSE_HEADERS)


@app.get("/")
def dashboard():
    return render_template("index.html")


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "mock-model-provider", "time": now_iso()})


@app.get("/v1/models")
def models():
    if not auth_ok():
        return openai_error("Missing or invalid API key", "authentication_error", "invalid_api_key", 401)
    with lock:
        model_list = list(state["models"])
    return jsonify({"object": "list", "data": model_list})


@app.post("/v1/chat/completions")
def chat_completions():
    if not auth_ok():
        return openai_error("Missing or invalid API key", "authentication_error", "invalid_api_key", 401)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return openai_error("Request body must be a JSON object")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return openai_error("messages must be a non-empty array")
    entry = record_request(payload)

    with lock:
        mode = state["mode"]
        delay_ms = state["delay_ms"]
        failure_status = state["failure_status"]
        failure_message = state["failure_message"]
        filler_enabled = state["filler_enabled"]
        filler_type = state["filler_type"]
        filler_length = state["filler_length"]
        output_speed = state["output_speed"]
        thinking = state["thinking_text"] if state["thinking_enabled"] else ""

    if mode == "tool_call" and isinstance(messages[-1], dict) and messages[-1].get("role") == "tool":
        if delay_ms > 0:
            time.sleep(delay_ms / 1000)
        final_text = final_tool_text(messages)
        if payload.get("stream") is True:
            return as_stream(entry, final_text, output_speed, thinking)
        return jsonify(complete_request(entry, final_text, thinking))

    if mode == "error":
        with lock:
            entry["status"] = "failed"
            entry["error"] = failure_message
            entry["finished_at"] = now_iso()
        return openai_error(failure_message, "server_error", "mock_failure", failure_status)

    if mode == "auto":
        if delay_ms > 0:
            time.sleep(delay_ms / 1000)
        default_text = generate_filler(filler_type, filler_length) if filler_enabled else AUTO_DEFAULT_TEXT
        if payload.get("stream") is True:
            return as_stream(entry, default_text, output_speed, thinking)
        result = complete_request(entry, default_text, thinking)
        return jsonify(result)

    if mode == "tool_call":
        if delay_ms > 0:
            time.sleep(delay_ms / 1000)
        name, arguments = requested_tool(payload)
        if payload.get("stream") is True:
            return as_tool_stream(entry, name, arguments, output_speed, thinking)
        return jsonify(tool_call_for(entry, name, arguments, thinking))

    waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
    with lock:
        state["pending"][entry["id"]] = waiter
    try:
        outcome = waiter.get(timeout=MANUAL_TIMEOUT_SECONDS)
    except queue.Empty:
        with lock:
            state["pending"].pop(entry["id"], None)
            entry["status"] = "timed_out"
            entry["error"] = f"No response was dispatched within {MANUAL_TIMEOUT_SECONDS} seconds"
            entry["finished_at"] = now_iso()
        return openai_error("Timed out waiting for a manual response", "server_error", "manual_timeout", 504)

    if outcome["kind"] == "error":
        with lock:
            entry["status"] = "failed"
            entry["error"] = outcome["message"]
            entry["finished_at"] = now_iso()
        return openai_error(outcome["message"], "server_error", "manual_failure", outcome["status"])
    if outcome["kind"] == "tool_call":
        if payload.get("stream") is True:
            return as_tool_stream(entry, outcome["name"], outcome["arguments"], output_speed, thinking)
        return jsonify(tool_call_for(entry, outcome["name"], outcome["arguments"], thinking))
    if payload.get("stream") is True:
        return as_stream(entry, outcome["text"], output_speed, thinking)
    return jsonify(complete_request(entry, outcome["text"], thinking))


def _state_fingerprint_locked() -> tuple[Any, ...]:
    tool_arguments = json.dumps(state["tool_arguments"], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return (
        state["mode"],
        state["delay_ms"],
        state["failure_status"],
        state["failure_message"],
        state["tool_name"],
        tool_arguments,
        state["tool_final_text"],
        state["filler_enabled"],
        state["filler_type"],
        state["filler_length"],
        state["output_speed"],
        state["thinking_enabled"],
        state["thinking_text"],
        len(state["models"]),
        len(state["pending"]),
        tuple(
            (
                row["id"],
                row.get("status"),
                row.get("response_kind"),
                row.get("finished_at"),
                len(row.get("response") or ""),
                len(row.get("thinking") or ""),
                row.get("error"),
            )
            for row in state["requests"]
        ),
    )


@app.get("/api/state")
def api_state():
    with lock:
        fingerprint = _state_fingerprint_locked()
        if _state_cache["fingerprint"] == fingerprint:
            body = _state_cache["body"]
            etag = _state_cache["etag"]
        else:
            body = None
            etag = None
            payload = {
                "mode": state["mode"],
                "delay_ms": state["delay_ms"],
                "failure_status": state["failure_status"],
                "failure_message": state["failure_message"],
                "tool_name": state["tool_name"],
                "tool_arguments": state["tool_arguments"],
                "tool_final_text": state["tool_final_text"],
                "filler_enabled": state["filler_enabled"],
                "filler_type": state["filler_type"],
                "filler_length": state["filler_length"],
                "output_speed": state["output_speed"],
                "thinking_enabled": state["thinking_enabled"],
                "thinking_text": state["thinking_text"],
                "models": list(state["models"]),
                "requests": [dict(row) for row in state["requests"]],
                "pending_count": len(state["pending"]),
            }
    if body is None:
        body = app.json.dumps(payload)
        etag = hashlib.blake2s(body.encode("utf-8"), digest_size=16).hexdigest()
        with lock:
            _state_cache["fingerprint"] = fingerprint
            _state_cache["body"] = body
            _state_cache["etag"] = etag
    response = Response(body, mimetype="application/json")
    response.set_etag(etag)
    response.headers["Cache-Control"] = "no-cache"
    return response.make_conditional(request)


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return None


@app.post("/api/settings")
def api_settings():
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"error": "settings body must be a JSON object"}), 400

    with lock:
        current = {
            "mode": state["mode"],
            "delay_ms": state["delay_ms"],
            "failure_status": state["failure_status"],
            "failure_message": state["failure_message"],
            "tool_name": state["tool_name"],
            "tool_arguments": state["tool_arguments"],
            "tool_final_text": state["tool_final_text"],
            "filler_enabled": state["filler_enabled"],
            "filler_type": state["filler_type"],
            "filler_length": state["filler_length"],
            "output_speed": state["output_speed"],
            "thinking_enabled": state["thinking_enabled"],
            "thinking_text": state["thinking_text"],
        }

    mode = payload.get("mode")
    if mode is not None and mode not in MODES:
        return jsonify({"error": "mode must be auto, manual, error, or tool_call"}), 400
    try:
        delay_ms = int(payload.get("delay_ms", current["delay_ms"]))
        failure_status = int(payload.get("failure_status", current["failure_status"]))
    except (ValueError, TypeError):
        return jsonify({"error": "delay_ms and failure_status must be integers"}), 400
    if not 0 <= delay_ms <= 30000:
        return jsonify({"error": "delay_ms must be between 0 and 30000"}), 400
    if not 400 <= failure_status <= 599:
        return jsonify({"error": "failure_status must be between 400 and 599"}), 400
    tool_name = str(payload.get("tool_name", current["tool_name"])).strip()
    if not tool_name or not tool_name.replace("_", "").replace("-", "").isalnum():
        return jsonify({"error": "tool_name must contain only letters, numbers, _ or -"}), 400
    raw_arguments = payload.get("tool_arguments", current["tool_arguments"])
    if isinstance(raw_arguments, str):
        try:
            raw_arguments = json.loads(raw_arguments)
        except json.JSONDecodeError:
            return jsonify({"error": "tool_arguments must be valid JSON"}), 400
    if not isinstance(raw_arguments, dict):
        return jsonify({"error": "tool_arguments must be a JSON object"}), 400

    filler_enabled = current["filler_enabled"]
    if "filler_enabled" in payload:
        parsed = _parse_bool(payload["filler_enabled"])
        if parsed is None:
            return jsonify({"error": "filler_enabled must be a boolean"}), 400
        filler_enabled = parsed
    filler_type = payload.get("filler_type", current["filler_type"])
    if filler_type not in FILLER_TYPES:
        return jsonify({"error": "filler_type must be lorem or chinese"}), 400
    try:
        filler_length = int(payload.get("filler_length", current["filler_length"]))
        output_speed = int(payload.get("output_speed", current["output_speed"]))
    except (ValueError, TypeError):
        return jsonify({"error": "filler_length and output_speed must be integers"}), 400
    if not 1 <= filler_length <= MAX_FILLER_LENGTH:
        return jsonify({"error": f"filler_length must be between 1 and {MAX_FILLER_LENGTH}"}), 400
    if not 0 <= output_speed <= MAX_OUTPUT_SPEED:
        return jsonify({"error": f"output_speed must be between 0 and {MAX_OUTPUT_SPEED} characters per second"}), 400

    thinking_enabled = current["thinking_enabled"]
    if "thinking_enabled" in payload:
        parsed = _parse_bool(payload["thinking_enabled"])
        if parsed is None:
            return jsonify({"error": "thinking_enabled must be a boolean"}), 400
        thinking_enabled = parsed
    thinking_text = current["thinking_text"]
    if "thinking_text" in payload:
        if not isinstance(payload["thinking_text"], str):
            return jsonify({"error": "thinking_text must be a string"}), 400
        thinking_text = payload["thinking_text"][:MAX_THINKING_LENGTH]

    with lock:
        if mode is not None:
            state["mode"] = mode
        state["delay_ms"] = delay_ms
        state["failure_status"] = failure_status
        if "failure_message" in payload:
            state["failure_message"] = str(payload["failure_message"])[:500]
        state["tool_name"] = tool_name
        state["tool_arguments"] = raw_arguments
        if "tool_final_text" in payload:
            state["tool_final_text"] = str(payload["tool_final_text"])[:1000]
        state["filler_enabled"] = filler_enabled
        state["filler_type"] = filler_type
        state["filler_length"] = filler_length
        state["output_speed"] = output_speed
        state["thinking_enabled"] = thinking_enabled
        state["thinking_text"] = thinking_text
        return jsonify({
            "ok": True,
            "mode": state["mode"],
            "delay_ms": state["delay_ms"],
            "tool_name": state["tool_name"],
            "filler_enabled": state["filler_enabled"],
            "filler_type": state["filler_type"],
            "filler_length": state["filler_length"],
            "output_speed": state["output_speed"],
            "thinking_enabled": state["thinking_enabled"],
            "thinking_text": state["thinking_text"],
        })


@app.post("/api/requests/<request_id>/respond")
def api_respond(request_id: str):
    payload = request.get_json(silent=True) or {}
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return jsonify({"error": "text must be a non-empty string"}), 400
    with lock:
        waiter = state["pending"].get(request_id)
        if waiter is None:
            return jsonify({"error": "request is no longer pending"}), 404
        waiter.put({"kind": "response", "text": text})
        state["pending"].pop(request_id, None)
    return jsonify({"ok": True})


@app.post("/api/requests/<request_id>/tool-call")
def api_tool_call(request_id: str):
    payload = request.get_json(silent=True) or {}
    with lock:
        default_name = state["tool_name"]
        default_arguments = dict(state["tool_arguments"])
        waiter = state["pending"].get(request_id)
    name = str(payload.get("name", default_name)).strip()
    arguments = payload.get("arguments", default_arguments)
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return jsonify({"error": "arguments must be valid JSON"}), 400
    if not name or not isinstance(arguments, dict):
        return jsonify({"error": "name and arguments object are required"}), 400
    if waiter is None:
        return jsonify({"error": "request is no longer pending"}), 404
    with lock:
        waiter.put({"kind": "tool_call", "name": name, "arguments": arguments})
        state["pending"].pop(request_id, None)
    return jsonify({"ok": True})


@app.post("/api/simulate-tool-result")
def api_simulate_tool_result():
    payload = request.get_json(silent=True) or {}
    original = payload.get("request")
    call = payload.get("tool_call")
    result_text = payload.get("tool_result")
    if not isinstance(original, dict) or not isinstance(original.get("messages"), list):
        return jsonify({"error": "request must contain a messages array"}), 400
    if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
        return jsonify({"error": "tool_call must contain a function object"}), 400
    if not isinstance(result_text, str):
        return jsonify({"error": "tool_result must be a string"}), 400
    continuation = dict(original)
    continuation["stream"] = False
    continuation["messages"] = [
        *original["messages"],
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call.get("id", "call_mock"), "content": result_text},
    ]
    entry = record_request(continuation)
    text = final_tool_text(continuation["messages"])
    with lock:
        thinking = state["thinking_text"] if state["thinking_enabled"] else ""
    return jsonify(complete_request(entry, text, thinking))


@app.post("/api/requests/<request_id>/fail")
def api_fail(request_id: str):
    payload = request.get_json(silent=True) or {}
    message = str(payload.get("message", "Manually dispatched error"))[:500]
    try:
        status = int(payload.get("status", 500))
    except (TypeError, ValueError):
        return jsonify({"error": "status must be an integer"}), 400
    if not 400 <= status <= 599:
        return jsonify({"error": "status must be between 400 and 599"}), 400
    with lock:
        waiter = state["pending"].get(request_id)
        if waiter is None:
            return jsonify({"error": "request is no longer pending"}), 404
        waiter.put({"kind": "error", "message": message, "status": status})
        state["pending"].pop(request_id, None)
    return jsonify({"ok": True})


@app.post("/api/requests/clear")
def api_clear_requests():
    with lock:
        state["requests"].clear()
    return jsonify({"ok": True})


@app.after_request
def compress_response(response: Response) -> Response:
    """Gzip sizeable, non-streaming responses for clients that accept it."""
    if response.mimetype == "text/event-stream" or response.is_streamed or response.direct_passthrough:
        return response
    if not 200 <= response.status_code < 300 or response.status_code == 204:
        return response
    if "gzip" not in request.headers.get("Accept-Encoding", "").lower():
        return response
    if response.headers.get("Content-Encoding"):
        return response
    if response.content_length is not None and response.content_length < 512:
        return response
    data = response.get_data()
    if len(data) < 512:
        return response
    compressed = gzip.compress(data, compresslevel=5)
    if len(compressed) >= len(data):
        return response
    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(compressed))
    response.headers.add("Vary", "Accept-Encoding")
    return response


if __name__ == "__main__":
    host = os.environ.get("MOCK_HOST", "127.0.0.1")
    port = int(os.environ.get("MOCK_PORT", "8000"))
    app.run(host=host, port=port, threaded=True, debug=False)

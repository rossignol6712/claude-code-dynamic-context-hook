from __future__ import annotations

import argparse
import hmac
import json
import os
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


ALLOWED_KINDS = frozenset(
    {"interactive", "scheduled", "continuation", "internal", "command"}
)
RUNTIME_KINDS = frozenset({"interactive", "scheduled", "continuation"})
TURN_CONTEXT_KINDS = frozenset({"scheduled", "continuation"})
MAX_BODY_BYTES = 1_000_000


@dataclass(frozen=True)
class ActiveTurn:
    kind: str
    prompt: str
    runtime_context: str = ""
    turn_context: str = ""


class ContextStore:
    """Thread-safe state for one serialized Claude Code worker."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active: ActiveTurn | None = None
        self._pending_one_shot: str | None = None

    @property
    def one_shot_pending(self) -> bool:
        with self._lock:
            return self._pending_one_shot is not None

    def arm_one_shot(self, instruction: str) -> None:
        instruction = _required_text(instruction, "instruction")
        with self._lock:
            self._pending_one_shot = instruction

    def prepare_turn(
        self,
        *,
        kind: str,
        prompt: str,
        runtime_context: str = "",
        turn_context: str = "",
    ) -> None:
        if kind not in ALLOWED_KINDS:
            raise ValueError(f"unsupported turn kind: {kind}")
        prompt = _required_text(prompt, "prompt", strip=False)
        runtime_context = _optional_text(runtime_context, "runtime_context")
        turn_context = _optional_text(turn_context, "turn_context")

        with self._lock:
            if self._active is not None:
                raise RuntimeError("another turn is already active")
            self._active = ActiveTurn(
                kind=kind,
                prompt=prompt,
                runtime_context=runtime_context,
                turn_context=turn_context,
            )

    def clear_turn(self) -> None:
        with self._lock:
            self._active = None

    def build_context(self, prompt: str) -> str:
        """Build Hook context and consume one-shot state only on success."""
        if not isinstance(prompt, str):
            return ""

        with self._lock:
            turn = self._active
            if turn is None or prompt != turn.prompt:
                return ""

            parts: list[str] = []
            if turn.kind in RUNTIME_KINDS and turn.runtime_context:
                parts.append(f"[Runtime state]\n{turn.runtime_context}")

            if turn.kind in TURN_CONTEXT_KINDS and turn.turn_context:
                parts.append(f"[Turn context]\n{turn.turn_context}")

            should_consume_one_shot = (
                turn.kind == "interactive" and self._pending_one_shot is not None
            )
            if should_consume_one_shot:
                parts.append(f"[One-time instruction]\n{self._pending_one_shot}")

            context = "\n\n".join(parts)
            if context and should_consume_one_shot:
                self._pending_one_shot = None
            return context


def _required_text(value: Any, field: str, *, strip: bool = True) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    normalized = value.strip() if strip else value
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    return normalized


def _optional_text(value: Any, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value.strip()


class ContextHookHandler(BaseHTTPRequestHandler):
    store: ContextStore
    token: str

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return

        try:
            payload = self._read_json()
            if self.path == "/hook":
                self._handle_hook(payload)
            elif self.path == "/control/arm-once":
                self.store.arm_one_shot(payload.get("instruction"))
                self._send_json(200, {"ok": True})
            elif self.path == "/control/prepare":
                self.store.prepare_turn(
                    kind=payload.get("kind"),
                    prompt=payload.get("prompt"),
                    runtime_context=payload.get("runtime_context", ""),
                    turn_context=payload.get("turn_context", ""),
                )
                self._send_json(200, {"ok": True})
            elif self.path == "/control/clear":
                self.store.clear_turn()
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"error": "not found"})
        except RuntimeError as exc:
            self._send_json(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})

    def _handle_hook(self, payload: dict[str, Any]) -> None:
        if payload.get("hook_event_name") != "UserPromptSubmit":
            self._send_json(200, {})
            return

        context = self.store.build_context(payload.get("prompt"))
        if not context:
            self._send_json(200, {})
            return

        self._send_json(
            200,
            {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": context,
                }
            },
        )

    def _authorized(self) -> bool:
        actual = self.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        return hmac.compare_digest(actual, expected)

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ValueError("request body size is invalid")

        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        # Do not copy prompts or Authorization headers into demo logs.
        return


def make_handler(store: ContextStore, token: str) -> type[ContextHookHandler]:
    class ConfiguredHandler(ContextHookHandler):
        pass

    ConfiguredHandler.store = store
    ConfiguredHandler.token = token
    return ConfiguredHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Claude Code context Hook server")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    token = os.environ.get("DEMO_HOOK_TOKEN", "")
    if not token:
        raise SystemExit("DEMO_HOOK_TOKEN is required")

    server = ThreadingHTTPServer(
        ("127.0.0.1", args.port), make_handler(ContextStore(), token)
    )
    print(f"Context Hook listening on http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()


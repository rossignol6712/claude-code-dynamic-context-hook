from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


DEFAULT_SERVER_URL = "http://127.0.0.1:8765"
TURN_KINDS = ("interactive", "scheduled", "continuation", "internal", "command")


def post_json(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    token = os.environ.get("DEMO_HOOK_TOKEN", "")
    if not token:
        raise RuntimeError("DEMO_HOOK_TOKEN is required")

    base_url = os.environ.get("DEMO_HOOK_URL", DEFAULT_SERVER_URL).rstrip("/")
    request = Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=5) as response:
            raw = response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"context server returned {exc.code}: {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"context server is unavailable: {exc.reason}") from exc

    if not raw:
        return {}
    decoded = json.loads(raw)
    if not isinstance(decoded, dict):
        raise RuntimeError("context server returned a non-object JSON response")
    return decoded


def run_ask(args: argparse.Namespace) -> int:
    post_json(
        "/control/prepare",
        {
            "kind": args.kind,
            "prompt": args.prompt,
            "runtime_context": args.runtime,
            "turn_context": args.turn_context,
        },
    )
    try:
        completed = subprocess.run(
            [args.claude_bin, "-p", args.prompt, "--output-format", "text"],
            check=False,
            env=os.environ.copy(),
        )
        return completed.returncode
    finally:
        try:
            post_json("/control/clear", {})
        except RuntimeError as exc:
            print(f"warning: failed to clear active turn: {exc}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run serialized Claude Code turns")
    subparsers = parser.add_subparsers(dest="command", required=True)

    arm = subparsers.add_parser("arm-once", help="arm a one-time instruction")
    arm.add_argument("instruction")

    ask = subparsers.add_parser("ask", help="prepare context and run claude -p")
    ask.add_argument("kind", choices=TURN_KINDS)
    ask.add_argument("prompt")
    ask.add_argument("--runtime", default="")
    ask.add_argument("--turn-context", default="")
    ask.add_argument("--claude-bin", default="claude")

    subparsers.add_parser("clear", help="clear a stale active turn")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "arm-once":
            post_json("/control/arm-once", {"instruction": args.instruction})
            print("One-time instruction armed.")
            return 0
        if args.command == "clear":
            post_json("/control/clear", {})
            print("Active turn cleared.")
            return 0
        return run_ask(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())


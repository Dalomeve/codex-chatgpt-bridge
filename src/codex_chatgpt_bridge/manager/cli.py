"""Bridge Manager command-line entrypoint."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from ..config import default_config_path
from .agent import ManagerAgent
from .models import ManagementAction
from .service import BridgeManager
from .tunnel import TunnelManager


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="codex-chatgpt-bridge-manager",
        description="Deterministic daily operator for Codex ChatGPT Bridge v2.",
    )
    parser.add_argument("--config", type=Path, default=default_config_path())
    parser.add_argument("--tunnel-alias", default="codex-chatgpt-bridge")
    parser.add_argument("--tunnel-client-bin", default=None)
    subparsers = parser.add_subparsers(dest="command", required=True)
    ask = subparsers.add_parser("ask", help="Use the strict natural-language Manager adapter")
    ask.add_argument("request")
    action = subparsers.add_parser("action", help="Execute a structured deterministic action")
    action.add_argument("name")
    action.add_argument("--arguments", default="{}", help="JSON object with action arguments")
    args = parser.parse_args()

    runtime_key_path = args.config.resolve(strict=False).parent / "tunnel-runtime.key"
    runtime_key_reference = f"file:{runtime_key_path}" if runtime_key_path.is_file() else None
    tunnel = TunnelManager(
        args.tunnel_alias,
        binary=args.tunnel_client_bin,
        runtime_api_key=runtime_key_reference,
    )
    agent = ManagerAgent(BridgeManager(args.config, tunnel_alias=args.tunnel_alias, tunnel=tunnel))
    if args.command == "ask":
        response = agent.handle(args.request)
    else:
        try:
            arguments: Any = json.loads(args.arguments)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"--arguments must be valid JSON: {exc}") from exc
        if not isinstance(arguments, dict):
            raise SystemExit("--arguments must be a JSON object")
        try:
            request = ManagementAction(action=args.name, arguments=arguments)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        response = agent.submit(request)

    print(response.model_dump_json(indent=2))
    if response.status == "confirmation_required":
        answer = input("明确授权此次具体权限提升？ ")
        response = agent.handle(answer)
        print(response.model_dump_json(indent=2))
    if response.status == "error":
        raise SystemExit(1)


if __name__ == "__main__":
    main()

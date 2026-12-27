"""Operator CLI. No environment fallback for the private agent root."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .contracts import MAX_WAV, MODELS, ListeningRequest
from .isolation import private_json
from .runtime import AgentListening


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m oida.agent_listening")
    parser.add_argument(
        "--root", required=True, type=Path, help="absolute private operator directory"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="offline, no login or process")
    discovery = commands.add_parser("discover", help="authenticated, no audio")
    discovery.add_argument("harness", choices=MODELS)
    probe = commands.add_parser("probe", help="one paid, synthetic-only qualification attempt")
    probe.add_argument("harness", choices=MODELS)
    probe.add_argument("--deployment-id", required=True)
    probe.add_argument("--effort", required=True)
    probe.add_argument("--operation", required=True)
    probe.add_argument("--allow-synthetic-audio", action="store_true", required=True)
    listen = commands.add_parser(
        "listen", help="one external submission under an exact private grant"
    )
    listen.add_argument("--grant", required=True, type=Path)
    listen.add_argument("--wav", required=True, type=Path)
    receipt = commands.add_parser("receipt", help="local usage record only")
    receipt.add_argument("operation")
    reconcile = commands.add_parser(
        "reconcile", help="settle a held call using confirmed provider evidence"
    )
    reconcile.add_argument("operation")
    reconcile.add_argument("--reported-tokens", required=True, type=int)
    reconcile.add_argument("--confirmed-terminal", action="store_true", required=True)
    args = parser.parse_args(argv)
    service = AgentListening(args.root)
    try:
        if args.command == "status":
            result = service.status()
        elif args.command == "discover":
            result = service.discover(args.harness)
        elif args.command == "receipt":
            record = service.ledger.receipt(args.operation)
            result = {"status": "ready" if record else "missing", "receipt": record}
        elif args.command == "reconcile":
            record = service.ledger.reconcile(
                args.operation, args.reported_tokens, confirmed_terminal=args.confirmed_terminal
            )
            result = {"status": "ready", "receipt": record}
        elif args.command == "probe":
            target = dict(
                harness=args.harness,
                model_id=MODELS[args.harness],
                effort=args.effort,
                deployment_id=args.deployment_id,
            )
            result = service.probe(
                target, args.operation, allow_synthetic_audio=args.allow_synthetic_audio
            )
        else:

            def read_grant():
                return ListeningRequest.model_validate(private_json(args.grant))

            request = read_grant()
            with args.wav.open("rb") as stream:
                audio = stream.read(MAX_WAV + 1)
            result = service.listen(
                request, audio, authorize=lambda current: current == read_grant()
            )
    except Exception:
        result = {"status": "refused", "error": "invalid_local_input"}
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    return 0 if result["status"] in ("completed", "ready", "disabled") else 1


if __name__ == "__main__":
    raise SystemExit(main())

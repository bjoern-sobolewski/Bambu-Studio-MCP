"""Run one operation and return one JSON document."""

import json
import sys
from inspect import signature
from typing import get_type_hints

from pydantic import TypeAdapter, ValidationError

from .operations import TOOLS


def invoke(name: str, arguments: dict):
    if name not in TOOLS or not isinstance(arguments, dict):
        raise ValueError("Provide a known operation and a JSON object.")
    operation = TOOLS[name]
    try:
        bound = signature(operation).bind(**arguments)
        hints = get_type_hints(operation)
        values = {
            key: TypeAdapter(hints[key]).validate_python(value, strict=True)
            for key, value in bound.arguments.items()
        }
    except (TypeError, ValidationError):
        raise ValueError(f"Invalid arguments for {name}. Run 'list' for signatures.") from None
    return operation(**values)


def run(args: list[str]):
    if args in (["list"], ["--help"]):
        return {name: str(signature(tool)) for name, tool in TOOLS.items()}
    if not 1 <= len(args) <= 2:
        raise ValueError("Usage: run.py list | <operation> [JSON | -]")
    payload = args[1] if len(args) == 2 else "{}"
    if payload == "-":
        payload = sys.stdin.read(65537)
    if len(payload) > 65536:
        raise ValueError("Input exceeds 64 KiB.")
    return invoke(args[0], json.loads(payload))


def main():
    try:
        result = run(sys.argv[1:])
        output = {"ok": True, "result": result}
    except (ValueError, RuntimeError, TimeoutError) as error:
        output = {"ok": False, "error": str(error)}
    except Exception as error:  # noqa: BLE001 - Keep OS and COM details out of JSON.
        output = {
            "ok": False,
            "error": f"{type(error).__name__}. Check Studio and the selected project.",
        }
    print(json.dumps(output, allow_nan=False))
    return 0 if output["ok"] else 1

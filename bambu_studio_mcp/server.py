"""Expose shared Bambu Studio operations over MCP stdio."""

import json
from collections.abc import Callable
from functools import wraps
from typing import Any

from mcp.server import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from . import __version__
from .operations import LOCAL_ACTIONS, PRINTER_ACTIONS, READ_ONLY, TOOLS

_OBJECT_TOOLS = {
    "inspect_objects": "Inspect 3MF objects and parts",
    "edit_objects": "Preview or save 3MF object edits",
}


def _report_operation_errors(operation: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(operation)
    def call(**arguments: Any) -> Any:
        try:
            result = operation(**arguments)
            if operation.__name__ in _OBJECT_TOOLS:
                # Legacy clients receive the same fields as structured clients, without pretty-print overhead.
                return CallToolResult(
                    structured_content=result,
                    content=[
                        TextContent(
                            type="text",
                            text=json.dumps(
                                result, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                            ),
                        )
                    ],
                )
            if (
                operation.__name__
                in {"inspect_viewport", "inspect_preset_warning", "get_camera_snapshot"}
                and "png_base64" in result
            ):
                metadata = {key: value for key, value in result.items() if key != "png_base64"}
                content = [
                    ImageContent(type="image", mime_type="image/png", data=result["png_base64"])
                ]
                if "snapshot_id" in metadata:
                    content.append(TextContent(type="text", text=json.dumps(metadata)))
                return CallToolResult(structured_content=metadata, content=content)
            return result
        except (ValueError, TimeoutError, RuntimeError) as error:
            return CallToolResult(
                is_error=True, content=[TextContent(type="text", text=str(error))]
            )

    return call


def main() -> None:
    server = MCPServer(
        "Bambu Studio MCP",
        version=__version__,
        instructions="Whenever this MCP lacks a needed feature, call log_missing_feature once per occurrence. Omit private details.",
        log_level="ERROR",
        subscriptions=False,
    )
    for name, operation in TOOLS.items():
        server.add_tool(
            _report_operation_errors(operation),
            name=name,
            title=_OBJECT_TOOLS.get(name),
            annotations=ToolAnnotations(
                read_only_hint=name in READ_ONLY,
                destructive_hint=None if name in READ_ONLY else name not in LOCAL_ACTIONS,
                open_world_hint=name in PRINTER_ACTIONS or name == "get_camera_snapshot",
            ),
        )
    server.run(transport="stdio")

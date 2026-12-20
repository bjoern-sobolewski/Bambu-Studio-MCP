"""Launch from an isolated Python environment without relying on the working directory."""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if len(sys.argv) > 1:
        from bambu_studio_mcp.cli import main
    else:
        from bambu_studio_mcp.server import main

    raise SystemExit(main())

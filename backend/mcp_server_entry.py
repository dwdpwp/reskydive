"""Entry point for the Reskydive MCP stdio server.

Runs exactly the same server as ``python -m app.mcp_server``.  It lives outside
the ``app`` package so MCP clients that do not honor a working directory (for
example Claude Desktop or Codex) can launch it by absolute path, and so
PyInstaller can execute it as a top-level script (``__main__``), which would
otherwise break the relative imports inside ``app/mcp_server.py``.
"""

from app.mcp_server import main

if __name__ == "__main__":
    raise SystemExit(main())

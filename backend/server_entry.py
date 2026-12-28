"""PyInstaller entry point for reskydive-brain.

Runs exactly the same server as ``python -m app.server``.  It lives outside the
``app`` package because PyInstaller executes the entry file as a top-level
script (``__main__``), which would break the relative imports inside
``app/server.py``.  The dev entry point remains ``python -m app.server``.
"""

from app.server import main

if __name__ == "__main__":
    main()

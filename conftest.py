"""Pytest bootstrap: put the project root on sys.path even under ``python -I``.

With isolated mode (``-I``) neither ``PYTHONPATH`` nor a ``.pth`` file is
honoured, but pytest always inserts the rootdir containing this conftest into
``sys.path`` before collecting tests.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

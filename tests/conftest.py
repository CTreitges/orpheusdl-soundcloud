"""Makes the OrpheusDL core (`utils`) and this repo as package `soundcloud` importable.

ORPHEUSDL_CORE points at a checkout of bascurtiz/OrpheusDL with its requirements installed:
    ORPHEUSDL_CORE=<checkout> python -m pytest
"""

import importlib.util
import os
import socket
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = os.environ.get("ORPHEUSDL_CORE")

if not CORE or not (Path(CORE) / "utils" / "models.py").is_file():
    raise pytest.UsageError("Set ORPHEUSDL_CORE to a checkout of https://github.com/bascurtiz/OrpheusDL")

sys.path.insert(0, CORE)
_spec = importlib.util.spec_from_file_location(
    "soundcloud", REPO / "__init__.py", submodule_search_locations=[str(REPO)]
)
_pkg = importlib.util.module_from_spec(_spec)
sys.modules["soundcloud"] = _pkg
_spec.loader.exec_module(_pkg)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing may leave the machine, not even when a fix is missing."""
    def local_only(host, *args, **kwargs):
        assert host in ("127.0.0.1", "localhost"), f"real connection to {host}"
        return getaddrinfo(host, *args, **kwargs)

    getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", local_only)

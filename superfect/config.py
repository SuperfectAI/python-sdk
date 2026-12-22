import threading
from typing import Any

from superfect import rpc

_cache: dict = {}
_lock = threading.Lock()


def all() -> dict:
    with _lock:
        if "values" not in _cache:
            _cache["values"] = rpc.call("config.get")
        return dict(_cache["values"])


def get(name: str, default: Any = None) -> Any:
    return all().get(name, default)

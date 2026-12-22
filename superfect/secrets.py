import time
import threading
from typing import Optional

from superfect import rpc
from superfect.errors import SetupError

CACHE_SECONDS = 60.0

_cache: dict = {}
_lock = threading.Lock()


def get(name: str, default: Optional[str] = None) -> Optional[str]:
    if not isinstance(name, str) or not name.isupper():
        raise SetupError("secret names are UPPER_CASE, as declared in superfect.yaml")
    now = time.monotonic()
    with _lock:
        cached = _cache.get(name)
    if cached and now - cached[0] < CACHE_SECONDS:
        value = cached[1]
    else:
        value = rpc.call("secrets.get", name=name)["value"]
        with _lock:
            _cache[name] = (now, value)
    return default if value is None else value


def clear() -> None:
    with _lock:
        _cache.clear()

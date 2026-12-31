import os
import time
import threading
from typing import Any

import requests

from superfect import wire
from superfect.context import ctx
from superfect.errors import Unavailable, from_wire

IDLE_SECONDS = 2.0

_local = threading.local()


def _session() -> requests.Session:
    session = getattr(_local, "session", None)
    if session is not None and time.monotonic() - getattr(_local, "used", 0.0) > IDLE_SECONDS:
        session.close()
        session = None
    if session is None:
        session = _local.session = requests.Session()
    return session


def _post(url: str, body: str, timeout: float, headers: dict) -> requests.Response:
    session = _session()
    try:
        return session.post(url, data=body, timeout=(2, timeout), headers=headers)
    finally:
        _local.used = time.monotonic()


def base_url() -> str:
    return os.environ.get("SF_RPC_URL", "http://rpc:8080").rstrip("/")


def call(method: str, **params: Any) -> Any:
    current = ctx()
    timeout = current.remaining()
    if not timeout:
        raise Unavailable("The function timed out", reason="function_timeout")
    try:
        response = _post(f"{base_url()}/rpc/{method}", wire.dumps(params), timeout, {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {current.token}",
            "X-Request-ID": current.request_id,
        })
        data = wire.loads(response.text)
    except (requests.RequestException, ValueError) as e:
        raise Unavailable(f"Couldn't reach the runtime: {e}", reason="runtime_unavailable") from None
    if isinstance(data, dict) and data.get("ok"):
        return data.get("result")
    raise from_wire(data.get("error") if isinstance(data, dict) else None)

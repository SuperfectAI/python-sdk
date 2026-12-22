import os
import threading
from typing import Any

import requests

from superfect import wire
from superfect.context import ctx
from superfect.errors import Unavailable, from_wire

_local = threading.local()


def _session() -> requests.Session:
    session = getattr(_local, "session", None)
    if session is None:
        session = _local.session = requests.Session()
    return session


def base_url() -> str:
    return os.environ.get("SF_RPC_URL", "http://rpc:8080").rstrip("/")


def call(method: str, **params: Any) -> Any:
    current = ctx()
    timeout = max(0.5, current.remaining())
    try:
        response = _session().post(f"{base_url()}/rpc/{method}", data=wire.dumps(params), timeout=(2, timeout), headers={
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

from typing import Any

from superfect import rpc


def _send(level: str, message: str, fields: dict) -> None:
    rpc.call("log", level=level, message=str(message), fields=fields or None)


def debug(message: str, **fields: Any) -> None:
    _send("debug", message, fields)


def info(message: str, **fields: Any) -> None:
    _send("info", message, fields)


def warning(message: str, **fields: Any) -> None:
    _send("warning", message, fields)


def error(message: str, **fields: Any) -> None:
    _send("error", message, fields)

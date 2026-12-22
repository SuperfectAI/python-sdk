from typing import Any

from superfect import rpc


def send(template: str, to_user, subject: str, **values: Any) -> None:
    rpc.call("mail.send", template=template, to_user=to_user, subject=subject, vars=values)

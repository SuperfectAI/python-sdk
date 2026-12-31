from typing import Iterable, Optional

from bson import ObjectId

from superfect import rpc


def profiles(ids: Iterable) -> dict:
    return rpc.call("users.profiles", ids=list(ids))


def has_two_factor(user_id) -> bool:
    return bool(rpc.call("users.has_two_factor", user_id=user_id))


def email_verified(user_id) -> bool:
    return bool(rpc.call("users.email_verified", user_id=user_id))


def notify(user_id, title: str, message: str, link: Optional[str] = None) -> ObjectId:
    return rpc.call("users.notify", user_id=user_id, title=title, message=message, link=link)["id"]

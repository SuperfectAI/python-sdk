from typing import Any

from superfect import rpc


def publish(channel: str, data: Any) -> bool:
    return bool(rpc.call("realtime.publish", channel=channel, data=data)["sent"])


def push_to_user(user_id, event: str, data: Any) -> bool:
    return publish(f"user:{user_id}", {"event": event, "data": data})


def members(channel: str) -> list:
    return list(rpc.call("realtime.members", channel=channel)["members"])


def recheck(channel: str) -> bool:
    return bool(rpc.call("realtime.recheck", channel=channel)["sent"])

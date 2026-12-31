import time
import datetime
import contextvars
from dataclasses import dataclass, field
from typing import Optional

from bson import ObjectId

from superfect.errors import SetupError

BASE_URL_KINDS = ("page_info", "sitemap")


@dataclass(frozen=True)
class Context:
    kind: str
    name: str
    viewer: Optional[ObjectId]
    privilege: str
    request_id: str
    now: datetime.datetime
    deadline: float
    token: str = field(repr=False)
    event_id: Optional[str] = None
    depth: int = 1
    signed_in_at: Optional[datetime.datetime] = None
    base_url: Optional[str] = None

    @property
    def signed_in(self) -> bool:
        return self.viewer is not None

    def recently_signed_in(self, minutes: float = 10) -> bool:
        if self.signed_in_at is None:
            return False
        return datetime.datetime.now(datetime.timezone.utc) - self.signed_in_at <= datetime.timedelta(minutes=minutes)

    @property
    def system(self) -> bool:
        return self.privilege == "system"

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.time())

    @classmethod
    def from_wire(cls, data: dict) -> "Context":
        viewer = data.get("viewer")
        stamp = data.get("signed_in_at")
        valid = isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and viewer
        base_url = data.get("base_url") if data["kind"] in BASE_URL_KINDS else None
        return cls(
            kind=data["kind"], name=data["name"],
            viewer=viewer if isinstance(viewer, ObjectId) else (ObjectId(viewer) if viewer else None),
            privilege=data.get("privilege", "user"), request_id=data.get("request_id", ""),
            now=data["now"], deadline=float(data["deadline"]), token=data["token"],
            event_id=data.get("event_id"), depth=int(data.get("depth", 1)),
            signed_in_at=datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc) if valid else None,
            base_url=base_url if isinstance(base_url, str) and base_url else None,
        )


_current: contextvars.ContextVar = contextvars.ContextVar("superfect_context")


def ctx() -> Context:
    found = _current.get(None)
    if found is None:
        raise SetupError("ctx() only works while the runtime is running one of your functions")
    return found


def activate(context: Context) -> contextvars.Token:
    return _current.set(context)


def reset(token: contextvars.Token) -> None:
    _current.reset(token)

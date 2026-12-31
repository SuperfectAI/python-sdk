import re
import json
import hashlib
import inspect
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence, Union

from superfect.errors import SetupError

SDK_VERSION = 1
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
PRIVILEGES = ("user", "system")
HOOK_EVENTS = ("before_insert", "before_update", "before_delete", "after_insert", "after_update", "after_delete")
USER_EVENTS = ("sessions_ended",)
PARAM = re.compile(r"<([A-Za-z_][A-Za-z0-9_]*)>")
RATE_KEYS = ("ip", "user")
CHANNEL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
RESERVED_CHANNELS = ("user",)
CHANNEL_RULE = re.compile(r"^(signed_in|user|can_read:[a-z][a-z0-9_]{0,63})$")
CHANNEL_MAX_RATE = 60
CHANNEL_MAX_BYTES = 16384
CHANNEL_EVENTS = {"authorize": ["channel_id"], "on_join": ["channel_id"], "on_leave": ["channel_id", "reason"],
                  "on_publish": ["channel_id", "data"]}
WEBHOOK_VERIFY = {
    "stripe": {"signature_header": "Stripe-Signature", "timestamp_header": None, "id_field": "id", "id_header": None},
    "github": {"signature_header": "X-Hub-Signature-256", "timestamp_header": None, "id_field": None, "id_header": "X-GitHub-Delivery"},
    "hmac-sha256": {"signature_header": "X-Signature", "timestamp_header": "X-Timestamp", "id_field": "id", "id_header": None},
}
WEBHOOK_PATH = re.compile(r"^/hooks(/[A-Za-z0-9_.~-]+)+$")
SECRET_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
PAGE_PATTERN = re.compile(r"^(/|(/([A-Za-z0-9_.~-]+|<[A-Za-z_][A-Za-z0-9_]*>))+)$")
RESERVED_PAGES = ("/api", "/auth", "/hooks", "/realtime", "/.well-known", "/api-docs", "/_dev", "/_sf", "/rpc", "/health")
MAX_PAGES = 50
MAX_PATTERN = 200
MAX_PATTERNS_TOTAL = 2000

Rate = Union[str, Sequence]


@dataclass
class Function:
    kind: str
    name: str
    func: Callable
    spec: dict = field(default_factory=dict)

    def manifest(self) -> dict:
        return {"name": self.name, **self.spec}


class Registry:
    def __init__(self) -> None:
        self.functions: dict = {}
        self.channels: dict = {}
        self.rooms: dict = {}

    def add(self, kind: str, func: Callable, spec: dict) -> Callable:
        name = function_name(func)
        if name in self.functions:
            raise SetupError(f"{name} is registered twice")
        self.functions[name] = Function(kind, name, func, spec)
        return func

    def lookup(self, kind: str, name: str) -> Optional[Function]:
        found = self.functions.get(name)
        return found if found is not None and found.kind == kind else None

    def of_kind(self, kind: str) -> list:
        return [entry for entry in self.functions.values() if entry.kind == kind]

    def manifest(self) -> dict:
        groups: dict = {"routes": [], "hooks": [], "jobs": [], "tasks": [], "channels": [], "webhooks": []}
        plural = {"route": "routes", "hook": "hooks", "job": "jobs", "task": "tasks", "channel": "channels", "webhook": "webhooks",
                  "page_info": "pages", "sitemap": "sitemap"}
        for name in sorted(self.functions):
            entry = self.functions[name]
            if entry.kind != "channel":
                groups.setdefault(plural[entry.kind], []).append(entry.manifest())
        groups["channels"] = [self.channels[name].manifest() for name in sorted(self.channels)]
        groups["rooms"] = [self.rooms[name].manifest() for name in sorted(self.rooms)]
        return {"sdk": SDK_VERSION, **groups}

    def clear(self) -> None:
        self.functions.clear()
        self.channels.clear()
        self.rooms.clear()


registry = Registry()


def manifest_hash(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def function_name(func: Callable) -> str:
    module = func.__module__.rsplit(".", 1)[-1]
    return f"{module}.{func.__name__}"


def _where(func: Callable) -> str:
    return function_name(func)


def _privilege(func: Callable, privilege: str) -> str:
    if privilege not in PRIVILEGES:
        raise SetupError(f"{_where(func)}: privilege must be 'user' or 'system'")
    return privilege


def _schema(func: Callable, label: str, value: Optional[dict]) -> Optional[dict]:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise SetupError(f"{_where(func)}: {label} must be a schema dict like {{'title': {{'type': 'string'}}}}")
    try:
        json.dumps(value)
    except TypeError:
        raise SetupError(f"{_where(func)}: {label} must only contain plain JSON values") from None
    return value


def _rates(func: Callable, rate: Optional[Rate]) -> list:
    if rate is None:
        return []
    entries = [rate] if isinstance(rate, (str, tuple)) else list(rate)
    rates = []
    for entry in entries:
        limit, key = (entry, "ip") if isinstance(entry, str) else tuple(entry)
        if not isinstance(limit, str) or key not in RATE_KEYS:
            raise SetupError(f"{_where(func)}: rate must be like '30/minute' or ('30/minute', 'user')")
        rates.append([limit, key])
    return rates


def _accepts(func: Callable, names: Sequence[str]) -> None:
    params = inspect.signature(func).parameters
    if any(param.kind == param.VAR_KEYWORD for param in params.values()):
        return
    missing = [name for name in names if name not in params]
    if missing:
        raise SetupError(f"{_where(func)}: add parameter{'s' if len(missing) > 1 else ''} {', '.join(missing)}")


def route(path: str, methods: Union[str, Sequence[str]] = "GET", *, response: dict, auth: Union[bool, str] = True,
          rate: Optional[Rate] = None, body: Optional[dict] = None, query: Optional[dict] = None,
          privilege: str = "user", summary: str = "", timeout: Optional[float] = None) -> Callable:
    def decorator(func: Callable) -> Callable:
        verbs = [methods.upper()] if isinstance(methods, str) else [method.upper() for method in methods]
        if not verbs or any(verb not in METHODS for verb in verbs):
            raise SetupError(f"{_where(func)}: methods must be some of {', '.join(METHODS)}")
        if not (auth is True or auth is False or auth == "optional"):
            raise SetupError(f"{_where(func)}: auth must be True, False or 'optional'")
        if response is None:
            raise SetupError(f"{_where(func)}: response schema is required")
        params = PARAM.findall(path)
        _accepts(func, [*params, *(["body"] if body is not None else []), *(["query"] if query is not None else [])])
        spec = {
            "path": path, "methods": verbs, "auth": auth, "rate": _rates(func, rate),
            "body": _schema(func, "body", body), "query": _schema(func, "query", query),
            "response": _schema(func, "response", response), "privilege": _privilege(func, privilege),
            "summary": summary or (inspect.getdoc(func) or "").split("\n")[0],
        }
        if timeout is not None:
            spec["timeout"] = timeout
        return registry.add("route", func, spec)
    return decorator


def webhook(path: str, *, verify: str, secret: str, privilege: str = "user", rate: Optional[Rate] = None,
            signature_header: Optional[str] = None, timestamp_header: Optional[str] = None, id_field: Optional[str] = None,
            id_header: Optional[str] = None, timeout: Optional[float] = None, summary: str = "") -> Callable:
    def decorator(func: Callable) -> Callable:
        where = _where(func)
        if not isinstance(path, str) or not WEBHOOK_PATH.match(path):
            raise SetupError(f"{where}: path must start with /hooks/, like /hooks/stripe (no <parameters>)")
        if verify not in WEBHOOK_VERIFY:
            raise SetupError(f"{where}: verify must be one of {', '.join(WEBHOOK_VERIFY)}")
        if not isinstance(secret, str) or not SECRET_NAME.match(secret):
            raise SetupError(f"{where}: secret is the NAME of a secret listed in superfect.yaml, like 'STRIPE_WEBHOOK_SECRET'")
        defaults = WEBHOOK_VERIFY[verify]
        chosen = {"signature_header": signature_header or defaults["signature_header"],
                  "timestamp_header": timestamp_header if timestamp_header is not None else defaults["timestamp_header"],
                  "id_field": id_field if id_field is not None or id_header else defaults["id_field"],
                  "id_header": id_header if id_header is not None else defaults["id_header"]}
        chosen = {key: (None if value == "" else value) for key, value in chosen.items()}
        for key in ("signature_header", "timestamp_header", "id_header"):
            if chosen[key] is not None and not HEADER_NAME.match(chosen[key]):
                raise SetupError(f"{where}: {key} must be a header name like 'X-Signature'")
        if chosen["id_field"] is not None and not isinstance(chosen["id_field"], str):
            raise SetupError(f"{where}: id_field is the name of a top-level field in the event, like 'id'")
        _accepts(func, ["event"])
        spec = {"path": path, "verify": verify, "secret": secret, **chosen, "rate": _rates(func, rate),
                "privilege": _privilege(func, privilege), "summary": summary or (inspect.getdoc(func) or "").split("\n")[0]}
        if timeout is not None:
            spec["timeout"] = timeout
        return registry.add("webhook", func, spec)
    return decorator


def hook(resource: str, event: str, *, privilege: str = "user") -> Callable:
    def decorator(func: Callable) -> Callable:
        if event in USER_EVENTS:
            if resource != "users":
                raise SetupError(f"{_where(func)}: {event} hooks are on users, like @hook('users', '{event}', privilege='system')")
            if privilege != "system":
                raise SetupError(f"{_where(func)}: a users hook runs with no one signed in, so it needs privilege='system'")
        elif event not in HOOK_EVENTS:
            raise SetupError(f"{_where(func)}: event must be one of {', '.join(HOOK_EVENTS + USER_EVENTS)}")
        if not isinstance(resource, str) or not resource:
            raise SetupError(f"{_where(func)}: name the resource, like 'posts'")
        _accepts(func, ["changes", "original"] if event.endswith("_update") else ["doc"])
        return registry.add("hook", func, {"resource": resource, "event": event, "privilege": _privilege(func, privilege)})
    return decorator


def job(cron: str, *, privilege: str = "user") -> Callable:
    def decorator(func: Callable) -> Callable:
        if not isinstance(cron, str) or len(cron.split()) != 5:
            raise SetupError(f"{_where(func)}: cron must have 5 fields, like '*/5 * * * *'")
        return registry.add("job", func, {"cron": cron, "privilege": _privilege(func, privilege)})
    return decorator


def task(func: Optional[Callable] = None, *, privilege: str = "user") -> Callable:
    def decorator(inner: Callable) -> Callable:
        _accepts(inner, ["input"])
        return registry.add("task", inner, {"privilege": _privilege(inner, privilege)})
    return decorator(func) if func is not None else decorator


def page_pattern(pattern: Any) -> bool:
    return (isinstance(pattern, str) and len(pattern) <= MAX_PATTERN and bool(PAGE_PATTERN.match(pattern))
            and not any(part in (".", "..") for part in pattern.split("/")))


def reserved_page(pattern: str) -> bool:
    lowered = pattern.lower()
    return any(lowered == prefix or lowered.startswith(prefix + "/") or (prefix == "/api-docs" and lowered.startswith(prefix))
               for prefix in RESERVED_PAGES)


def page_info(pattern: str, *, privilege: str = "user") -> Callable:
    def decorator(func: Callable) -> Callable:
        where = _where(func)
        if not page_pattern(pattern):
            raise SetupError(f"{where}: pattern must be a page address like /plants/<plant_id> or /, up to {MAX_PATTERN} characters")
        if reserved_page(pattern):
            raise SetupError(f"{where}: {pattern} is under a path the API or the platform uses ({', '.join(RESERVED_PAGES)})")
        names = PARAM.findall(pattern)
        if len(set(names)) != len(names):
            raise SetupError(f"{where}: the <parts> of {pattern} must have different names")
        pages = registry.of_kind("page_info")
        if len(pages) >= MAX_PAGES:
            raise SetupError(f"{where}: an app can have at most {MAX_PAGES} @page_info patterns")
        if sum(len(entry.spec["pattern"]) for entry in pages) + len(pattern) > MAX_PATTERNS_TOTAL:
            raise SetupError(f"{where}: the @page_info patterns can be at most {MAX_PATTERNS_TOTAL} characters in all")
        shape = PARAM.sub("<>", pattern)
        for entry in pages:
            if PARAM.sub("<>", entry.spec["pattern"]) == shape:
                raise SetupError(f"{where}: {pattern} matches the same pages as {entry.name}")
        _accepts(func, names)
        return registry.add("page_info", func, {"pattern": pattern, "privilege": _privilege(func, privilege)})
    return decorator


def sitemap(func: Optional[Callable] = None, *, privilege: str = "user") -> Callable:
    def decorator(inner: Callable) -> Callable:
        for entry in registry.of_kind("sitemap"):
            raise SetupError(f"{_where(inner)}: an app has one @sitemap, and {entry.name} is already it")
        return registry.add("sitemap", inner, {"privilege": _privilege(inner, privilege)})
    return decorator(func) if func is not None else decorator


class Channel:
    def __init__(self, name: str, rule: Optional[str], publish_schema: Optional[dict], echo: bool, presence: bool,
                 privilege: str, target: Registry, rate: int = 20, max_bytes: int = 4096, ack: bool = True,
                 volatile: bool = False) -> None:
        self.name = name
        self.rule = rule
        self.publish_schema = publish_schema
        self.echo = echo
        self.presence = presence
        self.privilege = privilege
        self.options = {"rate": rate, "max_bytes": max_bytes, "ack": ack, "volatile": volatile}
        self.handlers: dict = {}
        self._registry = target

    def _handler(self, event: str) -> Callable:
        def decorator(func: Callable) -> Callable:
            if event in self.handlers:
                raise SetupError(f"channel {self.name!r} already has an {event} handler ({self.handlers[event]})")
            _accepts(func, CHANNEL_EVENTS[event])
            self._registry.add("channel", func, {"channel": self.name, "event": event, "privilege": self.privilege})
            self.handlers[event] = function_name(func)
            return func
        return decorator

    def authorize(self, func: Callable) -> Callable:
        return self._handler("authorize")(func)

    def on_join(self, func: Callable) -> Callable:
        return self._handler("on_join")(func)

    def on_leave(self, func: Callable) -> Callable:
        return self._handler("on_leave")(func)

    def on_publish(self, func: Callable) -> Callable:
        return self._handler("on_publish")(func)

    def manifest(self) -> dict:
        if self.rule is None and "authorize" not in self.handlers:
            raise SetupError(f"channel {self.name!r}: say who can join with authorize='signed_in', 'user' or "
                             f"'can_read:<resource>', or add an @{self.name}.authorize function")
        return {"name": self.name, "authorize": self.rule, "publish_schema": self.publish_schema, "echo": self.echo,
                "presence": self.presence, "privilege": self.privilege, "handlers": dict(sorted(self.handlers.items())),
                **self.options}


def channel(name: str, *, authorize: Optional[str] = None, publish_schema: Optional[dict] = None, echo: bool = False,
            presence: bool = False, privilege: str = "user", rate: int = 20, max_bytes: int = 4096, ack: bool = True,
            volatile: bool = False) -> Channel:
    where = f"channel {name!r}"
    if not isinstance(name, str) or not CHANNEL_NAME.match(name):
        raise SetupError(f"{where}: names are lowercase letters, digits and _, like 'room'")
    if name in RESERVED_CHANNELS:
        raise SetupError(f"{where}: {name!r} is used by the platform; pick another name")
    if name in registry.channels:
        raise SetupError(f"{where} is declared twice")
    if authorize is not None and (not isinstance(authorize, str) or not CHANNEL_RULE.match(authorize)):
        raise SetupError(f"{where}: authorize must be 'signed_in', 'user' or 'can_read:<resource>'")
    if publish_schema is not None:
        if not isinstance(publish_schema, dict):
            raise SetupError(f"{where}: publish_schema must be a schema dict like {{'text': {{'type': 'string'}}}}")
        try:
            json.dumps(publish_schema)
        except TypeError:
            raise SetupError(f"{where}: publish_schema must only contain plain JSON values") from None
    if not all(isinstance(value, bool) for value in (echo, presence, ack, volatile)):
        raise SetupError(f"{where}: echo, presence, ack and volatile are True or False")
    for label, value, top in (("rate", rate, CHANNEL_MAX_RATE), ("max_bytes", max_bytes, CHANNEL_MAX_BYTES)):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= top:
            raise SetupError(f"{where}: {label} must be a whole number between 1 and {top}")
    if privilege not in PRIVILEGES:
        raise SetupError(f"{where}: privilege must be 'user' or 'system'")
    found = Channel(name, authorize, publish_schema, echo, presence, privilege, registry, rate, max_bytes, ack, volatile)
    registry.channels[name] = found
    return found


class Response:
    def __init__(self, body: Any = None, status: int = 200):
        if not isinstance(status, int) or not 200 <= status <= 599:
            raise SetupError("status must be an HTTP status between 200 and 599")
        self.body = body
        self.status = status

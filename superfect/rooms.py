import copy
import os
import re
import hmac
import json
import time
import queue
import socket
import logging
import datetime
import threading
from dataclasses import dataclass
from typing import Any, Optional

import msgpack
from bson import ObjectId

from superfect import rpc
from superfect.app import PRIVILEGES, Registry, manifest_hash, registry
from superfect.context import Context, activate, reset
from superfect.errors import AppError, SetupError

logger = logging.getLogger("superfect.rooms")

ROOM_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
ROOM_RULE = re.compile(r"^(signed_in|can_read:[a-z][a-z0-9_]{0,63})$")
MAX_TICK_RATE = 30
MAX_PLAYERS = 64
MAX_INPUT_RATE = 60
MAX_DURATION = 6 * 3600
MAX_EMPTY_TIMEOUT = 3600
MAX_SNAPSHOT_BYTES = 16384
CALL_SECONDS = 10.0
OVERRUN_LOG_SECONDS = 10.0
LINK_QUEUE = 4096


@dataclass(frozen=True)
class Player:
    id: str
    username: str
    joined_at: datetime.datetime


@dataclass
class RoomType:
    name: str
    cls: type
    spec: dict

    def manifest(self) -> dict:
        return {"name": self.name, **self.spec}


class Room:
    state: Any = None

    def authorize(self, player: Player) -> bool:
        return True

    def on_create(self, options: dict) -> None:
        pass

    def on_join(self, player: Player) -> Any:
        return None

    def on_input(self, player: Player, data: dict) -> None:
        pass

    def tick(self, dt: float) -> None:
        pass

    def snapshot(self, player: Player) -> Any:
        return self.state

    def on_leave(self, player: Player, reason: str) -> None:
        pass

    def on_end(self, result: Any) -> None:
        pass

    def _instance(self) -> "Instance":
        found = self.__dict__.get("_sf")
        if found is None:
            raise SetupError("this room isn't running; use on_create instead of __init__ to set it up")
        return found

    @property
    def id(self) -> str:
        return self._instance().room_id

    @property
    def kind(self) -> str:
        return self._instance().kind.name

    @property
    def players(self) -> dict:
        return self._instance().players

    @property
    def now(self) -> datetime.datetime:
        return self._instance().now()

    @property
    def tick_count(self) -> int:
        return self._instance().tick_count

    def broadcast(self, event: str, data: Any = None) -> None:
        self._instance().event(None, event, data)

    def send(self, player, event: str, data: Any = None) -> None:
        self._instance().event(_player_id(player), event, data)

    def kick(self, player, reason: str = "kicked") -> None:
        self._instance().kick(_player_id(player), reason)

    def end(self, result: Any = None) -> None:
        self._instance().finish(result, "ended")


def _player_id(player) -> str:
    return player.id if isinstance(player, Player) else str(player)


def _bounded(where: str, label: str, value, low, high, kind=(int, float)) -> None:
    if isinstance(value, bool) or not isinstance(value, kind) or not low <= value <= high:
        raise SetupError(f"{where}: {label} must be between {low} and {high}")


def room(name: str, *, input_schema: dict, tick_rate: int = 20, snapshot_rate: Optional[int] = None, max_players: int = 8,
         input_rate: int = 30, authorize: Optional[str] = None, privilege: str = "user", empty_timeout: float = 30,
         max_duration: float = 7200, create_only: bool = False, target: Registry = registry):
    where = f"room {name!r}"
    if not isinstance(name, str) or not ROOM_NAME.match(name):
        raise SetupError(f"{where}: names are lowercase letters, digits and _, like 'duel'")
    _bounded(where, "tick_rate", tick_rate, 1, MAX_TICK_RATE, int)
    snapshot_rate = tick_rate if snapshot_rate is None else snapshot_rate
    _bounded(where, "snapshot_rate", snapshot_rate, 1, tick_rate, int)
    _bounded(where, "max_players", max_players, 1, MAX_PLAYERS, int)
    _bounded(where, "input_rate", input_rate, 1, MAX_INPUT_RATE, int)
    _bounded(where, "empty_timeout", empty_timeout, 1, MAX_EMPTY_TIMEOUT)
    _bounded(where, "max_duration", max_duration, 10, MAX_DURATION)
    if not isinstance(input_schema, dict):
        raise SetupError(f"{where}: input_schema is required, like {{'turn': {{'type': 'number', 'min': -1, 'max': 1}}}}")
    try:
        json.dumps(input_schema)
    except TypeError:
        raise SetupError(f"{where}: input_schema must only contain plain JSON values") from None
    if authorize is not None and (not isinstance(authorize, str) or not ROOM_RULE.match(authorize)):
        raise SetupError(f"{where}: authorize must be 'signed_in' or 'can_read:<resource>'")
    if privilege not in PRIVILEGES:
        raise SetupError(f"{where}: privilege must be 'user' or 'system'")
    if not isinstance(create_only, bool):
        raise SetupError(f"{where}: create_only is True or False")

    def decorator(cls):
        if not isinstance(cls, type) or not issubclass(cls, Room):
            raise SetupError(f"{where}: put @room on a class that extends Room")
        if name in target.rooms:
            raise SetupError(f"{where} is declared twice")
        custom = cls.authorize is not Room.authorize
        if authorize is None and not custom:
            raise SetupError(f"{where}: say who can join with authorize='signed_in' or 'can_read:<resource>', "
                             f"or give the class an authorize(self, player) method")
        module = cls.__module__.rsplit(".", 1)[-1]
        target.rooms[name] = RoomType(name, cls, {
            "class": f"{module}.{cls.__name__}", "tick_rate": tick_rate, "snapshot_rate": snapshot_rate,
            "max_players": max_players, "input_rate": input_rate, "input_schema": input_schema, "authorize": authorize,
            "custom_authorize": custom, "privilege": privilege, "empty_timeout": empty_timeout,
            "max_duration": max_duration, "create_only": create_only,
        })
        return cls
    return decorator


def _plain(value):
    if isinstance(value, datetime.datetime):
        return (value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)).isoformat()
    if isinstance(value, (ObjectId, datetime.date)):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    raise TypeError(f"{type(value).__name__} can't be sent to players")


def pack(frame: dict) -> bytes:
    return msgpack.packb(frame, default=_plain, use_bin_type=True)


def unpack(raw: bytes) -> Any:
    return msgpack.unpackb(raw, raw=False, strict_map_key=False)


class Seat:
    def __init__(self, conn: str, player: Player, link, token: str) -> None:
        self.conn = conn
        self.player = player
        self.link = link
        self.token = token
        self.last_seq = None


class Ended(Exception):
    pass


class Instance:
    def __init__(self, host, kind: RoomType, room_id: str, options: dict, token: str, clock_offset: float) -> None:
        self.host = host
        self.kind = kind
        self.spec = kind.spec
        self.room_id = room_id
        self.label = f"{kind.name}:{room_id}"
        self.options = options or {}
        self.token = token
        self.clock_offset = float(clock_offset or 0)
        self.events: queue.SimpleQueue = queue.SimpleQueue()
        self.players: dict = {}
        self.seats: dict = {}
        self.join_info: dict = {}
        self.outgoing: dict = {}
        self.tick_count = 0
        self.dt = 1.0 / self.spec["tick_rate"]
        self.snapshot_progress = 0
        self.started = time.monotonic()
        self.empty_since: Optional[float] = self.started
        self.ending: Optional[tuple] = None
        self.done = False
        self.warned_at = 0.0
        self.oversize_warned = False
        self.created = False
        self.app = kind.cls()
        self.app.__dict__["_sf"] = self

    def now(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=self.clock_offset)

    def _context(self, seat: Optional[Seat]) -> Context:
        return Context(kind="room", name=self.spec["class"], viewer=ObjectId(seat.player.id) if seat and ObjectId.is_valid(seat.player.id) else None,
                       privilege=self.spec["privilege"], request_id=f"room:{self.label}", now=self.now(),
                       deadline=time.time() + CALL_SECONDS, token=seat.token if seat else self.token)

    def _call(self, seat: Optional[Seat], hook: str, *args) -> Any:
        token = activate(self._context(seat))
        try:
            return getattr(self.app, hook)(*args)
        finally:
            reset(token)

    def _out(self, link, conns: list, payload: dict, volatile: bool = False) -> None:
        self.outgoing.setdefault(link, []).append([conns, payload, volatile])

    def _links(self) -> dict:
        grouped: dict = {}
        for seat in self.seats.values():
            grouped.setdefault(seat.link, []).append(seat.conn)
        return grouped

    def event(self, player_id: Optional[str], name: str, data: Any) -> None:
        if not isinstance(name, str) or not name:
            raise SetupError("event names are non-empty strings, like 'hit'")
        payload = {"op": "room_event", "room": self.label, "name": name, "data": copy.deepcopy(data)}
        for link, conns in self._links().items():
            chosen = [conn for conn in conns if player_id is None or self.seats[conn].player.id == player_id]
            if chosen:
                self._out(link, chosen, payload)

    def _broadcast(self, payload: dict, skip: Optional[str] = None) -> None:
        for link, conns in self._links().items():
            chosen = [conn for conn in conns if conn != skip]
            if chosen:
                self._out(link, chosen, payload)

    def _public(self, player: Player) -> dict:
        return {"id": player.id, "username": player.username}

    def finish(self, result: Any, reason: str) -> None:
        if self.ending is None:
            self.ending = (result, reason)

    def kick(self, player_id: str, reason: str) -> None:
        self.flush()
        for conn in [conn for conn, seat in self.seats.items() if seat.player.id == player_id]:
            seat = self.seats[conn]
            seat.link.send({"t": "left", "room": self.label, "conn": conn, "reason": reason})
            self._remove(conn, "kicked")

    def _remove(self, conn: str, reason: str) -> None:
        seat = self.seats.pop(conn, None)
        if seat is None:
            return
        if any(other.player.id == seat.player.id for other in self.seats.values()):
            return
        player = self.players.pop(seat.player.id, None)
        self.join_info.pop(seat.player.id, None)
        if player is None:
            return
        try:
            self._call(seat, "on_leave", player, reason)
        except AppError as e:
            logger.warning("room_on_leave_failed room=%s reason=%s error=%s message=%s", self.label, reason, e.reason, e.message)
        self._broadcast({"op": "player_left", "room": self.label, "player": self._public(player), "reason": reason})
        if not self.players:
            self.empty_since = time.monotonic()

    def _refuse(self, link, conn: str, reason: str, message: str = "") -> None:
        link.send({"t": "refused", "room": self.label, "conn": conn, "reason": reason, "message": message})

    def _join(self, link, conn: str, player_data: dict, token: str) -> None:
        player_id = str(player_data.get("id"))
        existing = self.players.get(player_id)
        player = existing or Player(player_id, str(player_data.get("username") or ""), self.now())
        seat = Seat(conn, player, link, token)
        if existing is None:
            if len(self.players) >= self.spec["max_players"]:
                self._refuse(link, conn, "room_full", "This room is full")
                return
            try:
                if self.spec["custom_authorize"] and not self._call(seat, "authorize", player):
                    self._refuse(link, conn, "forbidden", "You can't join this room")
                    return
                if self.ending is not None:
                    self._refuse(link, conn, "room_ended", "This room has ended")
                    return
                info = self._call(seat, "on_join", player)
                if self.ending is not None:
                    self._refuse(link, conn, "room_ended", "This room has ended")
                    return
            except AppError as e:
                self._refuse(link, conn, e.reason or "rejected", e.message)
                return
            self.players[player_id] = player
            self.join_info[player_id] = info
            self.empty_since = None
            self._broadcast({"op": "player_joined", "room": self.label, "player": self._public(player)})
        else:
            for old in [old for old, taken in self.seats.items() if taken.player.id == player_id]:
                self.flush()
                taken = self.seats.pop(old)
                taken.link.send({"t": "left", "room": self.label, "conn": old, "reason": "replaced"})
        self.seats[conn] = seat
        link.send({"t": "joined", "room": self.label, "conn": conn, "you": self.join_info.get(player_id),
                   "players": [self._public(found) for found in self.players.values()], "tick_rate": self.spec["tick_rate"],
                   "tick": self.tick_count, "state": self._snapshot(seat)})

    def _input(self, conn: str, seq, data) -> None:
        seat = self.seats.get(conn)
        if seat is None:
            return
        try:
            self._call(seat, "on_input", seat.player, data)
        except AppError as e:
            self._out(seat.link, [conn], {"op": "error", "code": e.reason or "rejected", "message": e.message, "room": self.label})
            return
        if isinstance(seq, int) and not isinstance(seq, bool):
            seat.last_seq = seq

    def _snapshot(self, seat: Seat) -> Any:
        data = copy.deepcopy(self._call(None, "snapshot", seat.player))
        size = len(pack({"d": data}))
        if size > MAX_SNAPSHOT_BYTES:
            if not self.oversize_warned:
                self.oversize_warned = True
                logger.error("room_snapshot_too_large room=%s bytes=%d limit=%d", self.label, size, MAX_SNAPSHOT_BYTES)
            return None
        return data

    def _snapshots(self) -> None:
        for conn, seat in [*self.seats.items()]:
            if self.ending is not None:
                break
            data = self._snapshot(seat)
            if self.ending is not None:
                break
            self._out(seat.link, [conn], {"op": "snapshot", "room": self.label, "tick": self.tick_count,
                                          "ack": seat.last_seq, "data": data}, volatile=True)

    def _handle(self, item: tuple) -> None:
        kind = item[0]
        if kind == "join":
            self._join(*item[1:])
        elif kind == "input":
            self._input(*item[1:])
        elif kind == "leave":
            self._remove(item[1], item[2])
        elif kind == "drop":
            for conn in [conn for conn, seat in self.seats.items() if seat.link is item[1]]:
                self._remove(conn, "disconnect")

    def flush(self) -> None:
        outgoing, self.outgoing = self.outgoing, {}
        for link, items in outgoing.items():
            link.send({"t": "out", "room": self.label, "items": items})

    def step(self) -> None:
        if not self.created:
            self.created = True
            self._call(None, "on_create", self.options)
        while self.ending is None:
            try:
                item = self.events.get_nowait()
            except queue.Empty:
                break
            self._handle(item)
        if self.ending is not None:
            return
        self._call(None, "tick", self.dt)
        self.tick_count += 1
        self.snapshot_progress += self.spec["snapshot_rate"]
        if self.ending is None and self.snapshot_progress >= self.spec["tick_rate"]:
            self.snapshot_progress -= self.spec["tick_rate"]
            self._snapshots()
        now = time.monotonic()
        if self.ending is None and self.empty_since is not None and now - self.empty_since >= self.spec["empty_timeout"]:
            self.finish(None, "empty")
        if self.ending is None and now - self.started >= self.spec["max_duration"]:
            self.finish(None, "time_limit")

    def close(self, crashed: Optional[BaseException] = None) -> None:
        if crashed is not None:
            from superfect.runner import app_traceback
            logger.error("room_crashed room=%s\n%s", self.label, app_traceback(crashed))
            self.ending = (None, "crashed")
        result, reason = self.ending or (None, "ended")
        if crashed is None:
            try:
                self._call(None, "on_end", result)
            except Exception as e:
                from superfect.runner import app_traceback
                logger.error("room_on_end_failed room=%s\n%s", self.label, app_traceback(e))
        try:
            self.flush()
        except Exception:
            logger.exception("room_flush_failed room=%s", self.label)
        links = {seat.link for seat in self.seats.values()} | set(self.host.links_for(self))
        for link in links:
            link.send({"t": "ended", "room": self.label, "result": result, "reason": reason})
        self.done = True
        self.host.forget(self)
        while True:
            try:
                item = self.events.get_nowait()
            except queue.Empty:
                break
            if item[0] == "join":
                self._refuse(item[1], item[2], "room_ended", "This room has ended")
        logger.info("room_ended room=%s reason=%s ticks=%d", self.label, reason, self.tick_count)

    def run(self) -> None:
        next_at = time.monotonic()
        try:
            while self.ending is None:
                started = time.monotonic()
                self.step()
                self.flush()
                finished = time.monotonic()
                took = finished - started
                if took > self.dt and finished - self.warned_at >= OVERRUN_LOG_SECONDS:
                    self.warned_at = finished
                    logger.warning("room_tick_slow room=%s ms=%d budget_ms=%d", self.label, took * 1000, self.dt * 1000)
                next_at += self.dt
                delay = next_at - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                elif -delay > self.dt:
                    next_at = time.monotonic()
        except Exception as e:
            self.close(e)
            return
        self.close()


class Link:
    def __init__(self, ws) -> None:
        self.ws = ws
        self.outbox: queue.Queue = queue.Queue(maxsize=LINK_QUEUE)
        self.closed = False
        self.writer = threading.Thread(target=self._write, name="rooms-link-writer", daemon=True)
        self.writer.start()

    def send(self, frame: dict) -> None:
        if self.closed:
            return
        try:
            self.outbox.put_nowait(pack(frame))
        except queue.Full:
            logger.error("room_link_backlog frames=%d", LINK_QUEUE)
            self.closed = True

    def _write(self) -> None:
        while True:
            raw = self.outbox.get()
            if raw is None:
                return
            try:
                self.ws.send(raw)
            except Exception:
                self.closed = True
                return

    def close(self) -> None:
        self.closed = True
        try:
            self.outbox.put_nowait(None)
        except queue.Full:
            pass


class Host:
    def __init__(self, target: Registry, manifest: str) -> None:
        self.target = target
        self.manifest = manifest
        self.rooms: dict = {}
        self.creators: dict = {}
        self.lock = threading.Lock()

    def hello(self) -> dict:
        return {"t": "hello", "manifest": self.manifest, "rooms": [self.target.rooms[name].manifest() for name in sorted(self.target.rooms)]}

    def count(self) -> int:
        with self.lock:
            return len(self.rooms)

    def links_for(self, instance: Instance) -> list:
        with self.lock:
            return [*self.creators.get(instance.label, ())]

    def forget(self, instance: Instance) -> None:
        with self.lock:
            if self.rooms.get(instance.label) is instance:
                del self.rooms[instance.label]
                self.creators.pop(instance.label, None)

    def _instance(self, link, frame: dict, start: bool = True) -> Optional[Instance]:
        label = frame.get("room")
        with self.lock:
            found = self.rooms.get(label)
            if found is not None and not found.done:
                self.creators.setdefault(label, set()).add(link)
                return found
            kind_name, _, room_id = str(label).partition(":")
            kind = self.target.rooms.get(kind_name)
            if kind is None or not room_id:
                return None
            found = Instance(self, kind, room_id, frame.get("options") or {}, frame.get("room_token", ""), frame.get("clock_offset", 0))
            self.rooms[label] = found
            self.creators[label] = {link}
        if start:
            threading.Thread(target=found.run, name=f"room-{label}", daemon=True).start()
        logger.info("room_created room=%s", label)
        return found

    def handle(self, link, frame: Any) -> None:
        if not isinstance(frame, dict):
            return
        kind = frame.get("t")
        if kind == "join":
            found = self._instance(link, frame)
            if found is None:
                link.send({"t": "refused", "room": frame.get("room"), "conn": frame.get("conn"), "reason": "room_not_found",
                           "message": "There's no room like that"})
                return
            found.events.put(("join", link, frame.get("conn"), frame.get("player") or {}, frame.get("token", "")))
            return
        with self.lock:
            found = self.rooms.get(frame.get("room"))
        if found is None:
            if kind == "input":
                link.send({"t": "ended", "room": frame.get("room"), "result": None, "reason": "server_error"})
            return
        if kind == "input":
            found.events.put(("input", frame.get("conn"), frame.get("seq"), frame.get("data")))
        elif kind == "leave":
            found.events.put(("leave", frame.get("conn"), frame.get("reason") or "leave"))

    def drop(self, link) -> None:
        with self.lock:
            found = [*self.rooms.values()]
            for links in self.creators.values():
                links.discard(link)
        for instance in found:
            instance.events.put(("drop", link))

    def serve(self, ws) -> None:
        from simple_websocket import ConnectionClosed
        try:
            ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (AttributeError, OSError):
            pass
        link = Link(ws)
        link.send(self.hello())
        try:
            while not link.closed:
                raw = ws.receive(timeout=5)
                if raw is None:
                    continue
                try:
                    frame = unpack(raw) if isinstance(raw, (bytes, bytearray)) else None
                except (ValueError, msgpack.UnpackException):
                    frame = None
                self.handle(link, frame)
        except ConnectionClosed:
            pass
        finally:
            link.close()
            self.drop(link)


def create_app(target: Registry = registry, functions_dir: Optional[str] = None, secret: Optional[str] = None):
    from flask import Flask, request
    from flask_sock import Sock
    from superfect.runner import DEFAULT_FUNCTIONS_DIR, load_functions, require_secret

    secret = secret if secret is not None else os.environ.get("SANDBOX_INVOKE_SECRET", "")
    require_secret(secret)
    load_functions(functions_dir or os.environ.get("SF_FUNCTIONS_DIR", DEFAULT_FUNCTIONS_DIR), target)
    host = Host(target, manifest_hash(target.manifest()))
    app = Flask("superfect.rooms")
    app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 25, "max_message_size": 1048576}
    app.extensions["superfect_rooms"] = host

    @app.before_request
    def guard():
        if request.path == "/link" and secret and not hmac.compare_digest(request.headers.get("X-Superfect-Invoke", "").encode(), secret.encode()):
            return {"error": "forbidden"}, 403
        return None

    @app.get("/health")
    def health():
        return {"status": "ok", "manifest": host.manifest, "rooms": host.count()}

    Sock(app).route("/link")(host.serve)
    return app


class _App:
    def __init__(self):
        self._app = None
        self._lock = threading.Lock()

    def __call__(self, environ, start_response):
        if self._app is None:
            with self._lock:
                if self._app is None:
                    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")
                    self._app = create_app()
        return self._app(environ, start_response)


app = _App()


def create(kind: str, options: Optional[dict] = None, id: Optional[str] = None) -> str:
    return str(rpc.call("rooms.create", kind=kind, options=options, id=str(id) if id is not None else None)["id"])


def get(kind: str, id: str) -> Optional[dict]:
    return rpc.call("rooms.get", kind=kind, id=str(id))


def list(kind: str):
    return rpc.call("rooms.list", kind=kind)["rooms"]

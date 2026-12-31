import os
import sys
import hmac
import json
import logging
import argparse
import inspect
import importlib
import traceback
from typing import Any, Optional

from flask import Flask, Response, request

from superfect import wire
from superfect.app import PARAM, Registry, manifest_hash, registry
from superfect.context import Context, activate, reset
from superfect.errors import AppError, SetupError

logger = logging.getLogger("superfect.runner")

DEFAULT_FUNCTIONS_DIR = "/opt/project/functions"
PACKAGE = "functions"


SDK_DIR = os.path.dirname(os.path.abspath(__file__))
LOADED: dict = {}


def app_traceback(error: BaseException) -> str:
    loaded = LOADED.get("dir") or os.path.abspath(DEFAULT_FUNCTIONS_DIR)
    frames = [frame for frame in traceback.extract_tb(error.__traceback__)
              if not frame.filename.startswith((SDK_DIR, "<frozen")) and "/importlib/" not in frame.filename]
    while frames and "/site-packages/" in frames[0].filename:
        frames.pop(0)
    lines = ["Traceback (most recent call last):\n", *traceback.format_list(frames), *traceback.format_exception_only(type(error), error)]
    return "".join(lines).rstrip("\n").replace(loaded + "/", PACKAGE + "/")


def load_functions(directory: str, target: Registry = registry) -> Registry:
    if not os.path.isdir(directory):
        return target
    LOADED["dir"] = os.path.abspath(directory)
    parent = os.path.dirname(os.path.abspath(directory))
    if parent not in sys.path:
        sys.path.insert(0, parent)
    package = os.path.basename(os.path.abspath(directory))
    for filename in sorted(os.listdir(directory)):
        if filename.endswith(".py") and not filename.startswith("_"):
            importlib.import_module(f"{package}.{filename[:-3]}")
    return target


def _route(entry, payload: dict) -> dict:
    kwargs = dict(payload.get("params") or {})
    if entry.spec.get("body") is not None:
        kwargs["body"] = payload.get("body") or {}
    if entry.spec.get("query") is not None:
        kwargs["query"] = payload.get("query") or {}
    from superfect.app import Response as Reply
    result = entry.func(**kwargs)
    if isinstance(result, Reply):
        return {"status": result.status, "body": result.body}
    return {"status": 200, "body": result}


def _hook(entry, payload: dict) -> Any:
    if entry.spec["event"].endswith("_update"):
        return entry.func(changes=payload.get("changes") or {}, original=payload.get("original") or {})
    return entry.func(doc=payload.get("doc") or {})


def _channel(entry, payload: dict) -> Any:
    event = entry.spec["event"]
    channel_id = payload.get("id")
    if event == "authorize":
        return bool(entry.func(channel_id=channel_id))
    if event == "on_leave":
        entry.func(channel_id=channel_id, reason=payload.get("reason"))
        return None
    if event == "on_publish":
        return entry.func(channel_id=channel_id, data=payload.get("data"))
    return entry.func(channel_id=channel_id)


def _webhook(entry, payload: dict) -> dict:
    kwargs = {"event": payload.get("event")}
    params = inspect.signature(entry.func).parameters
    if "headers" in params or any(param.kind == param.VAR_KEYWORD for param in params.values()):
        kwargs["headers"] = payload.get("headers") or {}
    from superfect.app import Response as Reply
    result = entry.func(**kwargs)
    if isinstance(result, Reply):
        return {"status": result.status, "body": result.body}
    return {"status": 200, "body": result}


def _page_info(entry, payload: dict) -> Any:
    params = payload.get("params") or {}
    return entry.func(**{name: params.get(name) for name in PARAM.findall(entry.spec["pattern"])})


def run(target: Registry, kind: str, name: str, payload: Any) -> Any:
    entry = target.lookup(kind, name)
    if entry is None:
        raise AppError(f"No {kind} called {name}", status=500, reason="unknown_function")
    if kind == "route":
        return _route(entry, payload or {})
    if kind == "page_info":
        return _page_info(entry, payload or {})
    if kind == "sitemap":
        return entry.func()
    if kind == "webhook":
        return _webhook(entry, payload or {})
    if kind == "hook":
        result = _hook(entry, payload or {})
        if entry.spec["event"] == "sessions_ended":
            from superfect.app import Response as Reply
            if isinstance(result, Reply) and result.status >= 400:
                raise AppError("The session end hook returned an error", status=result.status, reason="hook_rejected")
        return result if entry.spec["event"].startswith("before_") else None
    if kind == "task":
        return entry.func(input=payload)
    if kind == "job":
        return entry.func()
    if kind == "channel":
        return _channel(entry, payload or {})
    raise AppError(f"Unknown kind {kind}", status=500, reason="unknown_function")


def _reply(body: dict, status: int = 200) -> Response:
    return Response(wire.dumps(body), status=status, mimetype="application/json")


def _failure(status: int, message: str, reason: str, details: Any = None) -> dict:
    return {"ok": False, "error": {"status": status, "message": message, "reason": reason, "details": details}}


def require_secret(secret: str) -> None:
    if secret or os.environ.get("ENV", "production") != "production":
        return
    if os.environ.get("ALLOW_NO_INVOKE_SECRET", "").lower() in ("1", "true", "yes"):
        return
    raise SetupError("SANDBOX_INVOKE_SECRET must be set when ENV=production; set ALLOW_NO_INVOKE_SECRET=true only for local testing")


def create_app(target: Registry = registry, functions_dir: Optional[str] = None, secret: Optional[str] = None) -> Flask:
    secret = secret if secret is not None else os.environ.get("SANDBOX_INVOKE_SECRET", "")
    require_secret(secret)
    load_functions(functions_dir or os.environ.get("SF_FUNCTIONS_DIR", DEFAULT_FUNCTIONS_DIR), target)
    manifest = target.manifest()
    expected = manifest_hash(manifest)
    app = Flask("superfect.runner")

    def allowed() -> bool:
        return not secret or hmac.compare_digest(request.headers.get("X-Superfect-Invoke", "").encode(), secret.encode())

    @app.get("/health")
    def health():
        return {"status": "ok", "manifest": expected}

    @app.get("/manifest")
    def get_manifest():
        if not allowed():
            return _reply(_failure(403, "Forbidden", "forbidden"), 403)
        return Response(json.dumps(manifest), mimetype="application/json")

    @app.post("/invoke")
    def invoke():
        if not allowed():
            return _reply(_failure(403, "Forbidden", "forbidden"), 403)
        if request.headers.get("X-Superfect-Manifest") != expected:
            return _reply(_failure(503, "The app's functions were updated; the runtime needs a restart", "manifest_mismatch"))
        try:
            data = wire.loads(request.get_data(as_text=True))
            context = Context.from_wire(data["ctx"])
        except (ValueError, KeyError, TypeError) as e:
            return _reply(_failure(500, f"Bad invocation: {e}", "bad_invocation"))
        token = activate(context)
        try:
            if not context.remaining():
                return _reply(_failure(504, "The function timed out", "function_timeout"))
            result = run(target, context.kind, context.name, data.get("input"))
            if not context.remaining():
                return _reply(_failure(504, "The function timed out", "function_timeout"))
        except AppError as e:
            if not context.remaining():
                return _reply(_failure(504, "The function timed out", "function_timeout"))
            return _reply({"ok": False, "error": e.to_wire()})
        except Exception as e:
            trace = app_traceback(e)
            logger.error("function_failed name=%s\n%s", context.name, trace)
            return _reply(_failure(500, f"{type(e).__name__}: {e}", "function_failed",
                                   {"function": context.name, "error": f"{type(e).__name__}: {e}", "traceback": trace}))
        finally:
            reset(token)
        try:
            return _reply({"ok": True, "result": result})
        except TypeError as e:
            return _reply(_failure(500, f"{context.name} returned something that isn't JSON: {e}", "bad_response"))

    return app


def _lazy_app():
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")
    return create_app()


class _App:
    def __init__(self):
        self._app = None

    def __call__(self, environ, start_response):
        if self._app is None:
            self._app = _lazy_app()
        return self._app(environ, start_response)


app = _App()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m superfect.runner")
    parser.add_argument("command", choices=("manifest",))
    parser.add_argument("--functions", default=os.environ.get("SF_FUNCTIONS_DIR", DEFAULT_FUNCTIONS_DIR))
    args = parser.parse_args(argv)
    try:
        load_functions(args.functions)
        data = registry.manifest()
    except SetupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(app_traceback(e), file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

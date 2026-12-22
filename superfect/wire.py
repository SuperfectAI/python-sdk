import datetime
from typing import Any

from bson import json_util
from bson.json_util import JSONMode, JSONOptions

OPTIONS = JSONOptions(json_mode=JSONMode.RELAXED, tz_aware=True, tzinfo=datetime.timezone.utc)


def dumps(value: Any) -> str:
    return json_util.dumps(value, json_options=OPTIONS)


def loads(text: str) -> Any:
    return json_util.loads(text, json_options=OPTIONS)

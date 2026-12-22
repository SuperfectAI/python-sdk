from typing import Any, Callable, Union

from superfect import rpc
from superfect.app import function_name


def enqueue(task: Union[str, Callable], input: Any = None, delay_seconds: float = 0) -> None:
    name = task if isinstance(task, str) else function_name(task)
    rpc.call("tasks.enqueue", name=name, input=input, delay_seconds=delay_seconds)

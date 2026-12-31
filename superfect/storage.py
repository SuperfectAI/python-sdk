from typing import Sequence, Union

from superfect import rpc


def upload_url(resource: str, field: str, content_type: str, content_length: int) -> dict:
    return rpc.call("storage.upload_url", resource=resource, field=field, content_type=content_type, content_length=content_length)


def read_urls(resource: str, ids: Sequence, fields: Union[str, Sequence[str]]) -> list:
    names = [fields] if isinstance(fields, str) else list(fields)
    return rpc.call("storage.read_urls", resource=resource, ids=[str(value) for value in ids], fields=names)

from superfect import rpc


def upload_url(resource: str, field: str, content_type: str, content_length: int) -> dict:
    return rpc.call("storage.upload_url", resource=resource, field=field, content_type=content_type, content_length=content_length)

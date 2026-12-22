from typing import Any, Optional


class AppError(Exception):
    status = 400
    reason = "error"

    def __init__(self, message: str, status: Optional[int] = None, reason: Optional[str] = None, details: Any = None):
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status
        if reason is not None:
            self.reason = reason
        self.details = details

    def to_wire(self) -> dict:
        return {"status": self.status, "message": self.message, "reason": self.reason, "details": self.details}


class Invalid(AppError):
    status = 422
    reason = "invalid"


class Unauthorized(AppError):
    status = 401
    reason = "unauthorized"


class Forbidden(AppError):
    status = 403
    reason = "forbidden"


class NotFound(AppError):
    status = 404
    reason = "not_found"


class Conflict(AppError):
    status = 409
    reason = "conflict"


class Unavailable(AppError):
    status = 503
    reason = "unavailable"


class SetupError(RuntimeError):
    pass


BY_STATUS = {401: Unauthorized, 403: Forbidden, 404: NotFound, 409: Conflict, 412: Conflict, 422: Invalid, 503: Unavailable}


def from_wire(error: Any) -> AppError:
    error = error if isinstance(error, dict) else {}
    status = error.get("status") if isinstance(error.get("status"), int) else 500
    cls = BY_STATUS.get(status, AppError)
    return cls(str(error.get("message") or "Something went wrong"), status=status, reason=error.get("reason"), details=error.get("details"))

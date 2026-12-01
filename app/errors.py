class AppError(Exception):
    def __init__(
        self,
        kind: str,
        message: str,
        status_code: int,
        retryable: bool = False,
        field_errors: dict[str, str] | None = None,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.field_errors = field_errors
        self.retry_after_s = retry_after_s


class StorageConflict(Exception):
    pass

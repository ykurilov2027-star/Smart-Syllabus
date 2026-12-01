from abc import ABC, abstractmethod

from app.models import ProviderRequest, ProviderResponse


class ProviderError(Exception):
    def __init__(
        self,
        kind: str,
        retryable: bool | None = None,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(kind)
        self.kind = kind
        self.retryable = retryable
        self.retry_after_s = retry_after_s


class Provider(ABC):
    @abstractmethod
    def generate(self, request: ProviderRequest) -> ProviderResponse:
        raise NotImplementedError

"""خطاهای امن و مستقل از HTTP برای Telegram Ads API."""


class AdsApiError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        self.code = code[:160]
        self.retryable = retryable
        super().__init__(self.code)


class AdsApiUnavailable(AdsApiError):
    def __init__(self, code: str = "NETWORK_ERROR") -> None:
        super().__init__(code, retryable=True)


class TargetResolutionError(AdsApiError):
    def __init__(self, failures: list[tuple[str, str]]) -> None:
        super().__init__("TARGET_RESOLVE_FAILED")
        self.failures = failures

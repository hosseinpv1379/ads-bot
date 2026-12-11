"""Safe diagnostics and redaction for application and library logs."""

import logging
import re
from traceback import extract_tb
from urllib.parse import quote, unquote, urlsplit

from adsbot.config import Settings

_BOT_TOKEN = re.compile(r"(?i)\b(bot)(\d+(?::|%3a)[a-z0-9_-]+)")
_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s,;\"']+")
_URL_CREDENTIALS = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+@")


class SecretFilter(logging.Filter):
    """Redact configured secrets and common credential-bearing URLs in log records."""

    def __init__(self, secrets: list[str], proxy_url: str | None = None) -> None:
        super().__init__()
        values = {value for value in secrets if value}
        if proxy_url:
            try:
                parsed = urlsplit(proxy_url)
                values.update(
                    unquote(value)
                    for value in (parsed.username, parsed.password)
                    if value and len(value) >= 4
                )
            except ValueError:
                values.add(proxy_url)
        values.update(quote(value, safe="") for value in list(values))
        values.update(
            re.sub(r"%[0-9A-F]{2}", lambda match: match.group().lower(), value)
            for value in list(values)
        )
        self._secrets = sorted(values, key=len, reverse=True)

    def _redact(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, "[REDACTED]")
        value = _BOT_TOKEN.sub(r"\1[REDACTED]", value)
        value = _BEARER.sub(r"\1[REDACTED]", value)
        return _URL_CREDENTIALS.sub(r"\1[REDACTED]@", value)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = "[unformattable log message]"
        record.msg = self._redact(message)
        record.args = ()
        if record.exc_info is not None:
            exception = record.exc_info[1]
            frames = traceback_frames(exception) if exception is not None else ""
            record.exc_text = self._redact(f"{type(exception).__name__}: {frames}")
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self._redact(record.exc_text)
        if record.stack_info:
            record.stack_info = self._redact(record.stack_info)
        return True


def install_secret_filter(settings: Settings) -> None:
    """Install on root handlers, which process records propagated by library loggers."""
    secrets = [settings.bot_token.get_secret_value()]
    if settings.telegram_ads_token is not None:
        secrets.append(settings.telegram_ads_token.get_secret_value())
    secret_filter = SecretFilter(secrets, settings.proxy_url)
    for handler in logging.getLogger().handlers:
        handler.addFilter(secret_filter)


def traceback_frames(error: BaseException) -> str:
    """فقط مسیر فایل و خط‌های traceback را برمی‌گرداند؛ بدون locals و متن خطا."""

    if error.__traceback__ is None:
        return "traceback در دسترس نیست"
    return "\n".join(
        f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
        for frame in extract_tb(error.__traceback__)
    )

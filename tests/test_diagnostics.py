import io
import logging
from pathlib import Path
from urllib.parse import quote

from adsbot.config import Settings
from adsbot.diagnostics import SecretFilter, install_secret_filter, traceback_frames


def test_secret_filter_redacts_messages_urls_proxy_and_exception_text() -> None:
    bot_token = "123456789:secret_BOT-token"
    ads_token = "sensitive-ads-token"
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(
        SecretFilter([bot_token, ads_token], "socks5://proxyuser:proxypass@example.test")
    )
    logger = logging.getLogger("adsbot-test-redaction")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        raise RuntimeError(f"private error: {ads_token}")
    except RuntimeError:
        logger.exception(
            "request %s and %s",
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            "socks5://proxyuser:proxypass@example.test",
        )
    logger.warning("encoded %s bearer %s", quote(bot_token, safe=""), ads_token)
    logger.warning("encoded lowercase %s", quote(bot_token, safe="").replace("%3A", "%3a"))
    logger.warning("other token https://api.telegram.org/bot999:OtherSecret/getUpdates")
    output = stream.getvalue()
    for secret in (
        bot_token,
        quote(bot_token, safe=""),
        quote(bot_token, safe="").replace("%3A", "%3a"),
        ads_token,
        "proxyuser",
        "proxypass",
        "OtherSecret",
    ):
        assert secret not in output
    assert "[REDACTED]" in output and "RuntimeError" in output
    logger.handlers = []


def test_filter_installs_on_root_handlers_for_child_library_records(tmp_path: Path) -> None:
    token = "123456:configured-secret"
    settings = Settings(bot_token=token, admin_ids="10", database_path=tmp_path / "bot.db")
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root.addHandler(handler)
    before = {item: list(item.filters) for item in root.handlers}
    try:
        install_secret_filter(settings)
        logging.getLogger("httpx.test").warning(
            "failed at https://api.telegram.org/bot%s/getMe", token
        )
        assert token not in stream.getvalue() and "[REDACTED]" in stream.getvalue()
    finally:
        for item, filters in before.items():
            item.filters[:] = filters
        root.removeHandler(handler)


def test_traceback_frames_exclude_exception_message() -> None:
    try:
        raise RuntimeError("sensitive-message")
    except RuntimeError as error:
        frames = traceback_frames(error)
    assert "test_traceback_frames" in frames and "sensitive-message" not in frames

"""ابزارهای تشخیصی که مقدار و متن استثنا را وارد لاگ نمی‌کنند."""

from traceback import format_tb


def traceback_frames(error: BaseException) -> str:
    """فقط مسیر فایل و خط‌های traceback را برمی‌گرداند؛ بدون locals و متن خطا."""

    if error.__traceback__ is None:
        return "traceback در دسترس نیست"
    return "".join(format_tb(error.__traceback__)).rstrip()

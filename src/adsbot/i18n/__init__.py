"""متن‌های رابط فارسی و انگلیسی."""

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any, cast


@lru_cache(maxsize=2)
def _catalog(language: str) -> dict[str, Any]:
    path = files(__package__).joinpath(f"{language}.json")
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def translate(locale: str, key: str, **values: object) -> str:
    """یک متن رابط را از کاتالوگ انتخاب‌شده برمی‌گرداند."""

    catalog = _catalog(locale if locale in {"fa", "en"} else "fa")
    value = catalog.get(key, key)
    return cast(str, value).format(**values)

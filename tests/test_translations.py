"""Check every literal translation use and keep both interfaces in sync."""

import ast
import json
from importlib.resources import files
from pathlib import Path
from string import Formatter

import adsbot


def placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(text) if name is not None}


def test_catalogs_match_and_literal_uses_supply_required_values() -> None:
    catalogs = {
        lang: json.loads(files("adsbot.i18n").joinpath(f"{lang}.json").read_text(encoding="utf-8"))
        for lang in ("en", "fa")
    }
    assert catalogs["en"].keys() == catalogs["fa"].keys()
    for key in catalogs["en"]:
        assert placeholders(catalogs["en"][key]) == placeholders(catalogs["fa"][key]), key

    source = Path(adsbot.__file__).parent
    for module in source.rglob("*.py"):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            index = {"translate": 1, "_reply": 2}.get(node.func.id)
            if index is None or len(node.args) <= index:
                continue
            argument = node.args[index]
            if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
                continue
            key = argument.value
            assert key in catalogs["en"], f"{module}:{node.lineno}: {key}"
            provided = {item.arg for item in node.keywords}
            if None not in provided:
                assert placeholders(catalogs["en"][key]) <= provided, f"{module}:{node.lineno}: {key}"

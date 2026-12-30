"""Both languages have the same texts and placeholders."""

import json
from pathlib import Path
import re

FOLDER = Path(__file__).parent.parent / "custom_components/matter_group_light/translations"


def _flat(value, path=""):
    if isinstance(value, dict):
        return {k: v for key, item in value.items() for k, v in _flat(item, f"{path}.{key}").items()}
    return {path: sorted(re.findall(r"{\w+}", value))}


def test_same_keys():
    german, english = (json.loads((FOLDER / f"{lang}.json").read_text()) for lang in ("de", "en"))
    assert _flat(german) == _flat(english)

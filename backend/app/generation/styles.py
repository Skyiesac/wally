"""The shared style catalogue used by prompts, the gallery, and Flutter themes."""

import json
from enum import StrEnum
from pathlib import Path

STYLES = {style["id"]: style for style in json.loads(Path(__file__).with_name("styles.json").read_text())}
StyleId = StrEnum("StyleId", {key.upper().replace("-", "_"): key for key in STYLES})

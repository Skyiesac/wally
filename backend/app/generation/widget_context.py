import hashlib
import re
from difflib import SequenceMatcher
from pathlib import Path

from app.build.visual_preview import VisualEditError, editor_manifest


def _mapped_source(files: dict, site: dict) -> tuple[str, int, int]:
    path = site.get("path")
    source = files.get(path) if isinstance(path, str) and path.startswith("lib/") and path.endswith(".dart") else None
    if source is None or hashlib.sha256(source.encode()).hexdigest() != site.get("checksum"):
        raise VisualEditError("This selection is from a different source version. Select the widget again.")
    # Dart analyzer positions are UTF-16 code units.
    encoded = source.encode("utf-16-le")
    start, end = site.get("start"), site.get("end")
    if not isinstance(start, int) or not isinstance(end, int) or not 0 <= start < end <= len(encoded) // 2:
        raise VisualEditError("Wally couldn’t locate the widget in the saved Dart source.")
    try:
        return source, len(encoded[:start * 2].decode("utf-16-le")), len(encoded[:end * 2].decode("utf-16-le"))
    except UnicodeError as error:
        raise VisualEditError("Wally couldn’t locate the widget in the saved Dart source.") from error


def widget_context(files: dict, manifest: Path, selection: dict, version_id: str) -> dict:
    sites = editor_manifest(manifest) or {}
    site = sites.get(selection["widget"])
    if not site:
        raise VisualEditError("This widget is no longer in the preview. Select it again.")
    source, start, end = _mapped_source(files, site)
    parent = sites.get(site.get("parent"))
    parent_context = None
    if parent:
        parent_source, parent_start, parent_end = _mapped_source(files, parent)
        # Keep the surrounding layout near the selection for large screens.
        parent_context = {
            "type": parent["type"], "path": parent["path"], "line": parent["line"],
            "source": parent_source[parent_start:parent_end] if parent_end - parent_start < 8000 else
            parent_source[parent_start:min(start, parent_start + 1000)] + "\n…\n"
            + parent_source[max(parent_start, start - 2300):start] + "\n<selected widget>\n"
            + parent_source[end:min(parent_end, end + 2300)],
        }
    owner = site.get("component")
    usages = [
        {"id": id_, "path": caller["path"], "line": caller["line"]}
        for id_, caller in sites.items() if caller.get("custom") and caller.get("type") == owner
    ]
    caller = sites.get(selection.get("use_site"))
    use_site = None
    if caller and not site.get("repeating") and any(use["id"] == selection["use_site"] for use in usages):
        caller_source, caller_start, caller_end = _mapped_source(files, caller)
        use_site = {
            "path": caller["path"], "line": caller["line"], "start": caller_start, "end": caller_end,
            "source": caller_source[caller_start:caller_end],
        }
    return {
        "id": selection["widget"], "type": site["type"], "path": site["path"], "line": site["line"],
        "column": site.get("column"), "start": start, "end": end, "source": source[start:end],
        "parent": parent_context, "component": owner, "call_sites": usages[:20],
        "shared": bool(selection.get("repeated") or site.get("repeating") or len(usages) > 1),
        "use_site": use_site,
        "repeated": selection.get("repeated", False),
        "scope": selection.get("scope"), "version": version_id,
        "imports": re.findall(r"(?m)^\s*import\s+[^;]+;", source)[:30],
        "dependencies": files.get("pubspec.yaml", ""),
    }


def changed_ranges(before: str, after: str):
    # Compare lines first to keep the work bounded for large generated widgets.
    old_lines = before.splitlines(keepends=True)
    new_lines = after.splitlines(keepends=True)
    offset = 0
    offsets = [0]
    for line in old_lines:
        offset += len(line)
        offsets.append(offset)
    for operation, old_start, old_end, new_start, new_end in SequenceMatcher(
        None, old_lines, new_lines, autojunk=False,
    ).get_opcodes():
        if operation == "equal":
            continue
        left, right = offsets[old_start], offsets[old_end]
        old, new = before[left:right], "".join(new_lines[new_start:new_end])
        prefix = next((index for index, pair in enumerate(zip(old, new)) if pair[0] != pair[1]), min(len(old), len(new)))
        suffix = next((index for index, pair in enumerate(zip(reversed(old[prefix:]), reversed(new[prefix:])))
                       if pair[0] != pair[1]), min(len(old), len(new)) - prefix)
        left += prefix
        right -= suffix
        yield left, right


def simple_widget_edit(prompt: str, widget: str, assets: dict) -> dict | None:
    """Handle literal changes through the same operations as the visual editor."""
    if len(assets) == 1:
        asset = next(iter(assets.values()))
        reference = '(?:@(?:"' + re.escape(asset["name"]) + '"|' + re.escape(asset["name"]) + ')|(?:the )?attached (?:asset|image|logo|icon|font))'
        if re.fullmatch(
            r"(?:replace (?:this |the )?(?:image|icon|logo)(?: widget)? with |use |apply )" + reference + r"[.!]?",
            prompt, re.I,
        ):
            return {"operation": "asset", "widget": widget, "asset": asset}
    if not assets:
        match = re.fullmatch(
            r"(?:set|change) (?:the |this widget['’]s )?(width|height) to (\d{1,5}(?:\.\d{1,3})?)\s*(?:px)?[.!]?",
            prompt, re.I,
        )
        if match:
            return {"operation": "property", "widget": widget, "property": match[1].lower(), "value": match[2]}
        color = re.fullmatch(
            r"(?:set|change) (?:the )?(background color|text color) to (#[a-f0-9]{6})[.!]?", prompt, re.I,
        )
        if color:
            field = "textColor" if color[1].lower() == "text color" else "background"
            return {"operation": "property", "widget": widget, "property": field, "value": color[2]}
        label = re.fullmatch(r'(?:set|change) (?:the )?(?:text|label) to "([^"\n]{1,500})"[.!]?', prompt, re.I)
        if label:
            return {"operation": "property", "widget": widget, "property": "text", "value": label[1]}
    return None

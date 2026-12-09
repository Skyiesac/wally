"""Validate uploaded media and assemble the assets needed by saved Dart source."""

import re
import struct
import zlib
from pathlib import Path
from xml.etree import ElementTree

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.app_models import AppVersion, AssetBlob, ProjectAsset

MAX_ASSET_BYTES = 8 * 1024 * 1024
MAX_PROJECT_ASSET_BYTES = 150 * 1024 * 1024
MEDIA_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
    "svg": "image/svg+xml", "ttf": "font/ttf", "otf": "font/otf",
}
FONT_EXTENSIONS = {"ttf", "otf"}
KINDS = {"Image", "Logo", "Illustration", "Icon", "Font"}
FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,114}\.[A-Za-z]{2,4}")
MANAGED = "assets/wally/"
FONT_PREFIX = "WallyFont_"
ASSET_REFERENCE = re.compile(r"""['"](assets/wally/[^'"\r\n]+|WallyFont_[A-Za-z0-9_]+)['"]""")
IMAGE_CONSTRUCTOR = re.compile(
    r"""\b(Image\s*\.\s*asset|SvgPicture\s*\.\s*asset|AssetImage|ExactAssetImage)"""
    r"""\s*\(\s*r?['"](assets/wally/[^'"\r\n]+)['"]""",
)

# Match strings first so a URL or comment marker in a Dart string stays intact.
DART_TRIVIA = re.compile(
    r"""(?P<string>r?(?:"{3}.*?"{3}|'{3}.*?'{3}|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'))"""
    r"""|(?P<comment>//[^\r\n]*|/\*)""",
    re.DOTALL,
)
BLOCK_COMMENT = re.compile(r"/\*|\*/")


def dart_without_comments(source: str) -> str:
    parts = []
    start = 0
    while match := DART_TRIVIA.search(source, start):
        parts.append(source[start:match.start()])
        start = match.end()
        if match.lastgroup == "string":
            parts.append(match.group())
            continue
        parts.append(" ")
        if match.group() == "/*":
            depth = 1
            for marker in BLOCK_COMMENT.finditer(source, start):
                depth += 1 if marker.group() == "/*" else -1
                if depth == 0:
                    start = marker.end()
                    break
            else:
                start = len(source)
    parts.append(source[start:])
    return "".join(parts)

def asset_mention(name: str) -> re.Pattern:
    literal = re.escape(name)
    return re.compile(r'(?<![\w@])@(?:["“]' + literal + r'["”]|' + literal
                      + r'(?![\w-]|\.[\w]))', re.IGNORECASE)


def asset_filename(name: str) -> tuple[str, str]:
    if len(name) > 120 or not FILENAME.fullmatch(name) or ".." in name:
        raise ValueError("Use a filename with letters, numbers, spaces, dots, hyphens or underscores.")
    extension = name.rsplit(".", 1)[1].lower()
    if extension not in MEDIA_TYPES:
        raise ValueError("Upload a PNG, JPG, WebP, SVG, TTF or OTF file.")
    return name, extension


def validate_asset(name: str, content: bytes) -> tuple[str, str]:
    name, extension = asset_filename(name)
    if not 0 < len(content) <= MAX_ASSET_BYTES:
        raise ValueError("Each asset must be between 1 byte and 8 MB.")
    if extension == "svg":
        try:
            # Reject DTDs and entities before parsing, including UTF-16 documents.
            svg = content.decode("utf-8-sig")
            if re.search(r"<!\s*(doctype|entity)|<\?xml-stylesheet", svg, re.I):
                raise ValueError("SVG document declarations cannot load external content.")
            root = ElementTree.fromstring(svg)
            if root.tag not in {"svg", "{http://www.w3.org/2000/svg}svg"}:
                raise ValueError("The file is not an SVG.")
            for node in root.iter():
                tag = node.tag.rsplit("}", 1)[-1].lower()
                if tag in {"script", "foreignobject", "iframe", "style", "animate", "set", "animatetransform", "animatemotion"}:
                    raise ValueError("Upload an SVG without scripts, stylesheets or embedded active content.")
                for attribute, value in node.attrib.items():
                    local = attribute.rsplit("}", 1)[-1].lower()
                    if (local.startswith("on") or local == "base" or
                            (local in {"href", "src"} and not value.startswith("#")) or
                            re.search(r"url\s*\(\s*['\"]?(?!#)[^'\")\s]", value, re.I) or
                            (local == "style" and ("\\" in value or "@" in value))):
                        raise ValueError("SVG assets may only reference elements within the same file.")
        except (ElementTree.ParseError, UnicodeError) as error:
            raise ValueError("Upload a valid UTF-8 SVG file.") from error
    else:
        valid = {
            "png": valid_png,
            "jpg": valid_jpeg,
            "jpeg": valid_jpeg,
            "webp": valid_webp,
            "ttf": lambda data: valid_font(data, b"\x00\x01\x00\x00"),
            "otf": lambda data: valid_font(data, b"OTTO"),
        }[extension](content)
        if not valid:
            raise ValueError("The file content does not match its extension.")
    return name, extension


def valid_png(data: bytes) -> bool:
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) < 45:
        return False
    if data[8:16] != b"\x00\x00\x00\x0dIHDR" or not all(struct.unpack_from(">II", data, 16)):
        return False
    offset, has_pixels = 8, False
    while offset + 12 <= len(data):
        size, tag = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data) or zlib.crc32(data[offset + 4:end]) != struct.unpack_from(">I", data, end)[0]:
            return False
        has_pixels |= tag == b"IDAT" and size > 0
        if tag == b"IEND":
            return has_pixels and size == 0 and end + 4 == len(data)
        offset = end + 4
    return False


def valid_jpeg(data: bytes) -> bool:
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        return False
    cursor, has_frame = 2, False
    while cursor + 4 < len(data) and data[cursor] == 0xFF:
        while cursor < len(data) and data[cursor] == 0xFF:
            cursor += 1
        if cursor + 3 >= len(data):
            return False
        marker = data[cursor]
        size = int.from_bytes(data[cursor + 1:cursor + 3], "big")
        if size < 2 or cursor + size + 1 >= len(data):
            return False
        if marker == 0xDA:
            return has_frame
        if 0xC0 <= marker <= 0xCF and marker not in {0xC4, 0xC8, 0xCC}:
            has_frame = size >= 8 and all(struct.unpack_from(">HH", data, cursor + 4))
        cursor += 1 + size
    return False


def valid_webp(data: bytes) -> bool:
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return False
    if int.from_bytes(data[4:8], "little") + 8 != len(data):
        return False
    offset, has_pixels = 12, False
    while offset + 8 <= len(data):
        tag, size = struct.unpack_from("<4sI", data, offset)
        offset += 8 + size + size % 2
        has_pixels |= tag in {b"VP8 ", b"VP8L", b"ANMF"} and size >= 5
    return has_pixels and offset == len(data)


def valid_font(content: bytes, signature: bytes) -> bool:
    if len(content) < 28 or not content.startswith(signature):
        return False
    tables = int.from_bytes(content[4:6], "big")
    return 0 < tables <= (len(content) - 12) // 16 and all(
        int.from_bytes(content[index + 8:index + 12], "big")
        + int.from_bytes(content[index + 12:index + 16], "big") <= len(content)
        for index in range(12, 12 + 16 * tables, 16)
    )


def describe_asset(row: ProjectAsset) -> dict:
    return {
        "id": row.id, "name": row.name, "kind": row.kind, "extension": row.extension,
        "path": f"{MANAGED}{row.id}.{row.extension}", "blob_id": row.blob_id,
        "family": FONT_PREFIX + row.id.replace("-", "") if row.extension in FONT_EXTENSIONS else None,
    }


def asset_blobs(db: Session, app_id: str, assets: dict) -> dict[str, bytes]:
    ids = {asset["blob_id"] for asset in assets.values()}
    if not ids:
        return {}
    rows = db.scalars(select(AssetBlob).where(AssetBlob.app_id == app_id, AssetBlob.id.in_(ids))).all()
    blobs = {row.id: row.content for row in rows}
    if blobs.keys() != ids:
        raise ValueError("A file for this project version is missing.")
    return blobs


def saved_asset_entries(db: Session, app_id: str):
    snapshots = db.scalars(select(AppVersion.generation_metadata).where(AppVersion.app_id == app_id))
    for snapshot in snapshots:
        yield from (snapshot or {}).get("assets", {}).values()


def discard_unreferenced_blob(db: Session, app_id: str, blob_id: str) -> None:
    db.flush()
    current = db.scalar(select(ProjectAsset.id).where(
        ProjectAsset.app_id == app_id, ProjectAsset.blob_id == blob_id,
    ).limit(1))
    if current or any(entry["blob_id"] == blob_id for entry in saved_asset_entries(db, app_id)):
        return
    blob = db.get(AssetBlob, blob_id)
    if blob and blob.app_id == app_id:
        db.delete(blob)


def write_assets(project: Path, assets: dict, blobs: dict[str, bytes]) -> None:
    directory = project / MANAGED
    desired = {asset["path"]: blobs[asset["blob_id"]] for asset in assets.values()}
    for existing in directory.glob("*"):
        if existing.is_file() and existing.relative_to(project).as_posix() not in desired:
            existing.unlink()
    for path, content in desired.items():
        target = project / path
        if not target.resolve().is_relative_to(directory.resolve()) or target.parent != directory:
            raise ValueError("Invalid project asset path.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def referenced_assets(files: dict[str, str], available: dict) -> dict:
    dart = [dart_without_comments(source) for name, source in files.items() if name.endswith(".dart")]
    references = {match for source in dart for match in ASSET_REFERENCE.findall(source)}
    known = {reference: asset for asset in available.values() for reference in (asset["path"], asset["family"]) if reference}
    if references - known.keys():
        raise ValueError("The Dart source references an uploaded asset that is unavailable in this project.")
    for source in dart:
        for widget, reference in IMAGE_CONSTRUCTOR.findall(source):
            if reference not in known:
                continue
            extension = known[reference]["extension"]
            svg_widget = widget.startswith("SvgPicture")
            if extension in FONT_EXTENSIONS or svg_widget != (extension == "svg"):
                raise ValueError("Use SvgPicture.asset for SVGs, Image.asset or AssetImage for raster images, and fontFamily for fonts.")
    return {known[reference]["id"]: known[reference] for reference in sorted(references)}


def asset_pubspec(source: str, assets: dict) -> str:
    if not assets and MANAGED not in source and FONT_PREFIX not in source:
        return source
    spec = yaml.safe_load(source)
    flutter = spec.setdefault("flutter", {})
    images = [path for path in flutter.get("assets", []) if not isinstance(path, str) or not path.startswith(MANAGED)]
    fonts = [font for font in flutter.get("fonts", []) if not font.get("family", "").startswith(FONT_PREFIX)]
    for asset in assets.values():
        if asset["family"]:
            fonts.append({"family": asset["family"], "fonts": [{"asset": asset["path"]}]})
        else:
            images.append(asset["path"])
    for group, entries in (("assets", images), ("fonts", fonts)):
        if entries:
            flutter[group] = entries
        else:
            flutter.pop(group, None)
    if any(asset["extension"] == "svg" for asset in assets.values()):
        spec.setdefault("dependencies", {}).setdefault("flutter_svg", "^2.0.17")
    return yaml.safe_dump(spec, sort_keys=False, allow_unicode=True)

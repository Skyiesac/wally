import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)
SCRIPTS = Path(__file__).parent
PROBE = "lib/wally_visual_probe.dart"
MANIFEST = "wally-widgets.json"
MAPPING_VERSION = 3
EDITOR_MAP_DIR = ".editor-maps"


class VisualEditError(ValueError):
    pass


def manifest_cache(published: Path) -> Path:
    fingerprint = hashlib.sha256(published.read_bytes()).hexdigest()
    root = published.parents[2].parent / EDITOR_MAP_DIR
    return root / f"{published.parents[1].name}-{MAPPING_VERSION}-{fingerprint}.json"


def editor_manifest(published: Path) -> dict | None:
    try:
        cache = manifest_cache(published)
        return json.loads((cache if cache.is_file() else published).read_bytes())
    except (OSError, ValueError):
        return None


def refresh_manifest(project: Path, published: Path) -> None:
    try:
        cache = manifest_cache(published)
        if cache.is_file():
            return
        _run(project, "map")
        fresh = json.loads((project / ".wally-visual/widgets.json").read_bytes())
        old = json.loads(published.read_bytes())
        # The iframe reports IDs from its compiled build. Keep only those sites
        # and require their source checksums to agree with the current revision.
        matched = {key: fresh[key] for key, value in old.items()
                   if key in fresh and fresh[key]["checksum"] == value.get("checksum")}
        if not matched:
            raise VisualEditError("Wally couldn’t match this preview to the saved Dart source.")
        cache.parent.mkdir(exist_ok=True)
        candidate = project / ".wally-editor-map.json"
        candidate.write_text(json.dumps(matched))
        candidate.replace(cache)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        if isinstance(error, VisualEditError):
            raise
        logger.warning("Could not refresh preview widget metadata: %s", getattr(error, "stderr", None) or error)
        raise VisualEditError("Wally couldn’t refresh editing data for this preview.") from error


def _editor_command(sdk: Path, packages: Path) -> list[str]:
    dart_sdk = sdk / "bin/cache/dart-sdk"
    dart = str(dart_sdk / "bin/dart")
    entry = SCRIPTS / "visual_widgets.dart"
    fallback = [dart, f"--packages={packages}", str(entry)]
    try:
        key = hashlib.sha256(
            str(sdk).encode() + packages.read_bytes() + (dart_sdk / "version").read_bytes()
            + entry.read_bytes() + (SCRIPTS / "visual_widget_properties.dart").read_bytes()
        ).hexdigest()
        cache = Path(tempfile.gettempdir()) / f"wally-editor-kernel-{os.getuid()}"
        cache.mkdir(mode=0o700, exist_ok=True)
        kernel = cache / f"{key}.dill"
        if not kernel.is_file():
            with tempfile.TemporaryDirectory(dir=cache) as directory:
                candidate = Path(directory) / "editor.dill"
                subprocess.run(
                    [dart, "compile", "kernel", f"--packages={packages}", "-o", str(candidate), str(entry)],
                    check=True, capture_output=True, text=True, timeout=60,
                )
                candidate.replace(kernel)
        return [dart, str(kernel)]
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("Could not cache the Dart widget editor: %s", getattr(error, "stderr", None) or error)
        return fallback


def _run(project: Path, mode: str) -> None:
    flutter = shutil.which("flutter")
    if flutter is None:
        raise VisualEditError("Visual editing requires the worker’s local Flutter SDK.")
    sdk = Path(flutter).resolve().parent.parent
    packages = sdk / "packages/flutter_tools/.dart_tool/package_config.json"
    if not packages.is_file():
        raise VisualEditError("The Flutter worker is missing its Dart analyzer.")
    command = _editor_command(sdk, packages)
    env = os.environ.copy()
    if command[-1].endswith(".dill"):
        cache = Path(command[-1]).with_suffix(".analysis")
        try:
            cache.mkdir(exist_ok=True)
            # Analyzer cache entries are disposable and content-addressed.
            # Clean each compiler version's directory at most once per hour.
            marker = cache / ".cleanup"
            now = time.time()
            if not marker.exists() or now - marker.stat().st_mtime > 3600:
                marker.touch()
                for entry in cache.glob("*/*"):
                    if entry.is_file() and now - entry.stat().st_mtime > 86400:
                        entry.unlink(missing_ok=True)
            env["WALLY_ANALYZER_CACHE"] = str(cache)
        except OSError:
            env.pop("WALLY_ANALYZER_CACHE", None)
    subprocess.run(
        [*command, mode, str(project), str(sdk)],
        cwd=project, check=True, capture_output=True, text=True, timeout=90,
        env=env,
    )


def instrument(project: Path) -> dict[Path, bytes]:
    if (project / PROBE).exists():
        return {}
    originals = {}
    staged = project / ".wally-visual"
    try:
        _run(project, "instrument")
        for path in (staged / "lib").rglob("*.dart"):
            target = project / path.relative_to(staged)
            originals[target] = target.read_bytes()
            target.write_bytes(path.read_bytes())
        if originals:
            shutil.copyfile(SCRIPTS / Path(PROBE).name, project / PROBE)
        shutil.copyfile(staged / "widgets.json", project / "web" / MANIFEST)
        return originals
    except (OSError, subprocess.SubprocessError, VisualEditError) as error:
        restore(project, originals, keep_manifest=False)
        logger.warning("Could not map Flutter preview widgets: %s", getattr(error, "stderr", None) or error)
        return {}
    finally:
        shutil.rmtree(staged, ignore_errors=True)


def restore(project: Path, originals: dict[Path, bytes], *, keep_manifest: bool) -> None:
    for path, source in originals.items():
        path.write_bytes(source)
    if originals:
        (project / PROBE).unlink(missing_ok=True)
    if not keep_manifest:
        (project / "web" / MANIFEST).unlink(missing_ok=True)


def change_source(project: Path, manifest: Path, operation: dict) -> tuple[str, str]:
    try:
        (project / ".wally-published.json").write_bytes(manifest.read_bytes())
        (project / ".wally-operation.json").write_text(json.dumps(operation))
        _run(project, "edit")
        result = json.loads((project / ".wally-result.json").read_text())
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        logger.warning("Could not apply visual edit: %s", getattr(error, "stderr", None) or error)
        raise VisualEditError("Wally couldn’t map this change to the current Flutter source.") from error
    if "error" in result:
        raise VisualEditError(result["error"])
    return result["path"], result["source"]

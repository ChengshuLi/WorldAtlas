"""Capture and restore build source bytes without depending on Git history."""

import base64
import gzip
import json
from collections.abc import Iterable, Mapping
from importlib.metadata import distribution
from pathlib import Path, PurePosixPath

from typing_extensions import TypedDict

from worldatlas.shared.files import json_bytes

SCHEMA = "worldatlas-source-code-v1"
PROJECT_SETUP_FILES = (
    "environment.yml",
    "pyproject.toml",
    "README.md",
    "database/schema.sql",
)
DATABASE_SCHEMA_GLOB = "database/schema/*.sql"
REQUIRED_SOURCE_FILES = {
    *PROJECT_SETUP_FILES,
    "src/worldatlas/__init__.py",
}


class SourceArchive(TypedDict):
    """Store captured files as Base64 strings keyed by their relative paths."""

    schema: str
    files: dict[str, str]


def _require_source_files(names: Iterable[str]) -> None:
    """Check that the archive has the files needed to install the project.

    Args:
        names: File paths relative to the archived project root.

    Raises:
        ValueError: One or more required files are missing.
    """
    missing = REQUIRED_SOURCE_FILES.difference(names)
    if missing:
        raise ValueError(
            f"source archive is missing required files: {', '.join(sorted(missing))}"
        )


def _package_source_paths(package: Path) -> dict[str, Path]:
    """List package files to capture, skipping bytecode and hidden files.

    Args:
        package: Resolved directory of the WorldAtlas package.

    Returns:
        Local paths keyed by their archive paths under ``src/worldatlas/``.
    """
    paths = {}
    for directory, subdirectories, filenames in package.walk():
        # Skip caches and hidden entries such as local .env and .DS_Store files.
        subdirectories[:] = [
            name
            for name in subdirectories
            if name != "__pycache__" and not name.startswith(".")
        ]
        for name in filenames:
            path = directory / name
            if not name.startswith(".") and path.suffix != ".pyc" and path.is_file():
                paths[f"src/worldatlas/{path.relative_to(package).as_posix()}"] = path
    return paths


def capture_source(package: Path | str) -> SourceArchive:
    """Capture the Python package and setup files used for this run.

    Args:
        package: Local worldatlas package directory.

    Returns:
        Archive dictionary with "schema" and "files". "files" maps relative
        paths such as "src/worldatlas/__init__.py" to Base64 strings.

    Raises:
        ValueError: A required file is missing or an input is a symlink.
    """
    package = Path(package).resolve()
    paths = _package_source_paths(package)
    project = next(
        (
            p
            for p in package.parents
            if (p / "environment.yml").is_file() and (p / "pyproject.toml").is_file()
        ),
        None,
    )
    if project is not None:
        paths.update(
            {
                name: project / name
                for name in PROJECT_SETUP_FILES
                if (project / name).is_file()
            }
        )
        paths.update(
            {
                p.relative_to(project).as_posix(): p
                for p in project.glob(DATABASE_SCHEMA_GLOB)
            }
        )
    else:
        installed = distribution("worldatlas")
        for item in installed.files or ():
            marker = "share/worldatlas/"
            if marker in item.as_posix():
                relative = item.as_posix().split(marker, 1)[1]
                if relative in PROJECT_SETUP_FILES or PurePosixPath(
                    relative
                ).full_match(DATABASE_SCHEMA_GLOB):
                    paths[relative] = Path(str(installed.locate_file(item)))
    _require_source_files(paths)
    files = {}
    for name, path in sorted(paths.items()):
        if path.is_symlink():
            raise ValueError("source archive cannot follow a symlink: " + str(path))
        files[name] = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"schema": SCHEMA, "files": files}


def write_source(path: Path | str, content: SourceArchive) -> None:
    """Write a new gzip-compressed JSON source archive.

    Args:
        path: Destination. The file must not already exist.
        content: Source archive dictionary.
    """
    with Path(path).open("xb") as output:
        output.write(gzip.compress(json_bytes(content), compresslevel=6, mtime=0))


def read_source(path: Path | str) -> SourceArchive:
    """Load and validate a gzip-compressed JSON source archive.

    Args:
        path: Archive file path.

    Returns:
        Archive dictionary with validated file paths and Base64 contents.
    """
    content = json.loads(gzip.decompress(Path(path).read_bytes()))
    source_files(content)
    return content


def source_files(content: SourceArchive) -> dict[str, bytes]:
    """Validate every archive path and decode the corresponding file.

    Args:
        content: Archive dictionary with a schema tag and Base64 file values.

    Returns:
        Archive-relative paths mapped to decoded file bytes.

    Raises:
        ValueError: The archive uses an unsafe path, has invalid bytes,
            or is missing required setup files.
    """
    if (
        not isinstance(content, dict)
        or content.get("schema") != SCHEMA
        or not isinstance(content.get("files"), dict)
    ):
        raise ValueError("unsupported source archive")
    files = {}
    for name, encoded in content["files"].items():
        path = PurePosixPath(name)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or path.as_posix() != name
        ):
            raise ValueError("invalid source archive path: " + name)
        try:
            files[name] = base64.b64decode(encoded, validate=True)
        except (TypeError, ValueError) as error:
            raise ValueError("invalid source archive bytes: " + name) from error
    _require_source_files(files)
    if any(
        parent.as_posix() in files
        for name in files
        for parent in PurePosixPath(name).parents
    ):
        raise ValueError("source archive path is both a file and a directory")
    return files


def restore_source(files: Mapping[str, bytes], output: Path | str) -> None:
    """Write the files decoded and checked by source_files into a new directory.

    Args:
        files: Paths relative to the source root, mapped to verified file bytes.
        output: Directory to create for the unpacked copy.

    Raises:
        FileExistsError: The output directory already exists.
    """
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    for name, raw in files.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

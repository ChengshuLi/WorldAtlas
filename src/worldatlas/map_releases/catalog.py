"""Resolve immutable release manifests from compact Neon catalog rows."""

import hashlib
import json
import re
from typing import NotRequired, cast

from psycopg import Connection
from typing_extensions import TypedDict

from worldatlas.shared.files import SHA256_PATTERN, JSONValue
from worldatlas.shared.r2 import R2Client
from worldatlas.shared.text import is_nonblank

RELEASE_BUCKET = "worldatlas"
HOMEPAGE = "index.html"
CANDIDATE = re.compile(r"(?P<version>v[0-9]+\.[0-9]+)-rc\.[1-9][0-9]*")


class ManifestPin(TypedDict):
    """Identify the R2 manifest recorded in a release catalog row."""

    id: str
    r2_bucket: str
    manifest_sha256: str


class CatalogRelease(ManifestPin):
    """Store the release identity and its publication status in Neon."""

    map_version: str
    is_official: bool
    is_current: bool


class ReleaseAsset(TypedDict):
    """Record an uploaded asset's key, integrity checks, and media type."""

    r2_key: str
    sha256: str
    size_bytes: int
    content_type: str


class ReleaseInputsAsset(TypedDict):
    """Name the asset holding the archived inputs and source code."""

    archive: str


class ReleaseManifest(TypedDict):
    """Describe release assets and optional replay and comparison metadata."""

    objects: dict[str, ReleaseAsset]
    inputs: NotRequired[ReleaseInputsAsset]
    decoded_sha256: NotRequired[dict[str, str]]


def release_prefix(release_id: str) -> str:
    """Build the R2 key prefix for a release.

    Args:
        release_id: Exact catalog ID, such as ``v8.4-rc.1``.

    Returns:
        The release folder with a trailing slash, such as ``releases/v8.4-rc.1/``.
    """
    return f"releases/{release_id}/"


def version(candidate: str) -> str:
    """Get the map version from a numbered release candidate.

    Args:
        candidate: Numbered release ID, such as ``v8.4-rc.1``.

    Returns:
        The version shared by its candidates, such as ``v8.4``.

    Raises:
        ValueError: The ID is missing a valid candidate number.
    """
    match = CANDIDATE.fullmatch(candidate)
    if not match:
        raise ValueError("candidate must look like v9.0-rc.1")
    return match["version"]


def lookup_release(database: Connection, identity: str) -> CatalogRelease:
    """Look up an exact release or the official choice for a map version.

    Args:
        database: Open PostgreSQL connection to the release catalog.
        identity: A release ID such as ``v8.4-rc.1`` or a version such as ``v8.4``.

    Returns:
        Catalog values keyed by column name, including the R2 bucket,
        manifest checksum, and publication flags.

    Raises:
        ValueError: The identity resolves to zero or multiple catalog rows.
    """
    rows = database.execute(
        "SELECT id,map_version,r2_bucket,manifest_sha256,is_official,is_current "
        "FROM atlas.map_releases WHERE id=%s OR (map_version=%s AND is_official)",
        (identity, identity),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError(f"no unique release for {identity}")
    release_id, map_version, bucket, checksum, official, current = rows[0]
    return {
        "id": release_id,
        "map_version": map_version,
        "r2_bucket": bucket,
        "manifest_sha256": checksum,
        "is_official": official,
        "is_current": current,
    }


def read_manifest(storage: R2Client, release: ManifestPin) -> ReleaseManifest:
    """Fetch the manifest from R2 and check it against the catalog.

    Args:
        storage: Open R2 client.
        release: Catalog values containing the release ID, bucket, and manifest checksum.

    Returns:
        The parsed manifest after checking its checksum and asset entries.

    Raises:
        ValueError: The bytes differ from the catalog checksum or the manifest is invalid.
        R2ObjectMissing: The manifest key does not exist.
    """
    key = release_prefix(release["id"]) + "manifest.json"
    with storage.open(release["r2_bucket"], key) as remote:
        raw = remote.body.read()
    if hashlib.sha256(raw).hexdigest() != release["manifest_sha256"]:
        raise ValueError("release manifest does not match its Neon checksum")
    manifest = json.loads(raw)
    return validate_manifest(manifest, release["id"])


def validate_manifest(manifest: JSONValue, release_id: str) -> ReleaseManifest:
    """Check where the release files belong and how to verify their bytes.

    Args:
        manifest: Parsed JSON with an ``objects`` mapping keyed by file name.
        release_id: Exact catalog ID used to derive the allowed R2 folder.

    Returns:
        The validated manifest.

    Raises:
        ValueError: An asset key escapes its release, its metadata is invalid,
            or the manifest lacks a required map stream.
    """
    if not isinstance(manifest, dict) or not isinstance(manifest.get("objects"), dict):
        raise ValueError("invalid release manifest")
    folder = release_prefix(release_id)
    for name, asset in manifest["objects"].items():
        if not isinstance(asset, dict):
            raise ValueError(f"invalid release object for {name!r}")
        # Asset names are relative paths such as legend/entities.json.
        if "\\" in name or any(part in ("", ".", "..") for part in name.split("/")):
            raise ValueError(f"invalid release asset path: {name!r}")
        # Cleanup deletes the manifest last so it can retry with the same list.
        if name == "manifest.json":
            raise ValueError("manifest.json must stay outside the asset list")
        # Derive the expected key so cleanup stays inside this release's folder.
        if asset.get("r2_key") != folder + name:
            raise ValueError(f"release asset has the wrong R2 key: {name!r}")

        size_bytes = asset.get("size_bytes")
        if type(size_bytes) is not int or size_bytes < 0:
            raise ValueError(f"invalid byte count for release asset {name!r}")
        sha256 = asset.get("sha256")
        if not isinstance(sha256, str) or not re.fullmatch(SHA256_PATTERN, sha256):
            raise ValueError(f"invalid SHA-256 for release asset {name!r}")
        content_type = asset.get("content_type")
        if not isinstance(content_type, str) or not is_nonblank(content_type):
            raise ValueError(f"missing content type for release asset {name!r}")
    if not {"rows.u32le.gz", "runs.u32le.gz"} <= manifest["objects"].keys():
        raise ValueError("release manifest lacks map streams")
    return cast(ReleaseManifest, manifest)

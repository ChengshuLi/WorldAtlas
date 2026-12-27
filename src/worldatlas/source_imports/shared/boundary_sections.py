"""Share boundary section measurements between import, map builds and review."""

import hashlib
from collections.abc import Mapping
from typing import TypedDict

from worldatlas.geodesy.geojson import geometry_for_fingerprint
from worldatlas.shared.files import JSONValue, Sha256Digest, compact_json_bytes


class SectionBreaks(TypedDict):
    """Index the joins of an assembled line by cumulative edge count.

    Only edges within a GeoJSON part count. Connector lengths in metres use
    zero-based section numbers. The digest binds both to the imported line,
    recipe and file hashes.
    """

    after_edges: list[int]
    connector_m: dict[str, float]
    sha256: Sha256Digest


def section_breaks_digest(
    arguments: Mapping[str, JSONValue],
    checksums: dict[str, str],
    geometry: Mapping[str, JSONValue],
    ends: list[int],
    lengths: dict[str, float],
) -> Sha256Digest:
    """Fingerprint section measurements and their calculation inputs.

    Args:
        arguments: Saved construction arguments, including any review citations.
        checksums: SHA-256 by calculation source ID.
        geometry: Imported GeoJSON line.
        ends: Cumulative edge counts at each join.
        lengths: Connector lengths in metres by section index.

    Returns:
        The lowercase hexadecimal SHA-256 used at import and build time.
    """
    # Evidence files are cited for review and never enter the calculation.
    inputs = dict(arguments)
    inputs.pop("evidence_sources", None)
    data = compact_json_bytes(
        [inputs, checksums, geometry_for_fingerprint(geometry), ends, lengths]
    )
    return hashlib.sha256(data).hexdigest()

"""Define and fingerprint imported boundary sections for review."""

import hashlib
from collections.abc import Mapping

from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import GeoJSONLineString
from worldatlas.shared.files import JSONValue, Sha256Digest, compact_json_bytes


class SectionBreaks(TypedDict):
    """Index the joins of an assembled line by cumulative edge count.

    Each count is the join’s vertex index. The digest binds these indices
    to the imported line, recipe and file hashes.
    """

    after_edges: list[int]
    sha256: Sha256Digest


def make_section_breaks(
    arguments: Mapping[str, JSONValue],
    checksums: Mapping[str, str],
    geometry: GeoJSONLineString,
    after_edges: list[int],
) -> SectionBreaks:
    """Pair the join indices with a fingerprint of the line and its inputs.

    Args:
        arguments: Saved construction arguments, including any review citations.
        checksums: SHA-256 by calculation source ID.
        geometry: Final GeoJSON line as saved by the assembler.
        after_edges: Cumulative edge counts at each join.

    Returns:
        The record saved by the importer and recomputed by the review viewer.
    """
    # Evidence files are cited for review and never enter the calculation.
    inputs = dict(arguments)
    inputs.pop("evidence_sources", None)
    # JSONB stores −0.0 as 0.0. Copy only the rows containing a zero and
    # preserve all nonzero coordinates, including tiny negative values.
    points = geometry["coordinates"].copy()
    for i, (x, y) in enumerate(points):
        if x == 0 or y == 0:
            points[i] = [abs(x) if x == 0 else x, abs(y) if y == 0 else y]
    line = {**geometry, "coordinates": points}
    data = compact_json_bytes([inputs, checksums, line, after_edges])
    return SectionBreaks(
        after_edges=after_edges, sha256=hashlib.sha256(data).hexdigest()
    )

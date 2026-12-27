"""Share boundary section measurements between import, map builds and review."""

import hashlib
from collections.abc import Mapping
from itertools import pairwise
from typing import TypedDict

from worldatlas.geodesy.geojson import GeoJSONGeometry, geometry_for_fingerprint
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


class SourceChecksum(TypedDict):
    """Identify the source bytes recorded in a frozen selection."""

    sha256: str


def validate_section_breaks(
    geometry: GeoJSONGeometry,
    method: str,
    args: Mapping[str, JSONValue],
    assets: Mapping[str, SourceChecksum],
    breaks: SectionBreaks | None,
) -> None:
    """Verify the saved measurements without replaying any source files.

    Args:
        geometry: Imported geometry from the frozen selection.
        method: Registered construction method.
        args: Saved construction arguments.
        assets: Frozen catalog records by source ID.
        breaks: Measurements stored alongside the geometry, if present.

    Raises:
        ValueError: Measurements are missing, unexpected, invalid or stale.
    """
    if method != "assembled_boundary":
        if breaks is not None or "sections" in args:
            raise ValueError("Unexpected sections on a non-boundary feature")
        return
    sections = args.get("sections")
    if not isinstance(sections, list) or not sections:
        raise ValueError("Invalid boundary sections")
    connectors = set()
    for index, section in enumerate(sections):
        if not isinstance(section, dict):
            raise ValueError("Invalid boundary section")
        if "flow" in section or section.get("via"):
            connectors.add(str(index))
    if len(sections) == 1 and not connectors:
        if breaks is not None:
            raise ValueError("Unexpected section measurements")
        return

    sources = args.get("sources")
    if not isinstance(breaks, dict) or not isinstance(sources, dict):
        raise ValueError("Missing section measurements or source IDs")
    # A split at 180° contributes no edge between consecutive parts.
    if geometry["type"] == "LineString":
        edges = len(geometry["coordinates"]) - 1
    elif geometry["type"] == "MultiLineString":
        edges = sum(len(part) - 1 for part in geometry["coordinates"])
    else:
        raise ValueError("Expected a line boundary")
    ends = breaks.get("after_edges")
    lengths = breaks.get("connector_m")
    if (
        not isinstance(ends, list)
        or len(ends) != len(sections) - 1
        or any(type(end) is not int for end in ends)
        or any(a >= b for a, b in pairwise([0, *ends, edges]))
        or not isinstance(lengths, dict)
        or lengths.keys() != connectors
        or any(
            type(m) not in (int, float) or not 0 <= m < float("inf")
            for m in lengths.values()
        )
    ):
        raise ValueError("Invalid edge counts or connector lengths")
    checksums = {}
    for sid in sources.values():
        if not isinstance(sid, str) or sid not in assets:
            raise ValueError("Missing calculation source")
        checksums[sid] = assets[sid]["sha256"]
    if section_breaks_digest(args, checksums, geometry, ends, lengths) != breaks.get(
        "sha256"
    ):
        raise ValueError("Stale section measurements")

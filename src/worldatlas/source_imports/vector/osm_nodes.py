"""Read raw OpenStreetMap points for vector selections and boundary endpoints."""

from collections.abc import Set
from pathlib import Path
from typing import NamedTuple, cast

import osmium
from osmium.filter import IdFilter
from osmium.io import File
from osmium.osm import NODE, Node


class OsmNode(NamedTuple):
    """An OSM point in longitude, latitude order and its original tags."""

    position: tuple[float, float]
    tags: dict[str, str]


def read_osm_nodes(path: Path | str, ids: Set[str]) -> dict[str, OsmNode]:
    """Read selected nodes in one pass, including untagged coastline vertices.

    Args:
        path: Standalone OSM XML or PBF file.
        ids: Requested node IDs as decimal strings.

    Returns:
        Positions in WGS84 degrees and tags keyed by node ID.

    Raises:
        ValueError: A requested node is missing, duplicated, deleted or invalid.
    """
    numbers = [int(key) for key in ids]
    if any(number <= 0 for number in numbers):
        raise ValueError("OSM node IDs must be positive")
    nodes = {}
    # Osmium's filename detection is case-sensitive. Use the same format
    # for a provider's .PBF or .OSM as for its lowercase counterpart.
    source = File(str(path), Path(path).suffix[1:].lower())
    for entry in osmium.FileProcessor(source, NODE).with_filter(IdFilter(numbers)):
        node = cast(Node, entry)
        key = str(node.id)
        if key in nodes or node.deleted:
            raise ValueError(f"duplicate or deleted OSM node {key}")
        location = node.location
        if not location.valid():
            raise ValueError("invalid OSM node coordinates")
        # Osmium releases the source object when the iterator advances.
        nodes[key] = OsmNode((location.lon, location.lat), dict(node.tags))
    if nodes.keys() != ids:
        raise ValueError(f"missing OSM nodes {sorted(ids - nodes.keys())}")
    return nodes

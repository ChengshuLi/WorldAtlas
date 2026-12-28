"""Read raw OpenStreetMap points for vector selections and boundary endpoints."""

import re
from collections.abc import Set
from pathlib import Path
from typing import NamedTuple, cast

import osmium
from osmium.filter import IdFilter
from osmium.io import File
from osmium.osm import NODE, Node

from worldatlas.source_imports.shared.recipe_types import integer_id_pattern

_NODE_ID = re.compile(integer_id_pattern(signed=False))


class OsmNode(NamedTuple):
    """An OSM point in longitude, latitude order and its original tags."""

    position: tuple[float, float]
    tags: dict[str, str]


def validate_node_id(key: str) -> None:
    """Check a recipe's OSM node ID before reading its source.

    Args:
        key: Node ID as supplied or converted from an integer.

    Raises:
        ValueError: The ID is not a positive integer in canonical decimal form.
    """
    if key == "0" or not _NODE_ID.fullmatch(key):
        raise ValueError(
            f"Expected a positive OSM node ID without leading zeros, got {key!r}"
        )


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
    numbers = []
    for key in ids:
        validate_node_id(key)
        numbers.append(int(key))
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

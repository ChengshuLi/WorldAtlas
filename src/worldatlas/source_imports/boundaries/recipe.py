"""Describe the ordered sections and endpoint choices of a boundary recipe."""

from typing import Annotated, NotRequired

from pydantic import Field, NonNegativeInt
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import Position
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.sources import GridReference, SourcePoint
from worldatlas.source_imports.shared.recipe_types import PositiveFiniteFloat


class DivideCorner(TypedDict, closed=True):
    """Select the divide corner closest to a hint or source point."""

    nearest_divide: NonEmptyText
    near: GridReference


type BoundaryPoint = SourcePoint | DivideCorner


class SourceSection(TypedDict, closed=True):
    """Use a named line that was read from a source file."""

    line: NonEmptyText
    arc_through: NotRequired[Position]


class DivideSection(TypedDict, closed=True):
    """Use a terrain divide as calculated."""

    divide: NonEmptyText
    reviewed_forks: NotRequired[list[int | NonEmptyText]]


# Require one spelling per group so "03" and "3" cannot overwrite each other.
GroupKey = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)$")]
GroupId = NonNegativeInt | GroupKey


class FlowSettings(TypedDict, closed=True):
    """Trace drainage from a divide to the adjacent published stream."""

    terrain: NonEmptyText
    point: SourcePoint
    inside_group: GroupId
    outside_groups: Annotated[list[NonNegativeInt], Field(min_length=1)]


class FlowSection(TypedDict, closed=True):
    """Use a calculated route to the first contact with a mapped stream."""

    flow: FlowSettings


class GeodesicConnector(TypedDict, closed=True):
    """Connect two reviewed points using short WGS84 geodesic segments."""

    start: BoundaryPoint
    end: BoundaryPoint
    max_step_m: PositiveFiniteFloat


class GeodesicSection(TypedDict, closed=True):
    """Use a geodesic connector between two boundary sections."""

    geodesic: GeodesicConnector


type BoundarySection = SourceSection | DivideSection | FlowSection | GeodesicSection


class JoinSelection(TypedDict, closed=True):
    """Choose the intersection of adjacent sections nearest this coordinate."""

    near: Position

"""Describe the saved identity and completed report for a map build."""

from typing import NotRequired

from typing_extensions import TypedDict

from worldatlas.map_build.execution.timing import TimingReport
from worldatlas.shared.files import FilePin

RUN_IDENTITY_SCHEMA = "worldatlas-end-to-end-run-identity-v3"


class PhysicalReuse(TypedDict):
    """Identify the completed physical grid and files reused by a build."""

    schema: str
    status: str
    source_run: str
    pins: list[FilePin]


class RunIdentity(TypedDict):
    """Store the pinned inputs and options required to resume a build."""

    schema: str
    request: FilePin
    output: str
    divide: list[int] | None
    reuse_from: str | None
    recompute_division: bool
    input_selection_sha256: str
    save_colors_to_neon: bool
    physical_reuse: NotRequired[PhysicalReuse]


class ColoringPolicy(TypedDict):
    """Record the coloring rules and settings needed to reuse saved RGBs."""

    version: int
    neighbor_distance_degrees: int
    water_rgb: list[int]
    unbuilt_land_rgb: list[int]


class FinalMapPins(TypedDict):
    """Pin the final map's row offsets, coded runs, and grid report."""

    rows: FilePin
    runs: FilePin
    report: FilePin


class BuildReport(TimingReport):
    """Record the inputs, physical grid, encoded map and colors of a finished build."""

    schema: str
    status: str
    request: FilePin
    runner: FilePin
    original_run_identity: FilePin
    physical_directory: str
    physical_outputs: list[FilePin]
    final: FinalMapPins
    map_modes: FilePin
    coloring_policy: ColoringPolicy
    color_ownership_sha256: dict[str, str]
    physical_reuse: NotRequired[PhysicalReuse]

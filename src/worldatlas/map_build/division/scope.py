"""Select a rule's area, then find which cells it can claim.

Polygons, component points and landmass points select the area. Restrict it
to the rule's physical class before filtering by ownership and connectivity.
A rule that needs both results can read them together as the scope visits each row.
"""

from collections.abc import Callable, Iterator, Sequence
from functools import cached_property

import numpy as np
from numba import njit
from shapely import union_all
from shapely.geometry import shape

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.geometry import PolygonRasterizer, polygon_grid_bounds
from worldatlas.map_build.core.grid import Grid, column_windows
from worldatlas.map_build.core.layers import column_spans
from worldatlas.map_build.core.physical_codes import (
    PHYSICAL_CLASS_BY_CODE,
    PHYSICAL_CODE_BY_CLASS,
)
from worldatlas.map_build.core.rle import (
    RowRunGrid,
    complete_row,
    expand_run_window,
    merge_adjacent_runs,
    nonzero_row_spans,
    overlay,
)
from worldatlas.map_build.division.contracts import CompiledPointFeature, CompiledRule
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.inputs.selection_types import EligibleClass


def selected(
    ids_to_check: np.ndarray, allowed_ids: Sequence[int] | np.ndarray
) -> np.ndarray:
    """Check each value against a sorted list of IDs.

    Args:
        ids_to_check: 1-D array of IDs to check.
        allowed_ids: Sorted allowed IDs.

    Returns:
        Bool array marking allowed values in input order.
    """
    allowed_ids = np.asarray(allowed_ids, dtype=np.uint32)
    if not len(allowed_ids):
        return np.zeros(len(ids_to_check), dtype=bool)
    insertion_indices = np.searchsorted(allowed_ids, ids_to_check)
    lookup_indices = np.minimum(insertion_indices, len(allowed_ids) - 1)
    return (insertion_indices < len(allowed_ids)) & (
        allowed_ids[lookup_indices] == ids_to_check
    )


@njit(cache=True, boundscheck=True)
def _masked_components(
    runs: np.ndarray, ends: np.ndarray, codes: np.ndarray, wanted: int
) -> np.ndarray:
    """Intersect component spans with one value in a complete row.

    Args:
        runs: Sorted (first column, exclusive end, component ID) records.
        ends: Exclusive end columns of the mask runs.
        codes: Matching eligibility flags or owner IDs.
        wanted: Mask value to keep.

    Returns:
        Matching parts of the original spans, preserving component ID zero.
    """
    # Each mask boundary can split at most one component run.
    result = np.empty((len(runs) + len(ends), 3), dtype=np.uint32)
    count = 0
    index = 0
    for start, end, component in runs:
        while start < end:
            while ends[index] <= start:
                index += 1
            stop = min(end, ends[index])
            if codes[index] == wanted:
                result[count] = start, stop, component
                count += 1
            start = stop
    return result[:count].copy()


class Scope:
    """Prepare the geographic scope and eligible cells of one rule.

    Polygons and scope points select the area inside the parent. Boundary
    lines divide that area. To claim cells, a rule also applies its physical
    class, existing ownership, and optional connectivity filters.
    """

    def __init__(
        self,
        rule: CompiledRule,
        grid: Grid,
        physical_grid: RowRunGrid,
        parent_membership: RowRunGrid,
        starting_ownership: RowRunGrid,
        physical_component_grid: Callable[[str], ComponentGrid],
        *,
        get_eligible_component_grid: Callable[[EligibleClass, bool], ComponentGrid]
        | None = None,
    ) -> None:
        """Resolve a rule's polygon and component selectors.

        Args:
            rule: Compiled rule with its scope features and output filters.
            grid: Dimensions and coordinates of the build grid.
            physical_grid: Row-run grid of land and water codes.
            parent_membership: Row-run mask with 1 for parent cells, stored from
                the first occupied row through the last.
            starting_ownership: Row-run grid of owner IDs before this rule group.
            physical_component_grid: Look up the parent's dry-land, landmass
                or water components.
            get_eligible_component_grid: Optional lookup for components formed from
                cells matching the rule's physical class and ownership filter.

        Raises:
            ValueError: A scope point does not identify a compatible component.
        """
        self.rule = rule
        self.grid = grid
        self.physical_grid = physical_grid
        self.parent_membership = parent_membership
        self.starting_ownership = starting_ownership
        self.physical_component_grid = physical_component_grid
        self._get_eligible_component_grid = get_eligible_component_grid
        rule_features = rule["features"]
        scope_areas = rule_features.get("scope_area", ())
        scope_points = rule_features.get("scope_component", ())
        landmasses = rule_features.get("scope_landmass", ())
        has_points = bool(scope_points or landmasses)
        self._has_scope_selectors = has_points or bool(scope_areas)
        self._point_only_scope = has_points and not scope_areas
        self._expands_polygons_to_components = rule["unit"] == "component" and bool(
            scope_areas
        )
        scope_polygons = [shape(dict(feature["geometry"])) for feature in scope_areas]
        self._scope_geometry = union_all(scope_polygons) if scope_polygons else None
        self.polygon_bounds = (
            polygon_grid_bounds(self._scope_geometry, grid)
            if self._scope_geometry is not None
            else None
        )
        self._polygon_only_columns = (
            self.polygon_bounds[:2]
            if self.polygon_bounds is not None and not has_points
            else None
        )
        # Keep the first row number and cell mask for the current polygon batch.
        self._polygon_mask_batch = None
        self._scope_point_component_ids_by_class = self._resolve_scope_component_ids(
            scope_points, landmasses
        )

    def components_on_landmasses(
        self, points: Sequence[CompiledPointFeature]
    ) -> set[int]:
        """Find the dry components on landmasses selected by scope or reference points.

        Args:
            points: Landmass selectors from a compiled land rule.

        Returns:
            IDs of all dry components on the selected landmasses within the parent.

        Raises:
            ValueError: A point does not identify dry land within the parent.
        """
        if not points:
            return set()
        dry_land = self.physical_component_grid("land")
        landmass = self.physical_component_grid("landmass")
        ids: set[int] = set()
        for feature in points:
            cell = self.grid.cell_at(*feature["geometry"]["coordinates"])
            if cell is None:
                raise ValueError("landmass selector is outside the grid")
            key = landmass.component_id_at_cell(*cell)
            if key is None or dry_land.component_id_at_cell(*cell) is None:
                raise ValueError("a landmass selector must identify parent land")
            ids.add(key)
        wanted = np.asarray(sorted(ids), dtype=np.uint32)
        result: set[int] = set()
        for y in range(*landmass.row_bounds(wanted)):
            check_cancelled()
            mass = landmass.row(y)
            # Subtracting water can only split a landmass. Each dry run is
            # fully contained by a single landmass.
            dry = dry_land.row(y)
            positions = np.searchsorted(mass[:, 1], dry[:, 0], side="right")
            result.update(dry[selected(mass[positions, 2], wanted), 2].tolist())
        return result

    def _resolve_scope_component_ids(
        self,
        scope_points: Sequence[CompiledPointFeature],
        landmasses: Sequence[CompiledPointFeature],
    ) -> dict[str, np.ndarray]:
        """Collect all parent components selected by either kind of scope point.

        Args:
            scope_points: The rule's ``scope_component`` point features.
            landmasses: The rule's ``scope_landmass`` point features.

        Returns:
            ``land`` and ``water`` mapped to sorted 1-D uint32 arrays of component IDs.

        Raises:
            ValueError: A point is outside the parent's physical grid or lands on
                a physical class the rule cannot claim.
        """
        scope_point_component_ids_by_class: dict[str, set[int]] = {
            "land": self.components_on_landmasses(landmasses),
            "water": set(),
        }
        rule_physical_class = self.rule["physical_class"]
        for scope_point in scope_points:
            longitude, latitude = scope_point["geometry"]["coordinates"]
            point_cell = self.grid.cell_at(longitude, latitude)
            if point_cell is None:
                raise ValueError("scope component point is outside the grid")
            column, row_index = point_cell
            run_ends, physical_codes = self.physical_grid.row(row_index)
            point_code = int(
                physical_codes[np.searchsorted(run_ends, column, side="right")]
            )
            physical_class = PHYSICAL_CLASS_BY_CODE.get(point_code)
            if physical_class is None:
                raise ValueError("scope component point is outside the physical domain")
            if rule_physical_class != "mixed" and rule_physical_class != physical_class:
                raise ValueError("scope component has an incompatible physical class")
            component_grid = self.physical_component_grid(physical_class)
            component_id = component_grid.component_id_at_cell(column, row_index)
            if component_id is None:
                raise ValueError("scope component point is outside the parent")
            scope_point_component_ids_by_class[physical_class].add(component_id)
        return {
            physical_class: np.asarray(sorted(component_ids), dtype=np.uint32)
            for physical_class, component_ids in scope_point_component_ids_by_class.items()
        }

    @cached_property
    def eligible_land_runs(self) -> dict[int, np.ndarray]:
        """Select land once for both the island search and its claims.

        Returns:
            Nonempty rows of (first column, exclusive end, component ID).
        """
        components = self.physical_component_grid("land")
        rows = {}
        for y in self.assignment_row_range:
            check_cancelled()
            runs = components.row(y)
            if not len(runs):
                continue
            # The parent's dry components already exclude water and other
            # parents. A narrower area or connectivity constraint still needs
            # the rule's full selection.
            if self._has_scope_selectors or self.rule["features"].get("connected_to"):
                runs = _masked_components(runs, *self.eligible_cell_runs_for_row(y), 1)
            elif self.rule["unassigned_only"]:
                runs = _masked_components(runs, *self.starting_ownership.row(y), 0)
            if len(runs):
                rows[y] = runs
        return rows

    def iter_eligible_cell_rows(
        self,
    ) -> Iterator[tuple[int, list[tuple[int, int, int]]]]:
        """Read the nonempty rows of cells the rule can claim.

        Yields:
            (row_index, spans), where each span is a (first_column,
            exclusive_end_column, 1) tuple.
        """
        for row_index in self.assignment_row_range:
            eligible_spans = nonzero_row_spans(
                *self.eligible_cell_runs_for_row(row_index)
            )
            if eligible_spans:
                yield row_index, eligible_spans

    def iter_physical_and_eligible_cell_rows(
        self,
    ) -> Iterator[tuple[int, list[tuple[int, int, int]], list[tuple[int, int, int]]]]:
        """Read the same scope before and after applying the assignment filters.

        Yields:
            (row_index, physical_spans, eligible_spans) for each row with physical
            cells in scope. Both lists contain (first_column, end_column, 1)
            tuples with exclusive ends. They share one list when the filters
            return the same runs. A row can have physical cells and no eligible
            cells, such as basin water that already has an owner.
        """
        for row_index in self.assignment_row_range:
            area = self._select_assignment_area_row(row_index)
            physical_runs = self._filter_row_by_physical_class(row_index, area)
            eligible_runs = self._apply_assignment_filters(row_index, physical_runs)
            physical_spans = nonzero_row_spans(*physical_runs)
            if not physical_spans:
                continue
            eligible_spans = (
                physical_spans
                if eligible_runs is physical_runs
                else nonzero_row_spans(*eligible_runs)
            )
            yield row_index, physical_spans, eligible_spans

    def eligible_cell_runs_for_row(
        self, row_index: int
    ) -> tuple[np.ndarray, np.ndarray]:
        """Find the cells a rule can assign on a row.

        Args:
            row_index: Global row number.

        Returns:
            Two uint32 arrays of exclusive run ends and 0 or 1 cell values.
        """
        area = self._select_assignment_area_row(row_index)
        if self.rule["features"].get("connected_to"):
            # The connectivity grid already excludes cells of the wrong class
            # and any prior assignments the rule must preserve.
            runs = (
                self._polygon_mask_row_to_runs(area)
                if isinstance(area, np.ndarray)
                else area
            )
        else:
            runs = self._filter_row_by_physical_class(row_index, area)
        return self._apply_assignment_filters(row_index, runs)

    def _select_assignment_area_row(
        self, row_index: int
    ) -> tuple[np.ndarray, np.ndarray] | np.ndarray:
        """Select the parent cells or whole components in the rule's area.

        A polygon-only cell scope keeps the rasterizer's mask. The physical
        class filter can work directly within that window and encode only the
        filtered cells as runs. Parent and component selections keep their
        existing runs, which store a stretch of cells in one record.

        Args:
            row_index: Global row number.

        Returns:
            Full-row runs marking the area, or a bool mask restricted to
            the polygon column window.
        """
        check_cancelled()
        if self._expands_polygons_to_components:
            return self._component_mask_runs_for_row(
                row_index, self.selected_component_ids_by_class
            )
        return self._select_geographic_area_row(row_index)

    def _filter_row_by_physical_class(
        self, row_index: int, area: tuple[np.ndarray, np.ndarray] | np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Keep cells of the requested physical class in the selected area.

        Args:
            row_index: Global row number.
            area: Full-row runs or a bool mask in the polygon column window.

        Returns:
            Two uint32 arrays covering the full row for the assignment filters.
            They give exclusive run ends and 0 or 1 cell values.
        """
        physical_class = self.rule["physical_class"]
        # A polygon-only cell scope arrives as a mask limited to its columns.
        if isinstance(area, np.ndarray):
            if physical_class == "mixed":
                # Keep both classes and convert the mask to runs for step 3.
                return self._polygon_mask_row_to_runs(area)
            assert self._polygon_only_columns is not None
            first_column, end_column = self._polygon_only_columns
            # Read land or water codes in the same window as the mask.
            physical_codes = self.physical_grid.crop(
                row_index, first_column, end_column
            )
            physical_mask = area & (
                physical_codes == PHYSICAL_CODE_BY_CLASS[physical_class]
            )
            return self._polygon_mask_row_to_runs(physical_mask)
        # Mixed rules keep both classes. Point-only scopes and polygons using
        # the majority test already picked components of the requested class.
        if (
            physical_class == "mixed"
            or self._point_only_scope
            or self._expands_polygons_to_components
        ):
            return area
        # With no scope selectors, the parent can contain both land and water.
        # When a cell rule combines a polygon and scope points, the polygon
        # can also add cells of either class.
        _, run_ends, (in_scope, physical_codes) = overlay(
            area, self.physical_grid.row(row_index)
        )
        in_physical_scope = (in_scope != 0) & (
            physical_codes == PHYSICAL_CODE_BY_CLASS[physical_class]
        )
        return merge_adjacent_runs(
            run_ends.astype(np.uint32), in_physical_scope.astype(np.uint32)
        )

    def _apply_assignment_filters(
        self, row_index: int, runs: tuple[np.ndarray, np.ndarray]
    ) -> tuple[np.ndarray, np.ndarray]:
        """Restrict area runs to reachable cells or remove existing owners.

        Args:
            row_index: Global row number.
            runs: Area mask, already filtered by physical class unless
                the connectivity grid supplies that filter.

        Returns:
            Exclusive run ends and a 0 or 1 eligibility mask.
        """
        if self.rule["features"].get("connected_to"):
            components = self._eligible_component_grid.row(row_index)
            # Use one-based row positions so zero means a gap even when
            # component ID zero is a valid destination.
            numbered = components.copy()
            numbered[:, 2] = np.arange(1, len(components) + 1)
            _, ends, (inside, positions) = overlay(
                runs, complete_row(self.grid.width, numbered)
            )
            eligible = (inside != 0) & (positions != 0)
            # A rule with no eligible cells never needs a reference point.
            if eligible.any():
                ids = components[positions[eligible] - 1, 2]
                eligible[eligible] = selected(ids, self._reference_component_ids)
        elif self.rule["unassigned_only"]:
            _, ends, (inside, owners) = overlay(
                runs, self.starting_ownership.row(row_index)
            )
            eligible = (inside != 0) & (owners == 0)
        else:
            return runs
        return merge_adjacent_runs(
            ends.astype(np.uint32, copy=False), eligible.astype(np.uint32)
        )

    @cached_property
    def _reference_component_ids(self) -> np.ndarray:
        """Find the eligible parent components picked by connected_to points.

        Returns:
            Sorted uint32 component IDs.

        Raises:
            ValueError: A reference point lies outside eligible parent territory.
        """
        component_ids = set()
        for feature in self.rule["features"].get("connected_to", ()):
            longitude, latitude = feature["geometry"]["coordinates"]
            component_id = self._eligible_component_grid.component_id_at_point(
                longitude, latitude
            )
            if component_id is None:
                raise ValueError(
                    f"rule {self.rule['id']}: connectivity reference {longitude},{latitude} "
                    "is not eligible parent territory"
                )
            component_ids.add(component_id)
        return np.asarray(sorted(component_ids), dtype=np.uint32)

    @cached_property
    def _eligible_component_grid(self) -> ComponentGrid:
        """Get the shared grid of components formed from the parent's eligible cells.

        The grid covers the parent after the physical class and ownership
        filters. Scope selectors and reference points are applied later.

        Returns:
            Grid of connected cells matching the rule's class and ownership filter.

        Raises:
            ValueError: Connectivity lookup was not supplied for this rule.
        """
        if self._get_eligible_component_grid is None:
            raise ValueError("connected_to requires eligible parent connectivity")
        return self._get_eligible_component_grid(
            self.rule["physical_class"], self.rule["unassigned_only"]
        )

    @cached_property
    def assignment_row_range(self) -> range:
        """Find which rows may receive the rule's assignment.

        Returns:
            Range of row indices to check for eligible cells.
        """
        if not self._expands_polygons_to_components:
            return self.geographic_scope_row_range
        # A component can extend beyond the polygon that covers most of it.
        component_row_bounds = [
            self.physical_component_grid(physical_class).row_bounds(component_ids)
            for physical_class, component_ids in self.selected_component_ids_by_class.items()
            if len(component_ids)
        ]
        if not component_row_bounds:
            return range(0)
        return range(
            min(first for first, _ in component_row_bounds),
            max(end for _, end in component_row_bounds),
        )

    @cached_property
    def assignment_column_windows(self) -> tuple[tuple[int, int], ...]:
        """Return column ranges that can hold claims, splitting wrapped polygons.

        Returns:
            (first_column, exclusive_end_column) windows on the full grid.
        """
        if self._polygon_only_columns is not None and self.rule["unit"] == "cell":
            return column_windows(*self._polygon_only_columns, self.grid.width)
        return ((0, self.grid.width),)

    def geographic_scope_spans_for_row(self, row_index: int) -> list[tuple[int, int]]:
        """Read the parts of a row available for boundary division.

        Args:
            row_index: Row index.

        Returns:
            (first_column, end_column) spans in the geographic scope.
        """
        run_ends, run_values = self.geographic_scope_runs_for_row(row_index)
        run_starts = np.r_[0, run_ends[:-1]]
        return [
            (int(start), int(end))
            for start, end, in_scope in zip(run_starts, run_ends, run_values)
            if in_scope
        ]

    def geographic_scope_runs_for_row(
        self, row_index: int
    ) -> tuple[np.ndarray, np.ndarray]:
        """Combine polygon and point-selected scope inside the parent.

        Args:
            row_index: Row index.

        Returns:
            Run ends and values as uint32 arrays. Value 1 marks the scope.
        """
        selected_area = self._select_geographic_area_row(row_index)
        if isinstance(selected_area, np.ndarray):
            # An ndarray is a Boolean polygon mask. Convert it to full-row runs.
            return self._polygon_mask_row_to_runs(selected_area)
        return selected_area

    def _select_geographic_area_row(
        self, row_index: int
    ) -> tuple[np.ndarray, np.ndarray] | np.ndarray:
        """Find the cells within the geographic area on this row.

        Args:
            row_index: Global row number.

        Returns:
            Full-row runs marking the area, or a bool mask within the polygon
            column window when the polygon is the only scope selector.
        """
        if self._point_only_scope:
            # Points select whole components from the grid inside the parent.
            return self._component_mask_runs_for_row(
                row_index, self._scope_point_component_ids_by_class
            )
        parent_runs = self.parent_membership.row(row_index)
        if not self._has_scope_selectors:
            # A rule without selectors covers the whole parent.
            return parent_runs
        if self._polygon_only_columns is not None:
            # Clip the polygon mask to the parent within the polygon's column window.
            polygon_mask = self._polygon_mask_for_row(row_index)
            if polygon_mask is None:
                # This row lies outside the polygon's bounds.
                return complete_row(self.grid.width, ())
            # A single nonzero run means the parent owns the entire row.
            parent_values = parent_runs[1]
            if len(parent_values) == 1 and parent_values[0]:
                return polygon_mask
            first_column, end_column = self._polygon_only_columns
            parent_mask = expand_run_window(
                parent_runs, first_column, end_column, self.grid.width
            )
            return polygon_mask & (parent_mask != 0)
        # Combine the polygon and the components picked by points, then keep
        # cells inside the parent.
        _, run_ends, (in_polygon, in_point_components, in_parent) = overlay(
            self.polygon_coverage_runs_for_row(row_index),
            self._component_mask_runs_for_row(
                row_index, self._scope_point_component_ids_by_class
            ),
            parent_runs,
        )
        in_scope = ((in_polygon != 0) | (in_point_components != 0)) & (in_parent != 0)
        return merge_adjacent_runs(
            run_ends.astype(np.uint32), in_scope.astype(np.uint32)
        )

    @cached_property
    def geographic_scope_row_range(self) -> range:
        """Find rows that can contain the rule's unfiltered geographic scope.

        For example, Asia occupies rows 3 through 9. A scope polygon covers
        rows 1 through 4, and a point selects a component on rows 7 and 8. The
        result is ``range(3, 9)``, which includes rows 3 through 8. Later row
        masks skip cells in the gap on rows 5 and 6.

        Returns:
            Range of row indices, before filtering by class or current owner.
        """
        parent_rows = self.parent_membership.stored_rows
        if not self._has_scope_selectors:
            # A rule without a polygon or scope point can cover the whole parent.
            return parent_rows
        selector_row_bounds = []
        if self.polygon_bounds:
            # Include the rows covered by the scope polygon's bounds.
            selector_row_bounds.append(self.polygon_bounds[2:])
        # Include the full row range of each component selected by a point.
        selector_row_bounds.extend(
            self.physical_component_grid(physical_class).row_bounds(component_ids)
            for physical_class, component_ids in self._scope_point_component_ids_by_class.items()
            if len(component_ids)
        )
        nonempty_row_bounds = [
            (first_row, end_row)
            for first_row, end_row in selector_row_bounds
            if first_row < end_row
        ]
        if not nonempty_row_bounds:
            return range(0)
        # Scan one range covering all selectors, clipped to the parent's rows.
        return range(
            max(parent_rows.start, min(first for first, _ in nonempty_row_bounds)),
            min(parent_rows.stop, max(end for _, end in nonempty_row_bounds)),
        )

    @cached_property
    def selected_component_ids_by_class(self) -> dict[str, np.ndarray]:
        """Choose whole connected components within the parent.

        A ``scope_component`` point selects one component. A ``scope_landmass``
        point selects all dry components on its landmass. A ``scope_area``
        polygon selects a component if it covers more than half of
        the component's cells. Covering two of three cells selects all three.
        Without selectors, use every component of the rule's physical class.
        A mixed rule considers both land and water. Ownership is checked later
        when the rule reads the cells it can assign.

        Returns:
            Each applicable class (``land`` or ``water``) mapped to a sorted
            1-D uint32 array of selected component IDs, empty when none qualify.
        """
        physical_classes = (
            ("land", "water")
            if self.rule["physical_class"] == "mixed"
            else (self.rule["physical_class"],)
        )
        if not self.geographic_scope_row_range:
            return {
                physical_class: np.empty(0, dtype=np.uint32)
                for physical_class in physical_classes
            }
        selected_ids_by_class = {}
        for physical_class in physical_classes:
            component_grid = self.physical_component_grid(physical_class)
            total_cells_by_component = component_grid.cell_counts_by_component
            if not self._has_scope_selectors:
                selected_component_ids = set(total_cells_by_component)
            else:
                polygon_cells_by_component = (
                    component_grid.cell_counts_in_polygon(self._scope_geometry)
                    if self._scope_geometry is not None
                    else {}
                )
                point_selected_ids = set(
                    map(int, self._scope_point_component_ids_by_class[physical_class])
                )
                # A component of three cells needs two covered cells. A component of
                # four cells needs three.
                polygon_selected_ids = {
                    component_id
                    for component_id, polygon_cells in polygon_cells_by_component.items()
                    if 2 * polygon_cells > total_cells_by_component[component_id]
                }
                selected_component_ids = point_selected_ids | polygon_selected_ids
            selected_ids_by_class[physical_class] = np.asarray(
                sorted(selected_component_ids), dtype=np.uint32
            )
        return selected_ids_by_class

    def _component_mask_runs_for_row(
        self, row_index: int, component_ids_by_class: dict[str, np.ndarray]
    ) -> tuple[np.ndarray, np.ndarray]:
        """Mark cells in the selected physical components in one row.

        Args:
            row_index: Row index.
            component_ids_by_class: Sorted component IDs for each physical class.

        Returns:
            Run ends and values as uint32 arrays. Selected cells have value 1.
        """
        mask_spans_by_class = []
        for physical_class, component_ids in component_ids_by_class.items():
            if not len(component_ids):
                continue
            component_runs = self.physical_component_grid(physical_class).row(row_index)
            selected_runs = component_runs[
                selected(component_runs[:, 2], component_ids)
            ]
            if len(selected_runs):
                mask_spans_by_class.append(
                    np.column_stack(
                        (
                            selected_runs[:, :2],
                            np.ones(len(selected_runs), dtype=np.uint32),
                        )
                    )
                )
        if not mask_spans_by_class:
            return complete_row(self.grid.width, ())
        mask_spans = np.concatenate(mask_spans_by_class)
        return complete_row(
            self.grid.width, mask_spans[np.argsort(mask_spans[:, 0], kind="stable")]
        )

    def polygon_coverage_runs_for_row(
        self, row_index: int
    ) -> tuple[np.ndarray, np.ndarray]:
        """Read one row of coverage from the union of the scope polygons.

        Draw and cache a batch of rows when the requested row is in a new batch.

        Args:
            row_index: Zero-based row index.

        Returns:
            Two uint32 arrays of exclusive end columns and mask values. The
            runs span the full map width. Value 1 marks a covered cell.
        """
        mask_row = self._polygon_mask_for_row(row_index)
        if mask_row is None:
            return complete_row(self.grid.width, ())
        return self._polygon_mask_row_to_runs(mask_row)

    def _polygon_mask_for_row(self, row_index: int) -> np.ndarray | None:
        """Read one covered row from the current batch of polygon rows.

        Args:
            row_index: Global row number.

        Returns:
            A bool array covering the polygon's column window, including cells
            across the longitude seam. None means this row is outside the polygon's
            bounds. The array is a view of the saved batch.
        """
        if self.polygon_bounds is None:
            return None
        first_column, end_column, polygon_first_row, polygon_end_row = (
            self.polygon_bounds
        )
        if not polygon_first_row <= row_index < polygon_end_row:
            return None
        batch_first_row = polygon_first_row + (row_index - polygon_first_row) // 64 * 64
        batch_end_row = min(batch_first_row + 64, polygon_end_row)
        # Reuse the drawing until a reader requests a row in a different batch.
        if (
            self._polygon_mask_batch is None
            or self._polygon_mask_batch[0] != batch_first_row
        ):
            self._polygon_mask_batch = (
                batch_first_row,
                self.polygon_rasterizer.rasterize(
                    (first_column, end_column, batch_first_row, batch_end_row)
                )[1],
            )
        return self._polygon_mask_batch[1][row_index - batch_first_row]

    @cached_property
    def polygon_rasterizer(self) -> PolygonRasterizer:
        """Prepare the scope polygon for drawing its rows as needed.

        Returns:
            Rasterizer for the full scope polygon or a batch of its rows.
        """
        assert self._scope_geometry is not None
        return PolygonRasterizer(self._scope_geometry, self.grid)

    def _polygon_mask_row_to_runs(
        self, mask_values: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Convert a row within the polygon bounds to full-width runs.

        Args:
            mask_values: Bool values in the polygon's window, which may wrap.

        Returns:
            Run ends and values as uint32 arrays, with zero beyond the mask.
        """
        assert self.polygon_bounds is not None
        first_column, end_column = self.polygon_bounds[:2]
        return complete_row(
            self.grid.width,
            column_spans(mask_values, first_column, end_column, self.grid.width),
        )

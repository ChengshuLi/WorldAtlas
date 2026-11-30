"""Choose reproducible land colors that distinguish neighboring entities."""

import heapq
from collections.abc import Iterable, MutableSequence
from functools import cache

import numpy as np
from numba import njit
from numba.typed.typedlist import List as NumbaList
from scipy.spatial import cKDTree  # pyright: ignore[reportAttributeAccessIssue]

type RGB = tuple[int, int, int]

_MIN_NEARBY_CONTRAST_FRACTION = 0.85

# Ottosson's conversion uses these matrices to go from linear sRGB to LMS,
# then from the cube roots of the LMS channels to OKLab.
# https://bottosson.github.io/posts/oklab/#converting-from-linear-srgb-to-oklab
_LINEAR_RGB_TO_LMS = np.array(
    [
        [0.4122214708, 0.5363325363, 0.0514459929],
        [0.2119034982, 0.6806995451, 0.1073969566],
        [0.0883024619, 0.2817188376, 0.6299787005],
    ]
)
_CUBE_ROOT_LMS_TO_OKLAB = np.array(
    [
        [0.2104542553, 0.7936177850, -0.0040720468],
        [1.9779984951, -2.4285922050, 0.4505937099],
        [0.0259040371, 0.7827717662, -0.8086757660],
    ]
)


def rgb_to_oklab(colors: Iterable[RGB]) -> np.ndarray:
    """Convert sRGB colors to OKLab so distances approximate visual differences.

    Args:
        colors: sRGB triples with integer channels from 0 to 255.

    Returns:
        Float array of shape (number of colors, 3), in L, a, b order.
    """
    normalized_rgb = np.array(list(colors), dtype=np.float64) / 255
    # Decode sRGB to values proportional to light before converting to OKLab.
    # https://www.w3.org/TR/css-color-4/#color-conversion-code
    linear_rgb = np.where(
        normalized_rgb <= 0.04045,
        normalized_rgb / 12.92,
        ((normalized_rgb + 0.055) / 1.055) ** 2.4,
    )
    return np.cbrt(linear_rgb @ _LINEAR_RGB_TO_LMS.T) @ _CUBE_ROOT_LMS_TO_OKLAB.T


@cache
def sample_muted_land_colors() -> tuple[tuple[RGB, ...], np.ndarray]:
    """Generate and cache muted land colors at regular intervals in OKLCH.

    Returns:
        A pair containing sorted, unique 8-bit sRGB triples and a float array
        with one (L, a, b) row per triple, in the same order.
    """
    lightness_samples = np.linspace(0.56, 0.80, num=7)
    chroma_samples = np.linspace(0.10, 0.14, num=5)
    hue_step_degrees = 5
    hue_samples_radians = np.deg2rad(np.arange(0, 360, hue_step_degrees))
    lightness, chroma, hue = np.meshgrid(
        lightness_samples, chroma_samples, hue_samples_radians
    )
    sampled_oklab = np.column_stack(
        (
            lightness.ravel(),
            (chroma * np.cos(hue)).ravel(),
            (chroma * np.sin(hue)).ravel(),
        )
    )
    cube_root_lms = sampled_oklab @ np.linalg.inv(_CUBE_ROOT_LMS_TO_OKLAB).T
    linear_rgb = cube_root_lms**3 @ np.linalg.inv(_LINEAR_RGB_TO_LMS).T
    # Drop samples that sRGB cannot display. Clipping a channel can shift the hue.
    linear_rgb = linear_rgb[np.all((0 <= linear_rgb) & (linear_rgb <= 1), axis=1)]
    # Apply the inverse sRGB curve to get the RGB values the viewer displays.
    normalized_rgb = np.where(
        linear_rgb <= 0.0031308,
        12.92 * linear_rgb,
        1.055 * linear_rgb ** (1 / 2.4) - 0.055,
    )
    colors = tuple(
        sorted(
            {
                (int(red), int(green), int(blue))
                for red, green, blue in np.rint(normalized_rgb * 255)
            }
        )
    )
    # Compare the actual rounded colors that the viewer will display.
    return colors, rgb_to_oklab(colors)


class LandColorPicker:
    """Choose colors for one map view and track the land colors it uses."""

    def __init__(self, reserved_colors: set[RGB]) -> None:
        """Prepare the candidate colors for a fresh view.

        Args:
            reserved_colors: Exact RGBs for water and unassigned land.
        """
        self._candidate_colors, self._candidate_oklab_coordinates = (
            sample_muted_land_colors()
        )
        self._candidate_index_by_rgb = {
            color: index for index, color in enumerate(self._candidate_colors)
        }
        self._unreserved_candidates = np.array(
            [color not in reserved_colors for color in self._candidate_colors],
            dtype=bool,
        )
        self._used_land_colors: set[RGB] = set()
        self._closest_view_distance = np.full(len(self._candidate_colors), np.inf)
        self._distance_row_by_oklab: dict[tuple[float, float, float], int] = {}
        # Store the arrays in a Numba list so the compiled loop can read them
        # directly on each color choice.
        self._candidate_distance_rows: MutableSequence[np.ndarray] = NumbaList()

    def _nearby_color_distances(self, neighbor_colors: set[RGB]) -> np.ndarray:
        """Measure each candidate's distance to its closest neighbor color.

        Args:
            neighbor_colors: A nonempty set of nearby sRGB triples.

        Returns:
            One float64 OKLab distance for each candidate, in palette order.
        """
        distance_row_indices = []
        for lightness, axis_a, axis_b in rgb_to_oklab(sorted(neighbor_colors)).tolist():
            # The RGB conversion can round the same color differently in
            # different-sized batches. Cache the exact coordinates SciPy sees.
            coordinate = (lightness, axis_a, axis_b)
            row_index = self._distance_row_by_oklab.get(coordinate)
            if row_index is None:
                row_index = len(self._candidate_distance_rows)
                distance_row, _ = cKDTree([coordinate]).query(
                    self._candidate_oklab_coordinates
                )
                self._candidate_distance_rows.append(distance_row)
                self._distance_row_by_oklab[coordinate] = row_index
            distance_row_indices.append(row_index)
        return _minimum_color_distances(
            self._candidate_distance_rows,
            np.asarray(distance_row_indices, dtype=np.intp),
        )

    def choose_muted_land_color(self, neighbor_colors: set[RGB]) -> RGB:
        """Pick a land color and record it for future choices in this view.

        Args:
            neighbor_colors: Colors of nearby assigned land and any nearby water.

        Returns:
            An 8-bit sRGB triple. For each candidate, nearby contrast is its
            OKLab distance to the closest nearby color. Keep candidates with
            at least 85% of the best nearby contrast. Among those, maximize the
            distance to the closest land color used anywhere in this view.
            Break ties by nearby contrast, then by ascending RGB order.

        Raises:
            ValueError: Every candidate color is already used nearby or reserved.
        """
        eligible_candidates = self._unreserved_candidates.copy()
        for color in neighbor_colors:
            if (index := self._candidate_index_by_rgb.get(color)) is not None:
                eligible_candidates[index] = False
        if not eligible_candidates.any():
            raise ValueError("ran out of distinct muted land colors")

        if neighbor_colors:
            nearby_distances = self._nearby_color_distances(neighbor_colors)
            best_nearby_distance = nearby_distances[eligible_candidates].max()
            eligible_candidates &= (
                nearby_distances >= _MIN_NEARBY_CONTRAST_FRACTION * best_nearby_distance
            )
        else:
            # With no nearby comparison, every eligible color has the same score.
            nearby_distances = np.full(len(self._candidate_colors), np.inf)

        best_view_distance = self._closest_view_distance[eligible_candidates].max()
        view_distance_finalists = eligible_candidates & (
            self._closest_view_distance == best_view_distance
        )
        # Among finalists, take the strongest nearby contrast. Keep the full array
        # so argmax returns the original index and picks the first RGB on a tie.
        winning_index = int(
            np.where(view_distance_finalists, nearby_distances, -np.inf).argmax()
        )
        chosen_color = self._candidate_colors[winning_index]
        if chosen_color not in self._used_land_colors:
            self._used_land_colors.add(chosen_color)
            # Update each candidate's closest distance using the one new color.
            distance_to_new_color = np.linalg.norm(
                self._candidate_oklab_coordinates
                - self._candidate_oklab_coordinates[winning_index],
                axis=1,
            )
            np.minimum(
                self._closest_view_distance,
                distance_to_new_color,
                out=self._closest_view_distance,
            )
        return chosen_color


@njit(cache=True)
def _minimum_color_distances(
    distance_rows: MutableSequence[np.ndarray], neighbor_row_indices: np.ndarray
) -> np.ndarray:
    """Find each candidate's shortest cached distance to the supplied colors.

    Args:
        distance_rows: One float64 array per cached OKLab color. Each array
            lists its distances to all the palette candidates in palette order.
        neighbor_row_indices: Nonempty array of row indices for nearby colors.

    Returns:
        A float64 array with one distance per palette candidate. For rows
        [0.2, 0.4] and [0.3, 0.1], return [0.2, 0.1].
    """
    # Copy the first row so updating the minimum leaves the cache intact.
    closest = distance_rows[neighbor_row_indices[0]].copy()
    for row_index in neighbor_row_indices[1:]:
        distances = distance_rows[row_index]
        for candidate_index in range(len(closest)):
            closest[candidate_index] = min(
                closest[candidate_index], distances[candidate_index]
            )
    return closest


def assign_land_colors(
    land_neighbors_by_entity: dict[int, set[int]],
    land_near_water: set[int],
    fill_colors: tuple[RGB, RGB],
) -> dict[int, RGB]:
    """Choose land colors for every displayed entity at one level.

    Args:
        land_neighbors_by_entity: Every entity with land cells at this level,
            mapped to the IDs of its nearby land entities.
            For example, {10: {20}, 20: {10}, 30: set()} means 10 and 20 are
            neighbors, and 30 has no land neighbors.
        land_near_water: IDs of land entities that compare against water blue.
        fill_colors: Two 8-bit sRGB triples in (water, unassigned land) order.

    Returns:
        A dictionary mapping each land entity ID to its 8-bit sRGB triple.

    Raises:
        ValueError: A land entity has no available generated color.
    """
    water_color, unassigned_land_color = fill_colors
    land_colors: dict[int, RGB] = {}
    nearby_colors_by_entity = {
        entity_id: {water_color} if entity_id in land_near_water else set()
        for entity_id in land_neighbors_by_entity
    }
    # The heap takes the smallest tuple first. Negative counts put entities
    # with more distinct nearby colors first, then those with more land
    # neighbors. Entity ID breaks any remaining tie.
    color_queue = [
        (-len(nearby_colors), -len(land_neighbors_by_entity[entity_id]), entity_id)
        for entity_id, nearby_colors in nearby_colors_by_entity.items()
    ]
    heapq.heapify(color_queue)
    picker = LandColorPicker({water_color, unassigned_land_color})
    while color_queue:
        _, _, entity_id = heapq.heappop(color_queue)
        # An updated priority comes out first. Skip the older entry once colored.
        if entity_id in land_colors:
            continue
        color = picker.choose_muted_land_color(nearby_colors_by_entity[entity_id])
        land_colors[entity_id] = color
        for neighbor_id in land_neighbors_by_entity[entity_id]:
            if (
                neighbor_id not in land_colors
                and color not in nearby_colors_by_entity[neighbor_id]
            ):
                nearby_colors_by_entity[neighbor_id].add(color)
                heapq.heappush(
                    color_queue,
                    (
                        -len(nearby_colors_by_entity[neighbor_id]),
                        -len(land_neighbors_by_entity[neighbor_id]),
                        neighbor_id,
                    ),
                )
    return land_colors

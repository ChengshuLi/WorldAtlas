"""Project short coastal bands onto the eligible water in each map row."""

import math
from collections.abc import Iterator
from itertools import batched
from typing import NamedTuple

import numpy as np
from numba import njit
from numba.extending import register_jitable

from worldatlas.geodesy.wgs84 import MIN_RADIUS, earth_centered_points
from worldatlas.map_build.core.distances import DISTANCE_BOUND_ROUNDING_METRES
from worldatlas.map_build.division.scope import Scope
from worldatlas.map_build.division.shores import OwnedShoreRuns
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.water.shore_distance import assign_points_to_nearest_shore

_WORD = 64
_FULL = np.uint64(0xFFFFFFFFFFFFFFFF)


class _Spans(NamedTuple):
    """Shore runs by row with dense indices into the participating owner IDs."""

    offsets: np.ndarray
    starts: np.ndarray
    ends: np.ndarray
    owners: np.ndarray


@njit(cache=True)
def _join_gaps(runs: _Spans) -> _Spans:
    """Merge same-owner spans separated by at most one word.

    Returns:
        Runs to project only where each side reaches at least half a word.
    """
    starts = np.empty_like(runs.starts)
    ends = np.empty_like(runs.ends)
    owners = np.empty_like(runs.owners)
    offsets = np.zeros_like(runs.offsets)
    n = 0
    for row in range(len(offsets) - 1):
        for j in range(runs.offsets[row], runs.offsets[row + 1]):
            owner = runs.owners[j]
            if (
                n > offsets[row]
                and owner == owners[n - 1]
                and runs.starts[j] <= ends[n - 1] + _WORD
            ):
                ends[n - 1] = runs.ends[j]
            else:
                starts[n] = runs.starts[j]
                ends[n] = runs.ends[j]
                owners[n] = owner
                n += 1
        offsets[row + 1] = n
    return _Spans(offsets, starts[:n].copy(), ends[:n].copy(), owners[:n].copy())


@register_jitable(inline="always")
def _fill(words: np.ndarray, start: int, end: int) -> None:
    """Set the bits for a nonempty span of columns, excluding end."""
    first = start // _WORD
    last = (end - 1) // _WORD
    left = _FULL << np.uint64(start % _WORD)
    right = _FULL >> np.uint64(_WORD - 1 - (end - 1) % _WORD)
    if first == last:
        words[first] |= left & right
    else:
        words[first] |= left
        words[last] |= right
        for index in range(first + 1, last):
            words[index] = _FULL


@register_jitable
def _wrap(words: np.ndarray, width: int, start: int, end: int) -> None:
    """Mark a span, wrapping any overflow at the date line."""
    if end - start >= width:
        _fill(words, 0, width)
        return
    # The usual case stays within a row. Only the end spans can wrap.
    if start >= 0 and end <= width:
        _fill(words, start, end)
        return
    left = start % width
    stop = left + (end - start)
    _fill(words, left, min(stop, width))
    if stop > width:
        _fill(words, 0, stop - width)


@register_jitable
def _columns(distance: float, separation2: float, scale: float, step: float) -> int:
    """Find the longitude gap at a fixed straight-line distance.

    For longitude gap a, the squared chord is the squared distance at
    equal longitude plus four times both radii times sin(a/2) squared.

    Returns:
        Maximum gap in columns for the given chord length in metres, or
        -1 if the latitudes alone exceed that distance.
    """
    if distance < 0 or distance**2 < separation2:
        return -1
    return math.floor(
        2 * math.asin(math.sqrt(min(1.0, (distance**2 - separation2) / scale))) / step
    )


@register_jitable
def _project(
    bits: np.ndarray, width: int, runs: _Spans, source: int, inner: int, outer: int
) -> None:
    """Expand shore runs by the possible reach on each side.

    Record the fringe between the guaranteed and possible limits separately.
    Leave it to the exact search even when only one owner could reach it.
    """
    for i in range(runs.offsets[source], runs.offsets[source + 1]):
        start = int(runs.starts[i])
        end = int(runs.ends[i])
        _wrap(bits[runs.owners[i]], width, start - outer, end + outer)
        if inner < outer:
            if inner < 0:
                _wrap(bits[-1], width, start - outer, end + outer)
            else:
                _wrap(bits[-1], width, start - outer, start - inner)
                _wrap(bits[-1], width, end + inner, end + outer)


@register_jitable
def _encode(
    bits: np.ndarray, owners: np.ndarray, width: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Encode a row, keeping each unresolved cell in its own run.

    Returns:
        End columns, owner IDs and run indices needing exact comparisons.
    """
    stops = np.empty(width, np.uint32)
    codes = np.empty(width, np.uint32)
    pending = np.empty(width, np.int32)
    count = unresolved = previous = 0
    for word in range(bits.shape[1]):
        eligible = bits[-2, word]
        occupied = np.uint64(0)
        owner = 0
        for i in range(len(owners)):
            hits = bits[i, word] & eligible
            if hits:
                owner = -1 if occupied else np.int64(owners[i])
                occupied |= hits
        uncertain = bits[-1, word] & eligible
        # Most words are empty or entirely within one owner's band.
        start = word * _WORD
        if not occupied or (occupied == _FULL and owner > 0 and not uncertain):
            if previous != owner and start:
                stops[count] = start
                codes[count] = max(previous, 0)
                count += 1
            previous = owner
            continue
        for x in range(start, min(width, start + _WORD)):
            bit = np.uint64(1) << np.uint64(x % _WORD)
            code = 0
            if uncertain & bit:
                code = -1
            elif occupied & bit and owner > 0:
                code = owner
            elif occupied & bit:
                for i in range(len(owners)):
                    if bits[i, word] & bit:
                        if code:
                            code = -1
                            break
                        code = np.int64(owners[i])
            if code != previous or code < 0:
                if x:
                    stops[count] = x
                    codes[count] = max(previous, 0)
                    count += 1
                if code < 0:
                    pending[unresolved] = count
                    unresolved += 1
                previous = code
    stops[count] = width
    codes[count] = max(previous, 0)
    return (
        stops[: count + 1].copy(),
        codes[: count + 1].copy(),
        pending[:unresolved].copy(),
    )


@njit(cache=True, nogil=True)
def _batch(
    width: int,
    step: float,
    band: float,
    polar: np.ndarray,
    owners: np.ndarray,
    runs: _Spans,
    joined: _Spans,
    shore_start: int,
    first: int,
    offsets: np.ndarray,
    ends: np.ndarray,
    allowed: np.ndarray,
) -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Project one batch using distances in metres and a grid step in radians.

    Each owner has a separate mask. The final two masks hold eligible
    cells and cells whose distance may fall on either side of the cutoff.
    At zero longitude, the first and third Earth-centred coordinates
    give a latitude circle's radius and height above the equator.

    Returns:
        Encoded rows with unresolved owner indices for the exact point search.
    """
    # The chord never exceeds the surface distance. For the reverse bound,
    # the geodesic bends no faster than a circle of minimum curvature radius.
    # Widen the uncertain fringe for coordinate and distance rounding.
    low = (
        2
        * MIN_RADIUS
        * math.sin((band - DISTANCE_BOUND_ROUNDING_METRES) / (2 * MIN_RADIUS))
    )
    high = band + DISTANCE_BOUND_ROUNDING_METRES
    reach = math.floor(high / (step * MIN_RADIUS))
    bits = np.empty((len(owners) + 2, (width + _WORD - 1) // _WORD), np.uint64)
    output = []
    for k in range(len(offsets) - 1):
        bits.fill(0)
        y = first + k
        left = 0
        for j in range(offsets[k], offsets[k + 1]):
            right = int(ends[j])
            if allowed[j]:
                _fill(bits[-2], left, right)
            left = right
        for u in range(
            max(shore_start, y - reach),
            min(shore_start + len(runs.offsets) - 1, y + reach + 1),
        ):
            separation2 = (polar[y, 0] - polar[u, 0]) ** 2 + (
                polar[y, 2] - polar[u, 2]
            ) ** 2
            scale = 4 * polar[y, 0] * polar[u, 0]
            outer = _columns(high, separation2, scale, step)
            if outer >= 0:
                inner = _columns(low, separation2, scale, step)
                _project(
                    bits,
                    width,
                    joined if inner >= _WORD // 2 else runs,
                    u - shore_start,
                    inner,
                    outer,
                )
        output.append(_encode(bits, owners, width))
    return output


def coastal_rows(
    scope: Scope, shores: OwnedShoreRuns, band: float
) -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
    """Find the unique reachable owner or compare competing shores on WGS84.

    Args:
        scope: Eligible water cells.
        shores: All participating shore runs in map order.
        band: Maximum coastal distance in metres.

    Yields:
        Global row, exclusive end columns and owner IDs in column order.
    """
    grid = scope.grid
    owners = np.asarray(shores.shore_owner_entity_ids, dtype=np.uint32)
    runs = _Spans(
        shores.row_index.offsets.astype(np.int64),
        shores.starts,
        shores.ends,
        np.searchsorted(owners, shores.owner_entity_ids_by_run).astype(np.int32),
    )
    joined = _join_gaps(runs)
    polar = earth_centered_points(
        grid.latitude(np.arange(grid.height)), np.zeros(grid.height)
    )
    for rows in batched(scope.assignment_row_range, 256):
        check_cancelled()
        ends, codes = zip(
            *(scope.eligible_cell_runs_for_row(y) for y in rows), strict=True
        )
        offsets = np.cumsum([0, *map(len, ends)])
        result = _batch(
            grid.width,
            math.radians(grid.step),
            band,
            polar,
            owners,
            runs,
            joined,
            shores.row_index.first_row,
            rows[0],
            offsets,
            np.concatenate(ends),
            np.concatenate(codes),
        )
        lengths = [len(k) for _, _, k in result]
        if sum(lengths):
            y = np.repeat(rows, lengths)
            x = np.concatenate([stops[k] for stops, _, k in result]) - 1
            exact = assign_points_to_nearest_shore(
                np.asarray(grid.latitude(y)),
                np.asarray(grid.longitude(x)),
                shores.indexes,
                band=band,
            )
            offset = 0
            for _, values, k in result:
                values[k] = exact[offset : offset + len(k)]
                offset += len(k)
        for row, (stops, values, _) in zip(rows, result, strict=True):
            if values.any():
                yield row, stops, values

"""Generate nearest_water shore selections from a completed parent division."""

import argparse
import json
from pathlib import Path

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.division.water_gaps import GAP_ARCHIVE, shore_selection
from worldatlas.map_build.inputs.selection_types import LandShoreOverride
from worldatlas.shared.files import read_json, verify_pins


def selections(parent: Path, rule: str, numbers: list[int]) -> list[LandShoreOverride]:
    """Translate this pass's gap numbers to persistent shore choices.

    Args:
        parent: Completed division/parent-N folder.
        rule: ID of the final nearest_water rule.
        numbers: Gap numbers to add, keeping existing choices.

    Returns:
        Complete land_shore_overrides field for the next pass.

    Raises:
        ValueError: The rule cannot choose shores for a requested gap.
    """
    receipt = read_json(parent / "result.json")
    group = receipt["groups"].get("nearest-water")
    if not group or rule not in group["claims"]:
        raise ValueError(f"{rule} is not a nearest_water rule in this pass")
    claim = group["claims"][rule]
    verify_pins(claim["outputs"])
    directory = Path(claim["directory"])
    gap_archive = directory / GAP_ARCHIVE
    if not any(Path(pin["path"]) == gap_archive for pin in claim["outputs"]):
        raise ValueError(f"{rule} has no marine gaps to override")
    with np.load(gap_archive) as data:
        if not data["has_shores"]:
            raise ValueError(f"{rule} has no eligible reference shores")
        width = int(data["width"])
        grid = Grid(width, int(data["height"]), 360 / width)
        spans = data["spans"]
        available = set(data["contacts"][:, 0])
        chosen = sorted(set(numbers).union(map(int, data["overrides"])))
    result = []
    with open_grid(directory, grid) as layer:
        for number in chosen:
            if number not in available or not all(
                layer.crop(int(y), int(first), int(end)).all()
                for y, first, end, _ in spans[spans[:, 3] == number]
            ):
                raise ValueError(f"{rule} cannot override gap {number} in this pass")
            result.append(shore_selection(grid, spans, number))
    return result


def main() -> None:
    """Print the rule field for a worker's next recipe."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parent", type=Path)
    parser.add_argument("rule")
    parser.add_argument("gaps", nargs="+", type=int)
    args = parser.parse_args()
    print(
        json.dumps(
            {"land_shore_overrides": selections(args.parent, args.rule, args.gaps)},
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

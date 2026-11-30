"""Define the land and water codes stored in physical row-run grids."""

LAND_CELL_CODE = 17
WATER_CELL_CODE = 1

PHYSICAL_CODE_BY_CLASS = {"land": LAND_CELL_CODE, "water": WATER_CELL_CODE}
PHYSICAL_CLASS_BY_CODE = {
    code: physical_class for physical_class, code in PHYSICAL_CODE_BY_CLASS.items()
}

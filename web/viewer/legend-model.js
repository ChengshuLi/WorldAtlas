// Project canonical map codes onto the selected level without changing the grid.
export function makeModeDisplay(mode, config) {
  const {
    legend,
    entity_ids_in_map_code_order: ownerIdsInMapCodeOrder,
    unbuilt_cells: unbuiltCells,
  } = mode;
  if (ownerIdsInMapCodeOrder.length !== config.categories.length)
    throw Error("Map legend does not match the map categories");

  const groups = new Map(sortedLegend(legend).map((item) => [
    item.id, { ...item, color: item.color ?? config.water_rgb, codes: [] },
  ]));
  const categoriesByCode = new Map();
  const palette = new Map();
  config.categories.forEach(({ id, physical_class }, index) => {
    const ownerId = ownerIdsInMapCodeOrder[index];
    const group = groups.get(ownerId);
    if (ownerId !== null && !group) throw Error("Map legend is missing an entity");
    group?.codes.push(id);
    categoriesByCode.set(id, { ownerId, name: group?.name ?? "Unbuilt at this level", physical_class });
    palette.set(id, physical_class === "water" ? config.water_rgb
      : group?.color ?? config.unbuilt_land_rgb);
  });
  return { groups, categoriesByCode, palette, unbuiltCells };
}

export function sortedLegend(entries) {
  return [...entries].sort((a, b) => a.name.localeCompare(b.name, "en"));
}

// Only the selection gets an outline. Hover also brightens the pointed-at group.
export function selectionCodes(groups, selected, hovered) {
  const outlineCodes = new Set();
  for (const id of selected)
    for (const code of groups.get(id).codes) outlineCodes.add(code);
  const activeCodes = hovered === null || selected.has(hovered)
    ? outlineCodes
    : new Set([...outlineCodes, ...groups.get(hovered).codes]);
  return { activeCodes, outlineCodes };
}

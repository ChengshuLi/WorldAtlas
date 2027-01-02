"""Compile the six geographic operations and their relational input contracts."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple, NotRequired, cast

from pydantic import TypeAdapter, ValidationError
from shapely.geometry import mapping
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import GeoJSONGeometry, GeoJSONLineString, Point
from worldatlas.geodesy.longitude import line_envelope
from worldatlas.map_build.inputs.selection_types import (
    EligibleClass,
    GeographicEntity,
    GeographicRule,
    GeographicSelection,
    RuleFeature,
    RuleFeatureRole,
    RuleOperation,
    RuleSettings,
    RuleTarget,
    RuleUnit,
)


class CompiledFeature[Shape: GeoJSONGeometry = GeoJSONGeometry](TypedDict):
    """Identify a geometry used by a compiled rule."""

    id: str
    geometry: Shape


type CompiledPointFeature = CompiledFeature[Point[list[float]]]


class CompiledFeatures(TypedDict, total=False):
    """Group validated features by role, with point geometry for point roles.

    Compilation turns each scope_envelope link into a scope_area polygon.
    """

    boundary_line: list[CompiledFeature]
    scope_area: list[CompiledFeature]
    scope_component: list[CompiledPointFeature]
    scope_landmass: list[CompiledPointFeature]
    reference_component: list[CompiledPointFeature]
    reference_landmass: list[CompiledPointFeature]
    connected_to: list[CompiledPointFeature]


class CompiledTarget(TypedDict):
    """Name the target child and the point that labels its face, if required."""

    entity_id: int
    point: Point[list[float]] | None


class CompiledRule(RuleSettings):
    """Keep the rule inputs used for assignment and reuse checks."""

    features: CompiledFeatures
    targets: list[CompiledTarget]


def uses_landmass_cut(rule: CompiledRule) -> bool:
    """Check whether the rule cuts landmass polygons before assigning cells.

    Args:
        rule: Compiled rule with its scope selectors.

    Returns:
        True for a land division with a component or landmass scope point.
        The unit determines how to assign the pieces after the cut.
    """
    return (
        rule["operation"] == "divide_area"
        and rule["physical_class"] == "land"
        and (
            "scope_component" in rule["features"]
            or "scope_landmass" in rule["features"]
        )
    )


class DivisionChild(TypedDict):
    """Record the child ID and the physical cells it may own."""

    id: int
    physical_class: EligibleClass


class DivisionReuseInputs(TypedDict):
    """Record the inputs that every rule group in a division shares."""

    parent_id: int
    grid: dict[str, int | float]
    children: list[DivisionChild]
    land_owner_order: list[int]
    physical: dict[str, str]
    membership: dict[str, str] | None


class ParentDivisionDefinition(DivisionReuseInputs):
    """Record all inputs needed to reuse a finished parent division."""

    rules_sha256: str
    water_fill_before_shores: NotRequired[Literal[True]]


@dataclass(frozen=True)
class CompiledDivision:
    """The child entities and prepared rules for one parent."""

    children_by_id: dict[int, GeographicEntity]
    rules: list[CompiledRule]


RULE_SETTINGS_ADAPTER: TypeAdapter[RuleSettings] = TypeAdapter(RuleSettings)
GEOMETRY_ADAPTER = TypeAdapter(GeoJSONGeometry[list[float]])
ROLE_TYPES: dict[RuleFeatureRole, frozenset[str]] = {
    "boundary_line": frozenset(("LineString", "MultiLineString")),
    "scope_envelope": frozenset(("LineString",)),
    "scope_area": frozenset(("Polygon", "MultiPolygon")),
    "scope_component": frozenset(("Point",)),
    "scope_landmass": frozenset(("Point",)),
    "reference_component": frozenset(("Point",)),
    "reference_landmass": frozenset(("Point",)),
    "connected_to": frozenset(("Point",)),
}


# Either kind of shore reference satisfies the same link requirement.
# Keep the original role for evaluating the rule.
type CountRole = RuleFeatureRole | Literal["reference"]
COUNT_ROLES: dict[RuleFeatureRole, CountRole] = {
    "reference_component": "reference",
    "reference_landmass": "reference",
}


class LinkCount(NamedTuple):
    """Give the allowed range of link counts and the wording for an error."""

    minimum: int
    maximum: int | None
    description: str


NO_LINKS = LinkCount(0, 0, "zero")
ONE_LINK = LinkCount(1, 1, "exactly one")
AT_LEAST_ONE_LINK = LinkCount(1, None, "at least one")


@dataclass(frozen=True)
class OperationRequirements:
    """Specify a rule's links, target label points, and fixed settings.

    A label point tells a boundary split which child gets the piece containing
    that point. Other operations forbid label points.
    """

    target_count: LinkCount
    feature_counts: dict[CountRole, LinkCount]
    target_label_points: Literal["required", "forbidden"] = "forbidden"
    required_physical_class: EligibleClass | None = None
    required_unit: RuleUnit | None = None
    coastal_band_presence: Literal["required", "forbidden"] = "forbidden"


# Feature roles omitted from an operation can have any number of links.
OPERATION_REQUIREMENTS: dict[RuleOperation, OperationRequirements] = {
    "assign_area": OperationRequirements(
        target_count=ONE_LINK,
        feature_counts={"boundary_line": NO_LINKS, "reference": NO_LINKS},
    ),
    "divide_area": OperationRequirements(
        target_count=AT_LEAST_ONE_LINK,
        feature_counts={
            "boundary_line": AT_LEAST_ONE_LINK,
            "reference": NO_LINKS,
        },
        target_label_points="required",
    ),
    "nearest_land": OperationRequirements(
        target_count=NO_LINKS,
        feature_counts={
            "boundary_line": NO_LINKS,
            "reference": AT_LEAST_ONE_LINK,
        },
        required_physical_class="land",
        required_unit="component",
    ),
    "nearest_coastal_water": OperationRequirements(
        target_count=NO_LINKS,
        feature_counts={"boundary_line": NO_LINKS, "reference": NO_LINKS},
        required_physical_class="water",
        required_unit="cell",
        coastal_band_presence="required",
    ),
    "nearest_basin_water": OperationRequirements(
        target_count=NO_LINKS,
        feature_counts={
            "boundary_line": NO_LINKS,
            "reference": NO_LINKS,
            "scope_area": ONE_LINK,
            "scope_component": NO_LINKS,
        },
        required_physical_class="water",
        required_unit="cell",
    ),
    "nearest_water": OperationRequirements(
        target_count=NO_LINKS,
        feature_counts={"boundary_line": NO_LINKS, "reference": NO_LINKS},
        required_physical_class="water",
        required_unit="cell",
    ),
}


def _require_link_count(
    count: int, required: LinkCount, role: str, rule_description: str
) -> None:
    """Check the number of links for a role or target.

    Args:
        count: Number of linked records present.
        required: Minimum, optional maximum, and description of the allowed count.
        role: Feature role or "target".
        rule_description: Rule ID and operation for the error message.

    Raises:
        ValueError: The link count falls outside the allowed range.
    """
    if count < required.minimum or (
        required.maximum is not None and count > required.maximum
    ):
        raise ValueError(
            f"{rule_description}: {role} link count must be {required.description}, "
            f"found {count}"
        )


def _validate_operation_requirements(
    rule: RuleSettings,
    features: Mapping[RuleFeatureRole, list[CompiledFeature]],
    targets: Sequence[CompiledTarget],
) -> None:
    """Check the selected operation's allowed links, targets, class and unit.

    Args:
        rule: Validated rule settings, including the operation name.
        features: Linked geometries grouped by their roles.
        targets: Direct children linked to the rule, with any label points.

    Raises:
        ValueError: The rule fails one of its operation's requirements.
    """
    operation = rule["operation"]
    requirements = OPERATION_REQUIREMENTS[operation]
    rule_description = f"rule {rule['id']} ({operation})"
    if "marine_only" in rule and rule["physical_class"] != "water":
        raise ValueError(f"{rule_description}: marine_only requires a water rule")
    if "land_shore_overrides" in rule and operation != "nearest_water":
        raise ValueError(
            f"{rule_description}: only nearest_water accepts land_shore_overrides"
        )
    if "scope_landmass" in features and rule["physical_class"] != "land":
        raise ValueError(f"{rule_description}: landmass scopes require a land rule")
    for role, required in requirements.feature_counts.items():
        count = sum(
            len(links)
            for key, links in features.items()
            if COUNT_ROLES.get(key, key) == role
        )
        _require_link_count(count, required, role, rule_description)
    _require_link_count(
        len(targets), requirements.target_count, "target", rule_description
    )
    label_points_required = requirements.target_label_points == "required"
    if any(
        (target["point"] is not None) != label_points_required for target in targets
    ):
        raise ValueError(
            f"{rule_description}: target label points are {requirements.target_label_points}"
        )

    required_class = requirements.required_physical_class
    if required_class is not None and rule["physical_class"] != required_class:
        raise ValueError(f"{rule_description} requires physical_class={required_class}")
    required_unit = requirements.required_unit
    if required_unit is not None and rule["unit"] != required_unit:
        raise ValueError(f"{rule_description} requires unit={required_unit}")
    band_required = requirements.coastal_band_presence == "required"
    if ("coastal_band_metres" in rule) != band_required:
        raise ValueError(
            f"{rule_description}: coastal_band_metres is {requirements.coastal_band_presence}"
        )


def _physical_classes_overlap(first: EligibleClass, second: EligibleClass) -> bool:
    """Check whether two classes can include the same land or water cells.

    Args:
        first: One of "land", "water", or "mixed".
        second: The class to compare with it.

    Returns:
        True when the classes match or either class is "mixed".
    """
    return first == second or "mixed" in (first, second)


class RuleIndex:
    """Index a frozen selection once before compiling each parent division."""

    def __init__(self, geography: GeographicSelection) -> None:
        """Group child entities and rules by parent and links by rule ID.

        Args:
            geography: Frozen entities, rules, source features and links.

        Raises:
            ValueError: An entity, feature or rule ID appears twice.
        """
        self.entities = {entity["id"]: entity for entity in geography["entities"]}
        self.features = {feature["id"]: feature for feature in geography["features"]}
        rules = {rule["id"]: rule for rule in geography["rules"]}
        if (
            len(self.entities) != len(geography["entities"])
            or len(self.features) != len(geography["features"])
            or len(rules) != len(geography["rules"])
        ):
            raise ValueError("duplicate entity, feature or rule identity")
        self.children: defaultdict[int, dict[int, GeographicEntity]] = defaultdict(dict)
        self.rules: defaultdict[int, dict[str, GeographicRule]] = defaultdict(dict)
        self.links: defaultdict[str, list[RuleFeature]] = defaultdict(list)
        self.targets: defaultdict[str, list[RuleTarget]] = defaultdict(list)
        for entity in self.entities.values():
            parent = entity["parent_id"]
            if parent is not None:
                self.children[parent][entity["id"]] = entity
        for rule in rules.values():
            self.rules[rule["parent_id"]][rule["id"]] = rule
        for link in geography["rule_features"]:
            self.links[link["rule_id"]].append(link)
        for target in geography["rule_targets"]:
            self.targets[target["rule_id"]].append(target)

    def compile_divisions(
        self, requested_parents: Iterable[int] | None = None
    ) -> dict[int, CompiledDivision]:
        """Compile the requested divisions and the ancestors that define their cells.

        Args:
            requested_parents: Entity IDs to divide. None compiles every parent
                with rules in the saved selection.

        Returns:
            Parent ID mapped to its children and compiled rules. Ancestors come
            before descendants, with parents at the same depth ordered by ID.

        Raises:
            ValueError: A selected division or its hierarchy is invalid.
        """
        return {
            parent_id: self.compile(parent_id)
            for parent_id in self._selected_parent_ids(requested_parents)
        }

    def _selected_parent_ids(
        self, requested_parents: Iterable[int] | None
    ) -> list[int]:
        """Find the parents with rules needed for the requested divisions.

        Args:
            requested_parents: Entity IDs to divide, or None for all saved divisions.

        Returns:
            Entity IDs ordered by depth, then by ID.

        Raises:
            ValueError: An entity or its rules are missing, or its ancestry has a cycle.
        """
        available = self.rules.keys()
        chosen = available if requested_parents is None else set(requested_parents)
        if chosen - available:
            raise ValueError("requested parent has no selected subdivision rules")
        selected = set()
        for ident in chosen:
            while ident is not None:
                if ident not in self.entities:
                    raise ValueError("geographic hierarchy has a missing ancestor")
                if ident in selected:
                    break
                selected.add(ident)
                ident = self.entities[ident]["parent_id"]
        if selected - available:
            raise ValueError("a required ancestor has no selected subdivision rules")

        def depth(ident: int | None) -> int:
            """Count the entities from the given ID up to the root.

            Args:
                ident: Starting entity ID, or None above the root.

            Returns:
                Number of entities on the path, including the starting entity.

            Raises:
                ValueError: The path visits the same entity twice.
            """
            seen = set()
            while ident is not None:
                if ident in seen:
                    raise ValueError("geographic hierarchy contains a cycle")
                seen.add(ident)
                ident = self.entities[ident]["parent_id"]
            return len(seen)

        return sorted(selected, key=lambda ident: (depth(ident), ident))

    def compile(self, parent_id: int) -> CompiledDivision:
        """Resolve and validate the rules for one geographic parent.

        Args:
            parent_id: Entity ID to divide.

        Returns:
            Child entities keyed by ID, and compiled rules in rule-ID order.
            Each rule has its source features and target label points attached.

        Raises:
            ValueError: A required record is missing, duplicated or invalid.
        """
        entities, features = self.entities, self.features
        if parent_id not in entities:
            raise ValueError(f"missing geographic parent {parent_id}")
        children = self.children.get(parent_id)
        parent_rules = self.rules.get(parent_id)
        if not children or not parent_rules:
            raise ValueError(
                f"parent {parent_id}: a division needs child entities and rules"
            )

        compiled_rules: list[CompiledRule] = []
        parent_class = entities[parent_id]["physical_class"]
        for rule_id, saved_rule in sorted(parent_rules.items()):
            try:
                rule = RULE_SETTINGS_ADAPTER.validate_python(
                    saved_rule, strict=True, extra="ignore"
                )
            except ValidationError as error:
                raise ValueError(f"invalid operation settings for {rule_id}") from error

            # A feature can serve several roles in one rule. Reject a repeat
            # only when it names the same feature and the same role.
            compiled_features: dict[RuleFeatureRole, list[CompiledFeature]] = {}
            seen_links = set()
            for link in self.links.get(rule_id, ()):
                role, feature_id = link["role"], link["feature_id"]
                key = (role, feature_id)
                if (
                    key in seen_links
                    or role not in ROLE_TYPES
                    or feature_id not in features
                ):
                    raise ValueError(
                        f"rule {rule_id!r}: duplicate or unresolved rule feature link "
                        f"for role {role!r} and feature {feature_id!r}"
                    )
                seen_links.add(key)
                geometry = features[feature_id]["geometry"]
                if geometry["type"] not in ROLE_TYPES[role]:
                    raise ValueError(
                        f"rule {rule_id!r} has invalid {role} geometry: "
                        f"feature {feature_id!r} is {geometry['type']}"
                    )
                compiled_features.setdefault(role, []).append(
                    {"id": feature_id, "geometry": geometry}
                )

            # Resolve envelopes after reading all links so their order is immaterial.
            for line in compiled_features.pop("scope_envelope", []):
                if ("boundary_line", line["id"]) not in seen_links:
                    raise ValueError(
                        f"rule {rule_id!r}: scope_envelope {line['id']!r} "
                        "must also be a boundary_line on this rule"
                    )
                points = cast(GeoJSONLineString, line["geometry"])["coordinates"]
                envelope = line_envelope(points)
                geometry = GEOMETRY_ADAPTER.validate_python(mapping(envelope))
                compiled_features.setdefault("scope_area", []).append(
                    {"id": line["id"], "geometry": geometry}
                )

            # Resolve any attached point to geometry so the rule can use it
            # directly when assigning a piece to this child.
            compiled_targets: list[CompiledTarget] = []
            seen_labels: set[str] = set()
            for target in self.targets.get(rule_id, ()):
                child_id = target["entity_id"]
                if child_id not in children:
                    raise ValueError(
                        f"rule {rule_id!r}: target {child_id} is not a direct child of {parent_id}"
                    )
                label_id = target["label_point_id"]
                point = None
                if label_id is not None:
                    if label_id in seen_labels:
                        raise ValueError(
                            f"rule {rule_id!r}: duplicate label point {label_id!r}"
                        )
                    seen_labels.add(label_id)
                    feature = features.get(label_id)
                    if feature is None or feature["geometry"]["type"] != "Point":
                        raise ValueError(
                            f"rule {rule_id!r}: target {child_id}'s label {label_id!r} "
                            "must reference a Point"
                        )
                    point = feature["geometry"]
                compiled_targets.append({"entity_id": child_id, "point": point})

            _validate_operation_requirements(rule, compiled_features, compiled_targets)
            rule_class = rule["physical_class"]
            if not _physical_classes_overlap(rule_class, parent_class):
                raise ValueError(
                    f"rule {rule_id!r}: physical class {rule_class!r} is incompatible "
                    f"with its parent {parent_id} ({parent_class})"
                )
            for target in compiled_targets:
                child_id = target["entity_id"]
                child_class = children[child_id]["physical_class"]
                if not _physical_classes_overlap(rule_class, child_class):
                    raise ValueError(
                        f"rule {rule_id!r}: physical class {rule_class!r} is incompatible "
                        f"with its target {child_id} ({child_class})"
                    )
            # The geometry check above guarantees Point for the point roles.
            compiled_rules.append(
                CompiledRule(
                    **rule,
                    features=cast(CompiledFeatures, compiled_features),
                    targets=compiled_targets,
                )
            )
        return CompiledDivision(children_by_id=children, rules=compiled_rules)

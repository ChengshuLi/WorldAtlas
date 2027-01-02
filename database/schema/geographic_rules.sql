-- Geographic algorithms reference imported geometry and direct-child targets.
CREATE FUNCTION atlas.valid_geographic_operation_settings(
  operation_name text, kind text, unit_name text, coastal_band_metres double precision
) RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT EXISTS (
    SELECT FROM atlas.geographic_operation_requirements(operation_name) AS r
    WHERE (r.required_physical_class IS NULL OR r.required_physical_class=kind)
      AND (r.required_unit IS NULL OR r.required_unit=unit_name)
      AND r.coastal_band_required = (coastal_band_metres IS NOT NULL)
  );
$$;

CREATE FUNCTION atlas.valid_land_shore_overrides(items jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT CASE WHEN jsonb_typeof(items) = 'array' THEN NOT EXISTS (
    SELECT FROM jsonb_array_elements(items) AS a(item)
    WHERE CASE WHEN jsonb_typeof(item) = 'object' THEN
      item - ARRAY['longitude','latitude','footprint_sha256'] = '{}'::jsonb
      AND jsonb_typeof(item->'longitude') = 'number'
      AND jsonb_typeof(item->'latitude') = 'number'
      AND item->'longitude' >= '-180'::jsonb AND item->'longitude' < '180'::jsonb
      AND item->'latitude' > '-90'::jsonb AND item->'latitude' < '90'::jsonb
      AND jsonb_typeof(item->'footprint_sha256') = 'string'
      AND item->>'footprint_sha256' ~ '^[0-9a-f]{64}$'
    END IS NOT TRUE
  ) ELSE false END;
$$;

CREATE TABLE atlas.geographic_rules (
    id text PRIMARY KEY CHECK (atlas.nonblank(id)),
    parent_id bigint NOT NULL REFERENCES atlas.geographic_entities(id),
    operation text NOT NULL,
    physical_class text NOT NULL CHECK (physical_class IN ('land','water','mixed')),
    unit text NOT NULL CHECK (unit IN ('cell','component')),
    unassigned_only boolean NOT NULL DEFAULT false,
    rationale text NOT NULL CHECK (atlas.nonblank(rationale)),
    coastal_band_metres double precision CHECK (
      coastal_band_metres >= 0 AND coastal_band_metres < 'Infinity'::double precision),
    marine_only boolean CHECK (marine_only IS NULL OR physical_class='water'),
    land_shore_overrides jsonb CHECK (land_shore_overrides IS NULL OR
      (operation='nearest_water' AND atlas.valid_land_shore_overrides(land_shore_overrides))),
    CONSTRAINT geographic_rule_operation_settings CHECK (
      atlas.valid_geographic_operation_settings(operation,physical_class,unit,coastal_band_metres))
);
CREATE TABLE atlas.geographic_rule_features (
    rule_id text NOT NULL REFERENCES atlas.geographic_rules(id) ON DELETE CASCADE,
    feature_id text NOT NULL REFERENCES atlas.source_features(id),
    role text NOT NULL,
    CONSTRAINT geographic_rule_feature_role CHECK (
      atlas.geographic_feature_role_geometry_types(role) IS NOT NULL),
    PRIMARY KEY (rule_id, feature_id, role)
);
CREATE TABLE atlas.geographic_rule_targets (
    id text PRIMARY KEY CHECK (atlas.nonblank(id)),
    rule_id text NOT NULL REFERENCES atlas.geographic_rules(id) ON DELETE CASCADE,
    entity_id bigint NOT NULL REFERENCES atlas.geographic_entities(id),
    label_point_id text REFERENCES atlas.source_features(id),
    CONSTRAINT geographic_rule_targets_unique_label
      UNIQUE (rule_id, label_point_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE atlas.geographic_rule_sources (
    rule_id text NOT NULL REFERENCES atlas.geographic_rules(id) ON DELETE CASCADE,
    source_id text NOT NULL REFERENCES atlas.source_assets(id),
    citation_section text NOT NULL CHECK (atlas.nonblank(citation_section)),
    interpretation text NOT NULL CHECK (atlas.nonblank(interpretation)),
    PRIMARY KEY (rule_id, source_id)
);

CREATE FUNCTION atlas.validate_geographic_rule(ident text) RETURNS void LANGUAGE plpgsql AS $$
DECLARE r atlas.geographic_rules%ROWTYPE; requirements record; targets bigint;
BEGIN
  -- Serialize validation without blocking foreign-key references to this rule.
  SELECT * INTO r FROM atlas.geographic_rules WHERE id=ident FOR NO KEY UPDATE;
  IF NOT FOUND THEN RETURN; END IF;
  IF EXISTS (
    SELECT FROM atlas.geographic_rule_features l JOIN atlas.source_features f ON f.id=l.feature_id
    WHERE l.rule_id=r.id
      AND NOT (f.geometry->>'type' = ANY (atlas.geographic_feature_role_geometry_types(l.role)))
  ) THEN RAISE EXCEPTION 'invalid feature geometry for rule %', r.id; END IF;
  IF r.physical_class<>'land' AND EXISTS (
    SELECT FROM atlas.geographic_rule_features WHERE rule_id=r.id AND role='scope_landmass'
  ) THEN RAISE EXCEPTION 'landmass scope requires a land rule %', r.id; END IF;
  IF EXISTS (
    SELECT FROM atlas.geographic_operation_feature_limits(r.operation) AS limits
    LEFT JOIN (
      SELECT atlas.geographic_feature_count_role(role) AS role, count(*) AS link_count
      FROM atlas.geographic_rule_features WHERE rule_id=r.id GROUP BY 1
    ) AS actual USING (role)
    WHERE NOT (COALESCE(actual.link_count,0) <@ limits.allowed_count)
  ) THEN
    RAISE EXCEPTION 'invalid feature role counts for rule %', r.id;
  END IF;
  IF EXISTS (
    SELECT feature_id FROM atlas.geographic_rule_features WHERE rule_id=r.id AND role='scope_envelope'
    EXCEPT
    SELECT feature_id FROM atlas.geographic_rule_features WHERE rule_id=r.id AND role='boundary_line'
  ) THEN RAISE EXCEPTION 'scope_envelope requires the same boundary_line on rule %', r.id; END IF;
  SELECT * INTO STRICT requirements FROM atlas.geographic_operation_requirements(r.operation);
  SELECT count(*) INTO targets FROM atlas.geographic_rule_targets WHERE rule_id=r.id;
  IF NOT (targets <@ requirements.target_count) THEN
    RAISE EXCEPTION 'invalid target count for rule %', r.id;
  END IF;
  IF EXISTS (
    SELECT FROM atlas.geographic_rule_targets t JOIN atlas.geographic_entities e ON e.id=t.entity_id
    LEFT JOIN atlas.source_features p ON p.id=t.label_point_id
    WHERE t.rule_id=r.id AND (
      e.parent_id IS DISTINCT FROM r.parent_id
      OR (r.physical_class<>'mixed' AND e.physical_class<>'mixed' AND e.physical_class<>r.physical_class)
      OR (requirements.label_points_required AND p.geometry->>'type' IS DISTINCT FROM 'Point')
      OR (NOT requirements.label_points_required AND t.label_point_id IS NOT NULL))
  ) THEN RAISE EXCEPTION 'invalid child target or label point for rule %', r.id; END IF;
  IF EXISTS (SELECT FROM atlas.geographic_entities p WHERE p.id=r.parent_id
             AND r.physical_class<>'mixed' AND p.physical_class<>'mixed' AND p.physical_class<>r.physical_class) THEN
    RAISE EXCEPTION 'rule % has an incompatible parent physical class', r.id;
  END IF;
END $$;

CREATE FUNCTION atlas.check_geographic_rule_links() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ident text;
BEGIN
  IF TG_TABLE_NAME='geographic_rules' THEN
    PERFORM atlas.validate_geographic_rule(NEW.id);
  ELSIF TG_TABLE_NAME IN ('geographic_rule_features','geographic_rule_targets') THEN
    PERFORM atlas.validate_geographic_rule(NEW.rule_id);
    IF OLD.rule_id IS DISTINCT FROM NEW.rule_id THEN
      PERFORM atlas.validate_geographic_rule(OLD.rule_id);
    END IF;
  ELSIF TG_TABLE_NAME='source_features' THEN
    FOR ident IN
      SELECT rule_id FROM atlas.geographic_rule_features WHERE feature_id=NEW.id
      UNION SELECT rule_id FROM atlas.geographic_rule_targets WHERE label_point_id=NEW.id
    LOOP PERFORM atlas.validate_geographic_rule(ident); END LOOP;
  ELSE
    FOR ident IN
      SELECT id FROM atlas.geographic_rules WHERE parent_id=NEW.id
      UNION SELECT rule_id FROM atlas.geographic_rule_targets WHERE entity_id=NEW.id
    LOOP PERFORM atlas.validate_geographic_rule(ident); END LOOP;
  END IF;
  RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER geographic_rule_check AFTER INSERT OR UPDATE OF id,parent_id,operation,physical_class
ON atlas.geographic_rules DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION atlas.check_geographic_rule_links();
CREATE CONSTRAINT TRIGGER geographic_rule_feature_check AFTER INSERT OR UPDATE OR DELETE
ON atlas.geographic_rule_features DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION atlas.check_geographic_rule_links();
CREATE CONSTRAINT TRIGGER geographic_rule_target_check AFTER INSERT OR UPDATE OR DELETE
ON atlas.geographic_rule_targets DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION atlas.check_geographic_rule_links();
CREATE CONSTRAINT TRIGGER geographic_rule_geometry_check AFTER UPDATE OF geometry
ON atlas.source_features DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
WHEN ((OLD.geometry->>'type') IS DISTINCT FROM (NEW.geometry->>'type'))
EXECUTE FUNCTION atlas.check_geographic_rule_links();
CREATE CONSTRAINT TRIGGER geographic_rule_entity_check AFTER UPDATE OF parent_id,physical_class
ON atlas.geographic_entities DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION atlas.check_geographic_rule_links();

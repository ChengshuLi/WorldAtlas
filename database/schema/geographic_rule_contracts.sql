-- Generated from ROLE_TYPES and OPERATION_REQUIREMENTS in map_build.division.contracts.
CREATE FUNCTION atlas.geographic_feature_role_geometry_types(role_name text)
RETURNS text[] LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT CASE role_name
    WHEN 'boundary_line' THEN ARRAY['LineString', 'MultiLineString']
    WHEN 'connected_to' THEN ARRAY['Point']
    WHEN 'distance_reference' THEN ARRAY['Point']
    WHEN 'landmass_reference' THEN ARRAY['Point']
    WHEN 'scope_area' THEN ARRAY['MultiPolygon', 'Polygon']
    WHEN 'scope_component' THEN ARRAY['Point']
    WHEN 'scope_landmass' THEN ARRAY['Point']
  END;
$$;

CREATE FUNCTION atlas.geographic_feature_count_role(role_name text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT CASE role_name
    WHEN 'landmass_reference' THEN 'distance_reference'
    WHEN 'scope_landmass' THEN 'scope_component'
    ELSE role_name
  END;
$$;

CREATE FUNCTION atlas.geographic_operation_requirements(operation_name text)
RETURNS TABLE (
  required_physical_class text, required_unit text,
  target_count int8range, label_points_required boolean, coastal_band_required boolean
) LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT r.required_physical_class, r.required_unit, r.target_count,
         r.label_points_required, r.coastal_band_required
  FROM (VALUES
    ('assign_area', NULL, NULL, int8range(1, 1, '[]'), false, false),
    ('divide_area', NULL, NULL, int8range(1, NULL, '[]'), true, false),
    ('nearest_basin_water', 'water', 'cell', int8range(0, 0, '[]'), false, false),
    ('nearest_coastal_water', 'water', 'cell', int8range(0, 0, '[]'), false, true),
    ('nearest_land', 'land', 'component', int8range(0, 0, '[]'), false, false),
    ('nearest_water', 'water', 'cell', int8range(0, 0, '[]'), false, false)
  ) AS r(operation, required_physical_class, required_unit, target_count,
         label_points_required, coastal_band_required)
  WHERE r.operation = operation_name;
$$;

CREATE FUNCTION atlas.geographic_operation_feature_limits(operation_name text)
RETURNS TABLE (role text, allowed_count int8range)
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT f.role, f.allowed_count
  FROM (VALUES
    ('assign_area', 'boundary_line', int8range(0, 0, '[]')),
    ('assign_area', 'distance_reference', int8range(0, 0, '[]')),
    ('divide_area', 'boundary_line', int8range(1, NULL, '[]')),
    ('divide_area', 'distance_reference', int8range(0, 0, '[]')),
    ('nearest_basin_water', 'boundary_line', int8range(0, 0, '[]')),
    ('nearest_basin_water', 'distance_reference', int8range(0, 0, '[]')),
    ('nearest_basin_water', 'scope_area', int8range(1, 1, '[]')),
    ('nearest_basin_water', 'scope_component', int8range(0, 0, '[]')),
    ('nearest_coastal_water', 'boundary_line', int8range(0, 0, '[]')),
    ('nearest_coastal_water', 'distance_reference', int8range(0, 0, '[]')),
    ('nearest_land', 'boundary_line', int8range(0, 0, '[]')),
    ('nearest_land', 'distance_reference', int8range(1, NULL, '[]')),
    ('nearest_water', 'boundary_line', int8range(0, 0, '[]')),
    ('nearest_water', 'distance_reference', int8range(0, 0, '[]'))
  ) AS f(operation, role, allowed_count)
  WHERE f.operation = operation_name;
$$;

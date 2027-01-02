-- Each operation requires precise relational geometry and child-target inputs.
BEGIN;
INSERT INTO atlas.source_datasets VALUES ('test/files', 'Test files', 'https://example.org');
INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,license_uri,attribution,dataset_id,filename,sha256,size_bytes)
VALUES ('raw','Test','Test','test:raw','Test','test:license','Test','test/files','raw',repeat('a',64),1);
INSERT INTO atlas.construction_records(id,method,arguments,basis) VALUES
 ('context','interpreted_geometry','{"source_ids":["raw"],"selections":[{"feature_id":"point","geometry":{"type":"Point","coordinates":[1,1]}}]}','Selected context');
INSERT INTO atlas.source_features VALUES
 ('point','{"type":"Point","coordinates":[1,1]}','context'),
 ('other-line','{"type":"LineString","coordinates":[[0,0],[1,1]]}','context'),
 ('line','{"type":"LineString","coordinates":[[0,0],[2,2]]}','context'),
 ('area','{"type":"Polygon","coordinates":[[[0,0],[2,0],[2,2],[0,0]]]}','context');
INSERT INTO atlas.geographic_levels VALUES ('world',NULL),('continent','world');
INSERT INTO atlas.geographic_entities(id,name,level_id,parent_id,physical_class)
VALUES (0,'World','world',NULL,'mixed'),(2,'Asia','continent',0,'mixed'),(3,'Europe','continent',0,'mixed');
INSERT INTO atlas.geographic_rules VALUES
 ('divide',0,'divide_area','land','cell',false,'Selected physical boundary',NULL),
 ('group',0,'assign_area','land','component',false,'Whole island group',NULL),
 ('remaining',0,'nearest_land','land','component',true,'Nearest mainland shores',NULL),
 ('basin',0,'nearest_basin_water','water','cell',false,'Nearest bordering shores',NULL),
 ('coastal',0,'nearest_coastal_water','water','cell',false,'Shared coastal distance',22224),
 ('water',0,'nearest_water','water','cell',true,'Complete remaining water',NULL);
INSERT INTO atlas.geographic_rule_features VALUES
 ('divide','line','boundary_line'),('divide','line','scope_envelope'),('divide','point','scope_component'),
 ('group','area','scope_area'),('remaining','point','reference_component'),('basin','area','scope_area');
INSERT INTO atlas.geographic_rule_features VALUES
 ('group','point','connected_to'),('water','point','connected_to');
INSERT INTO atlas.geographic_rule_targets VALUES ('divide-asia','divide',2,'point'),('group-asia','group',2,NULL);
INSERT INTO atlas.geographic_rule_sources VALUES ('group','raw','Section 1','Geographic affiliation');
SET CONSTRAINTS ALL IMMEDIATE;
SET CONSTRAINTS ALL DEFERRED;
-- Both kinds of land point can select the same division. A landmass
-- reference alone satisfies the nearest-land shore requirement.
INSERT INTO atlas.geographic_rule_features VALUES ('divide','point','scope_landmass');
UPDATE atlas.geographic_rule_features SET role='reference_landmass'
WHERE rule_id='remaining' AND role='reference_component';
SET CONSTRAINTS ALL IMMEDIATE;
SET CONSTRAINTS ALL DEFERRED;
-- References of both kinds can coexist on one nearest-land rule.
INSERT INTO atlas.geographic_rule_features VALUES ('remaining','point','reference_component');
SET CONSTRAINTS ALL IMMEDIATE;
SET CONSTRAINTS ALL DEFERRED;
-- A mixed query filter may feed a water-only owner. Actual emitted cells are
-- checked against that owner's physical class during claim consolidation.
INSERT INTO atlas.geographic_entities(id,name,level_id,parent_id,physical_class)
VALUES (7,'Water child','continent',0,'water');
INSERT INTO atlas.geographic_rules VALUES
 ('mixed-filter',0,'assign_area','mixed','cell',false,'Query both physical classes');
INSERT INTO atlas.geographic_rule_targets VALUES ('water-target','mixed-filter',7,NULL);
SET CONSTRAINTS ALL IMMEDIATE;
SET CONSTRAINTS ALL DEFERRED;
UPDATE atlas.geographic_rules SET marine_only=true WHERE id='basin';
UPDATE atlas.geographic_rules SET land_shore_overrides=jsonb_build_array(
  jsonb_build_object('longitude',-179.5,'latitude',20,'footprint_sha256',repeat('a',64)))
WHERE id='water';
DO $$
BEGIN
 IF atlas.valid_land_shore_overrides('{}') OR atlas.valid_land_shore_overrides('[{}]')
    OR atlas.valid_land_shore_overrides('[null]')
    OR atlas.valid_land_shore_overrides('[{"latitude":12,"longitude":0,"footprint_sha256":"bad"}]') THEN
  RAISE EXCEPTION 'accepted an invalid gap selection';
 END IF;
 BEGIN
  UPDATE atlas.geographic_rules
  SET land_shore_overrides=jsonb_set(land_shore_overrides,'{0,extra}','true')
  WHERE id='water';
  RAISE EXCEPTION 'accepted an unexpected shore override field';
 EXCEPTION WHEN check_violation THEN NULL;
 END;
 BEGIN
  UPDATE atlas.geographic_rules SET marine_only=true WHERE id='group';
  RAISE EXCEPTION 'accepted marine eligibility on land';
 EXCEPTION WHEN check_violation THEN NULL;
 END;
 BEGIN
  UPDATE atlas.geographic_rules SET land_shore_overrides='[]' WHERE id='coastal';
  RAISE EXCEPTION 'accepted shore overrides before nearest water';
 EXCEPTION WHEN check_violation THEN NULL;
 END;
END $$;
DO $$ DECLARE feature text; invalid_settings record; invalid_band double precision;
BEGIN
 BEGIN
  INSERT INTO atlas.geographic_rule_features VALUES ('divide','other-line','scope_envelope');
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'accepted an envelope from an unrelated line';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'scope_envelope requires the same boundary_line%' THEN RAISE; END IF;
 END;
 BEGIN
  DELETE FROM atlas.geographic_rule_features WHERE rule_id='remaining';
  INSERT INTO atlas.geographic_rule_features VALUES ('remaining','point','scope_component');
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'nearest land accepted a scope without a reference';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid feature role counts%' THEN RAISE; END IF;
 END;
 BEGIN
  INSERT INTO atlas.geographic_rule_features VALUES ('water','point','scope_landmass');
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'a water rule accepted a landmass scope';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'landmass scope requires a land rule%' THEN RAISE; END IF;
 END;
 BEGIN
  INSERT INTO atlas.geographic_rule_features VALUES ('group','point','reference_landmass');
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'an area rule accepted a landmass reference';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid feature role counts%' THEN RAISE; END IF;
 END;
 FOR invalid_settings IN
  SELECT * FROM (VALUES
   ('unknown','water','cell'),
   ('nearest_land','water','component'),
   ('nearest_basin_water','water','component'),
   ('nearest_coastal_water','water','cell')
  ) AS settings(operation,physical_class,unit)
 LOOP
  BEGIN
   UPDATE atlas.geographic_rules
   SET operation=invalid_settings.operation,physical_class=invalid_settings.physical_class,
       unit=invalid_settings.unit
   WHERE id='group';
   RAISE EXCEPTION 'invalid operation settings were accepted: %', invalid_settings;
  EXCEPTION WHEN check_violation THEN NULL; END;
 END LOOP;
 FOREACH invalid_band IN ARRAY ARRAY[-1::double precision,'Infinity'::double precision,'NaN'::double precision] LOOP
  BEGIN
   UPDATE atlas.geographic_rules SET coastal_band_metres=invalid_band WHERE id='coastal';
   RAISE EXCEPTION 'an invalid coastal cutoff was accepted: %', invalid_band;
  EXCEPTION WHEN check_violation THEN NULL; END;
 END LOOP;
 BEGIN
  UPDATE atlas.geographic_rules SET coastal_band_metres=22224 WHERE id='group';
  RAISE EXCEPTION 'a coastal cutoff was accepted on an area rule';
 EXCEPTION WHEN check_violation THEN NULL; END;
 BEGIN
  INSERT INTO atlas.geographic_rule_features VALUES ('group','point','unknown_role');
  RAISE EXCEPTION 'an unknown feature role was accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 FOREACH feature IN ARRAY ARRAY['line','area'] LOOP
  BEGIN
   INSERT INTO atlas.geographic_rule_features VALUES ('water',feature,'connected_to');
   SET CONSTRAINTS ALL IMMEDIATE;
   RAISE EXCEPTION 'a non-point feature was accepted as a connectivity reference';
  EXCEPTION WHEN raise_exception THEN
   IF SQLERRM NOT LIKE 'invalid feature geometry%' THEN RAISE; END IF;
  END;
 END LOOP;
 BEGIN
  INSERT INTO atlas.geographic_rule_targets VALUES ('divide-europe','divide',3,'point');
  SET CONSTRAINTS atlas.geographic_rule_targets_unique_label IMMEDIATE;
  RAISE EXCEPTION 'a divided-face label point was assigned twice';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 BEGIN
  DELETE FROM atlas.geographic_rule_features WHERE rule_id='divide' AND role='boundary_line';
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'a division without boundaries was accepted';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid feature role counts%' THEN RAISE; END IF;
 END;
 BEGIN
  UPDATE atlas.source_features SET geometry='{"type":"Point","coordinates":[1,1]}' WHERE id='area';
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'a scope-area feature changed into a point';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid feature geometry%' THEN RAISE; END IF;
 END;
 BEGIN
  UPDATE atlas.geographic_rule_targets SET label_point_id='line' WHERE rule_id='divide';
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'a line was accepted as a face label';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid child target or label point%' THEN RAISE; END IF;
 END;
 BEGIN
  UPDATE atlas.geographic_rule_targets SET entity_id=0 WHERE rule_id='group';
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'a parent was accepted as its own target';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid child target or label point%' THEN RAISE; END IF;
 END;
 BEGIN
  DELETE FROM atlas.geographic_rule_targets WHERE rule_id='group';
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'an area assignment without a target was accepted';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid target count%' THEN RAISE; END IF;
 END;
 BEGIN
  INSERT INTO atlas.geographic_rule_features VALUES ('coastal','point','reference_component');
  SET CONSTRAINTS ALL IMMEDIATE;
  RAISE EXCEPTION 'coastal reference override was accepted';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE 'invalid feature role counts%' THEN RAISE; END IF;
 END;
 UPDATE atlas.geographic_rules SET rationale='Clearer explanation' WHERE id='group';
 IF (SELECT citation_section FROM atlas.geographic_rule_sources WHERE rule_id='group')<>'Section 1' THEN
  RAISE EXCEPTION 'a rationale edit changed its citation'; END IF;
 DELETE FROM atlas.geographic_rules WHERE id='group';
 IF EXISTS (SELECT FROM atlas.geographic_rule_features WHERE rule_id='group')
    OR EXISTS (SELECT FROM atlas.geographic_rule_sources WHERE rule_id='group') THEN
  RAISE EXCEPTION 'deleted rule left orphaned links'; END IF;
 SET CONSTRAINTS ALL IMMEDIATE;
END $$;
ROLLBACK;

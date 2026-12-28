-- Imported geometry has one explicit format, even when written directly with SQL.
BEGIN;
INSERT INTO atlas.source_datasets VALUES ('test/files', 'Test files', 'https://example.org');
DO $$
DECLARE candidate jsonb;
BEGIN
 INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,license_uri,attribution,dataset_id,filename,sha256,size_bytes)
 VALUES ('__geometry_raw','Test','Test','test:raw','Test','test:license','Test','test/files','geometry',repeat('a',64),1);
 INSERT INTO atlas.construction_records(id,method,arguments,basis) VALUES ('__geometry_recipe','selected_vector_features',
 '{"source_id":"__geometry_raw","id_field":"id","selections":[{"feature_id":"__geometry","source_feature_id":"provider"}]}','Selected geometry');
 FOR candidate IN SELECT jsonb_array_elements('[
  {"type":"Point","coordinates":[-180,90]},
  {"type":"MultiPoint","coordinates":[[0,0],[1,1]]},
  {"type":"LineString","coordinates":[[0,0],[1,1]]},
  {"type":"MultiLineString","coordinates":[[[0,0],[1,1]],[[2,2],[3,3]]]},
  {"type":"Polygon","coordinates":[[[0,0],[3,0],[3,3],[0,0]],[[1,1],[2,1],[2,2],[1,1]]]},
  {"type":"MultiPolygon","coordinates":[[[[0,0],[1,0],[1,1],[0,0]]]]}
 ]'::jsonb) LOOP
  INSERT INTO atlas.source_features VALUES ('__geometry',candidate,'__geometry_recipe');
  DELETE FROM atlas.source_features WHERE id='__geometry';
 END LOOP;
 -- The same 64 digits are valid as a JSON string but invalid as a number.
 INSERT INTO atlas.source_features (id,geometry,construction_id,section_breaks)
 VALUES ('__geometry','{"type":"LineString","coordinates":[[0,0],[1,1],[2,2]]}',
  '__geometry_recipe',jsonb_build_object('after_edges',jsonb_build_array(1),
   'connector_m','{}'::jsonb,'sha256',repeat('1',64)));
 BEGIN
  UPDATE atlas.source_features
  SET section_breaks=jsonb_set(section_breaks,'{sha256}',repeat('1',64)::jsonb)
  WHERE id='__geometry';
  RAISE EXCEPTION 'numeric section fingerprint accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 BEGIN
  UPDATE atlas.source_features
  SET section_breaks=section_breaks || '{"extra":true}'::jsonb
  WHERE id='__geometry';
  RAISE EXCEPTION 'unexpected section break field accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 BEGIN
  UPDATE atlas.source_features
  SET geometry='{"type":"MultiLineString","coordinates":[[[0,0],[1,1]],[[1,1],[2,2]]]}'
  WHERE id='__geometry';
  RAISE EXCEPTION 'section breaks on multiple lines accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 DELETE FROM atlas.source_features WHERE id='__geometry';
 INSERT INTO atlas.source_features VALUES ('__geometry',
  '{"type":"Point","coordinates":[10,20]}','__geometry_recipe');
 FOR candidate IN SELECT jsonb_array_elements('[
  null, [], "point", {},
  {"type":"Point","coordinates":[0,0],"extra":true},
  {"type":"Point","coordinates":[true,0]},
  {"type":"Point","coordinates":["0",0]},
  {"type":"Point","coordinates":[0]},
  {"type":"Point","coordinates":[0,0,1]},
  {"type":"Point","coordinates":[[0,0]]},
  {"type":"Point","coordinates":[181,0]},
  {"type":"Point","coordinates":[0,-91]},
  {"type":"Point","coordinates":[1e309,0]},
  {"type":"Point"},
  {"coordinates":[0,0]},
  {"type":"MultiPoint","coordinates":[]},
  {"type":"LineString","coordinates":[[0,0]]},
  {"type":"MultiLineString","coordinates":[[]]},
  {"type":"Polygon","coordinates":[[[0,0],[1,0],[0,0]]]},
  {"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,1]]]},
  {"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]],[[1,1],[2,1],[2,2],[3,3]]]},
  {"type":"MultiPolygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]]},
  {"type":"GeometryCollection","coordinates":[]}
 ]'::jsonb) LOOP
  BEGIN
   UPDATE atlas.source_features SET geometry=candidate WHERE id='__geometry';
   RAISE EXCEPTION 'invalid geometry accepted: %',candidate;
  EXCEPTION WHEN check_violation THEN NULL; END;
 END LOOP;
 -- Nulls must be rejected independently of JSON-format checks.
 BEGIN
  UPDATE atlas.source_features SET geometry=NULL;
  RAISE EXCEPTION 'null geometry accepted';
 EXCEPTION WHEN not_null_violation THEN NULL; END;
 BEGIN
  UPDATE atlas.source_features SET construction_id=NULL;
  RAISE EXCEPTION 'null construction accepted';
 EXCEPTION WHEN not_null_violation THEN NULL; END;
 BEGIN
  UPDATE atlas.source_features SET construction_id='missing';
  RAISE EXCEPTION 'missing construction accepted';
 EXCEPTION WHEN foreign_key_violation THEN NULL; END;
END $$;
ROLLBACK;

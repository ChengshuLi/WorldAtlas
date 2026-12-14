-- Raw-file identity is fixed; source descriptions can be corrected.
BEGIN;
INSERT INTO atlas.source_datasets VALUES ('test/files', 'Test files', 'https://example.org');
DO $$
DECLARE field text;
BEGIN
 INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,
 license_uri,attribution,r2_bucket,r2_key,sha256,size_bytes)
 VALUES ('__source','Test','Provider','test:source','Terms','test:terms','Credit','worldatlas','sources/test/files/'||repeat('a',64)||'/file',repeat('a',64),1);
 -- Direct SQL writes follow the same rules as the registration command.
 BEGIN
  INSERT INTO atlas.source_datasets VALUES ('OSM/Way IDs','Wrong format','https://example.org');
  RAISE EXCEPTION 'malformed dataset ID accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 FOREACH field IN ARRAY ARRAY[
   'sources/test/files/'||repeat('b',64)||'/pass81-map.zip',
   'sources/test/files/'||repeat('b',64)||'/nested/map.zip',
   'sources/test/files/'||repeat('a',64)||'/wrong-digest.zip',
   'sources/test/files/'||repeat('b',64)||'/..'
 ] LOOP
  BEGIN
   INSERT INTO atlas.source_assets SELECT 'bad-key',title,provider,source_uri,license_name,
    license_uri,attribution,r2_bucket,field,repeat('b',64),size_bytes,created_at
   FROM atlas.source_assets WHERE id='__source';
   RAISE EXCEPTION 'malformed key accepted: %',field;
  EXCEPTION WHEN check_violation THEN NULL; END;
 END LOOP;
 BEGIN
  INSERT INTO atlas.source_assets SELECT 'second-name',title,provider,source_uri,license_name,
   license_uri,attribution,r2_bucket,r2_key||'.copy',sha256,size_bytes,created_at
  FROM atlas.source_assets WHERE id='__source';
  RAISE EXCEPTION 'same bytes accepted under a different key';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 FOREACH field IN ARRAY ARRAY['id','r2_bucket','r2_key','sha256','size_bytes','created_at'] LOOP
  BEGIN
   EXECUTE CASE field
    WHEN 'size_bytes' THEN 'UPDATE atlas.source_assets SET size_bytes=2'
    WHEN 'created_at' THEN 'UPDATE atlas.source_assets SET created_at=created_at + interval ''1 second'''
    WHEN 'sha256' THEN 'UPDATE atlas.source_assets SET sha256=repeat(''b'',64)'
    ELSE format('UPDATE atlas.source_assets SET %I=%I || ''-changed''',field,field)
   END || ' WHERE id=''__source''';
   RAISE EXCEPTION 'protected source field was changed: %',field;
  EXCEPTION WHEN raise_exception THEN
   IF SQLERRM<>'source identity and captured bytes are immutable; use a new source ID' THEN RAISE; END IF;
  END;
 END LOOP;
 UPDATE atlas.source_assets SET title='Corrected title',provider='Corrected provider',
 source_uri='test:corrected',license_name='Corrected terms',license_uri='test:terms-corrected',attribution='Corrected credit'
 WHERE id='__source';
 BEGIN
  INSERT INTO atlas.source_assets SELECT '__duplicate',title,provider,source_uri,license_name,
   license_uri,attribution,r2_bucket,r2_key,sha256,size_bytes,created_at FROM atlas.source_assets WHERE id='__source';
  RAISE EXCEPTION 'one R2 object was registered twice';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 BEGIN
  INSERT INTO atlas.source_assets SELECT '__invalid',title,provider,source_uri,license_name,
   license_uri,attribution,r2_bucket,'invalid','bad',size_bytes,created_at FROM atlas.source_assets WHERE id='__source';
  RAISE EXCEPTION 'malformed hash accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 INSERT INTO atlas.construction_records(id,method,arguments,basis) VALUES ('__feature_recipe','selected_vector_features',
 '{"source_id":"__source","id_field":"id","selections":[{"feature_id":"__feature","source_feature_id":"provider"}]}','Selected point');
 INSERT INTO atlas.source_features(id,geometry,construction_id)
 VALUES ('__feature','{"type":"Point","coordinates":[0,0]}','__feature_recipe');
 BEGIN
  DELETE FROM atlas.source_assets WHERE id='__source';
  RAISE EXCEPTION 'contributing raw source deleted';
 EXCEPTION WHEN foreign_key_violation THEN NULL; END;
END $$;
ROLLBACK;

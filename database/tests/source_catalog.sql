-- Raw-file identity is fixed; source descriptions can be corrected.
BEGIN;
INSERT INTO atlas.source_datasets VALUES ('test/files', 'Test files', 'https://example.org');
SET LOCAL ROLE worldatlas_catalog;
DO $$
BEGIN
 IF has_table_privilege('atlas.geographic_rules','SELECT,INSERT,UPDATE,DELETE')
    OR has_table_privilege('atlas.map_releases','SELECT,INSERT,UPDATE,DELETE') THEN
  RAISE EXCEPTION 'catalog login has geography or release access';
 END IF;
 INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,
  license_uri,attribution,dataset_id,filename,sha256,size_bytes)
 VALUES ('__source','Test','Provider','test:source','Terms','test:terms','Credit',
  'test/files','file',repeat('a',64),1);
 IF (SELECT r2_key FROM atlas.source_assets WHERE id='__source') IS DISTINCT FROM
    'sources/test/files/' || repeat('a',64) || '/file' THEN
  RAISE EXCEPTION 'unexpected generated key';
 END IF;
 IF has_table_privilege('atlas.source_datasets','INSERT,UPDATE,DELETE,TRUNCATE')
    OR has_table_privilege('atlas.source_assets','UPDATE,DELETE,TRUNCATE') THEN
  RAISE EXCEPTION 'catalog login can change registry or existing files';
 END IF;
END $$;
SET LOCAL ROLE worldatlas_worker;
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM atlas.source_datasets WHERE id='test/files') THEN
  RAISE EXCEPTION 'worker cannot find registered dataset';
 END IF;
 BEGIN
  INSERT INTO atlas.source_datasets VALUES ('other/files','Duplicate','https://example.org');
  RAISE EXCEPTION 'worker registered an alias';
 EXCEPTION WHEN insufficient_privilege THEN NULL; END;
 IF has_table_privilege('atlas.source_datasets','UPDATE,DELETE,TRUNCATE')
    OR has_table_privilege('atlas.source_assets','UPDATE,DELETE,TRUNCATE') THEN
  RAISE EXCEPTION 'worker can change registered data';
 END IF;
 BEGIN
  INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,
   license_uri,attribution,dataset_id,filename,sha256,size_bytes,r2_key)
  SELECT 'custom',title,provider,source_uri,license_name,license_uri,attribution,
   dataset_id,filename,repeat('b',64),size_bytes,'custom/path'
  FROM atlas.source_assets WHERE id='__source';
  RAISE EXCEPTION 'worker supplied an R2 key';
 EXCEPTION WHEN generated_always THEN NULL; END;
END $$;
RESET ROLE;

DO $$
DECLARE field text;
BEGIN
 BEGIN
  INSERT INTO atlas.source_datasets VALUES ('OSM/Way IDs','Wrong format','https://example.org');
  RAISE EXCEPTION 'malformed dataset ID accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 FOREACH field IN ARRAY ARRAY['pass81-map.zip','nested/map.zip','a' || chr(92) || 'b','.','..',' '] LOOP
  BEGIN
   INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,
    license_uri,attribution,dataset_id,filename,sha256,size_bytes)
   SELECT 'bad-name',title,provider,source_uri,license_name,license_uri,attribution,
    dataset_id,field,repeat('b',64),size_bytes FROM atlas.source_assets WHERE id='__source';
   RAISE EXCEPTION 'malformed filename accepted: %',field;
  EXCEPTION WHEN check_violation THEN NULL; END;
 END LOOP;
 BEGIN
  INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,
   license_uri,attribution,dataset_id,filename,sha256,size_bytes)
  SELECT 'second-name',title,provider,source_uri,license_name,license_uri,attribution,
   dataset_id,'copy',sha256,size_bytes FROM atlas.source_assets WHERE id='__source';
  RAISE EXCEPTION 'same bytes accepted under a different key';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 BEGIN
  INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,
   license_uri,attribution,dataset_id,filename,sha256,size_bytes)
  SELECT '__invalid',title,provider,source_uri,license_name,license_uri,attribution,
   dataset_id,filename,'bad',size_bytes FROM atlas.source_assets WHERE id='__source';
  RAISE EXCEPTION 'malformed hash accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 FOREACH field IN ARRAY ARRAY['id','r2_bucket','dataset_id','filename','sha256','size_bytes','created_at'] LOOP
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

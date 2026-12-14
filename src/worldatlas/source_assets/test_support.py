"""Insert catalog fixtures with the same dataset and key rules as real files."""

import hashlib


def insert_source(database, ident, filename, data, *, title="Test", digest=None):
    """Register a fixture and return its full R2 key for mocked reads."""
    digest = digest or hashlib.sha256(data).hexdigest()
    database.execute(
        "INSERT INTO atlas.source_datasets VALUES ('test/files','Test files',"
        "'https://example.org') ON CONFLICT (id) DO NOTHING"
    )
    return database.execute(
        "INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,"
        "license_uri,attribution,dataset_id,filename,sha256,size_bytes) "
        "VALUES (%s,%s,'Test','test:source','Test','test:license','Test',"
        "'test/files',%s,%s,%s) RETURNING r2_key",
        (ident, title, filename, digest, len(data)),
    ).fetchone()[0]

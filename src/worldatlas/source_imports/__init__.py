"""Construct editable geography from cataloged raw sources.

``run_import`` runs stored constructions. ``shared`` handles recipe contracts,
input acquisition, and feature writes. ``vector``, ``interpreted``, ``osm``,
``iho``, ``traces``, and ``boundaries`` own their construction methods.
``watersheds`` supplies calculated sections for boundary recipes.
"""

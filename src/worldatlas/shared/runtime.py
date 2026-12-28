"""Identify the libraries and projection data used by this process."""

import platform
from importlib.metadata import version
from pathlib import Path
from typing import TypedDict

import numpy
import pyproj
import scipy
import shapely
from osgeo import gdal, osr
from pyproj import datadir

from worldatlas.shared.files import FilePin, pin_file


class GeospatialRuntime(TypedDict):
    """Record the geographic dependencies shared by map builds and imports."""

    numpy: str
    scipy: str
    pyproj: str
    proj: str
    proj_database: FilePin
    gdal: str


def geospatial_runtime() -> GeospatialRuntime:
    """Read the current process's library versions and pin its PROJ database.

    Returns:
        Loaded library versions and the absolute path and checksum of proj.db.
    """
    return {
        "numpy": numpy.__version__,
        "scipy": scipy.__version__,
        "pyproj": pyproj.__version__,
        "proj": pyproj.proj_version_str,
        "proj_database": pin_file(Path(datadir.get_data_dir()) / "proj.db"),
        "gdal": gdal.VersionInfo("RELEASE_NAME"),
    }


class RuntimeVersions(TypedDict):
    """Identify the software and projection data used by imports and review."""

    python: str
    packages: dict[str, str]
    gdal: str
    pyproj_proj: str
    gdal_proj: str
    shapely_geos: str
    proj_database_sha256: str


def runtime_versions() -> RuntimeVersions:
    """Collect versions for import reports and review cache keys.

    Returns:
        Python and native library versions and a location-independent PROJ pin.
    """
    runtime = geospatial_runtime()
    return {
        "python": platform.python_version(),
        "packages": {
            "numpy": runtime["numpy"],
            "pyproj": runtime["pyproj"],
            "shapely": shapely.__version__,
            "scipy": runtime["scipy"],
            **{
                name: version(name)
                for name in ("numba", "llvmlite", "osmium", "boto3", "psycopg")
            },
        },
        "gdal": runtime["gdal"],
        "pyproj_proj": runtime["proj"],
        "gdal_proj": (
            f"{osr.GetPROJVersionMajor()}.{osr.GetPROJVersionMinor()}."
            f"{osr.GetPROJVersionMicro()}"
        ),
        "shapely_geos": shapely.geos_version_string,
        "proj_database_sha256": runtime["proj_database"]["sha256"],
    }

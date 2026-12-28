"""Identify the libraries and projection data used by this process."""

import sys
from importlib.metadata import version
from pathlib import Path
from typing import TypedDict

import numpy
import pyarrow
import pydantic
import pyproj
import scipy
import shapely
from osgeo import gdal, ogr, osr
from pyproj import datadir

from worldatlas.shared.files import FilePin, pin_file


class RuntimeIdentity(TypedDict):
    """Identify the Python process, its dependencies and projection data."""

    python: str
    executable: FilePin
    numpy: str
    scipy: str
    pyarrow: str
    numba: str
    llvmlite: str
    osmium: str
    boto3: str
    psycopg: str
    pydantic: str
    shapely: str
    shapely_geos: str
    gdal: str
    gdal_geos: str
    gdal_proj: str
    pyproj: str
    pyproj_proj: str
    proj_database: FilePin


def runtime_identity() -> RuntimeIdentity:
    """Capture the current environment for a build, boundary import or review.

    Returns:
        Library versions and file pins for Python and PyProj's PROJ database.
        GDAL can use different GEOS and PROJ versions from Shapely and PyProj.
    """
    return {
        "python": sys.version,
        "executable": pin_file(sys.executable),
        "numpy": numpy.__version__,
        "scipy": scipy.__version__,
        "pyarrow": pyarrow.__version__,
        "numba": version("numba"),
        "llvmlite": version("llvmlite"),
        "osmium": version("osmium"),
        "boto3": version("boto3"),
        "psycopg": version("psycopg"),
        "pydantic": pydantic.__version__,
        "shapely": shapely.__version__,
        "shapely_geos": shapely.geos_version_string,
        "gdal": gdal.VersionInfo("RELEASE_NAME"),
        "gdal_geos": (
            f"{ogr.GetGEOSVersionMajor()}.{ogr.GetGEOSVersionMinor()}."
            f"{ogr.GetGEOSVersionMicro()}"
        ),
        "gdal_proj": (
            f"{osr.GetPROJVersionMajor()}.{osr.GetPROJVersionMinor()}."
            f"{osr.GetPROJVersionMicro()}"
        ),
        "pyproj": pyproj.__version__,
        "pyproj_proj": pyproj.proj_version_str,
        "proj_database": pin_file(Path(datadir.get_data_dir()) / "proj.db"),
    }

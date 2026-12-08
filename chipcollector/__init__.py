"""ChipCollector — coleta de amostras de referência para treinamento de modelos de IA."""

import os
from importlib.util import find_spec

__version__ = "0.1.0"


def _use_bundled_gdal_proj_data() -> None:
    """Point GDAL/PROJ at the data files shipped inside the rasterio wheel.

    If another installation (e.g. an active Anaconda base env) exports
    PROJ_LIB / PROJ_DATA / GDAL_DATA, rasterio honours those paths and its
    bundled PROJ fails with "proj.db ... comes from another PROJ installation".
    This must run before rasterio is imported; the package __init__ always runs
    first. Set CHIPS_KEEP_PROJ_ENV=1 to keep the external paths.
    """
    if os.getenv("CHIPS_KEEP_PROJ_ENV"):
        return
    spec = find_spec("rasterio")
    if spec is None or not spec.submodule_search_locations:
        return
    for loc in spec.submodule_search_locations:
        proj_dir = os.path.join(loc, "proj_data")
        if os.path.isfile(os.path.join(proj_dir, "proj.db")):
            os.environ["PROJ_DATA"] = proj_dir
            os.environ["PROJ_LIB"] = proj_dir
            gdal_dir = os.path.join(loc, "gdal_data")
            if os.path.isdir(gdal_dir):
                os.environ["GDAL_DATA"] = gdal_dir
            return
    # Not a wheel install (e.g. conda-forge rasterio): keep the env as is.


_use_bundled_gdal_proj_data()

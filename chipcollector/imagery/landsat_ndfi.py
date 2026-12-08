"""Landsat C2 L2 32-day composites with spectral mixture fractions, NDFI and NBR (Google Earth Engine).

Reference implementation for the `landsat-32day` sensor of the GEE provider. Every image keeps its
original spectral bands and gains the derived bands in DERIVED_BANDS:

    gv, npv, soil, cloud   linear spectral unmixing with ENDMEMBERS (negative fractions set to 0)
    shade                  |gv + npv + soil - 1|
    gvs                    gv / (gv + npv + soil)
    ndfi                   normalised difference of gvs and npv + soil, clamped to [-1, 1]
    nbr                    (nir - swir2) / (nir + swir2)

`ee` is imported lazily so this module can be imported without earthengine-api installed;
call `imagery.gee.init_ee()` before using the functions.
"""
from __future__ import annotations

COLLECTION_ID = "LANDSAT/COMPOSITES/C02/T1_L2_32DAY"

SPECTRAL_BANDS = ["blue", "green", "red", "nir", "swir1", "swir2", "thermal"]
UNMIX_BANDS = ["blue", "green", "red", "nir", "swir1", "swir2"]
FRACTION_BANDS = ["gv", "npv", "soil", "cloud"]
DERIVED_BANDS = ["gv", "npv", "soil", "cloud", "shade", "gvs", "ndfi", "nbr"]

# default endmembers (blue, green, red, nir, swir1, swir2)
ENDMEMBERS = [
    [0.0119, 0.0475, 0.0169, 0.625, 0.2399, 0.0675],  # GV
    [0.1514, 0.1597, 0.1421, 0.3053, 0.7707, 0.1975],  # NPV
    [0.1799, 0.2479, 0.3158, 0.5437, 0.7707, 0.6646],  # Soil
    [0.4031, 0.8714, 0.79, 0.8989, 0.7002, 0.6607],  # Cloud
]

# Display ranges for the derived bands (used when the user sets no min/max).
DERIVED_STRETCH = {"gv": [0.0, 1.0], "npv": [0.0, 1.0], "soil": [0.0, 1.0], "cloud": [0.0, 1.0],
                   "shade": [0.0, 1.0], "gvs": [0.0, 1.0], "ndfi": [-1.0, 1.0], "nbr": [-1.0, 1.0]}


def _ee():
    import ee
    return ee


def get_collection(date_start, date_end, roi):
    """Landsat C2 L2 32-day composites.

    - bands are already surface reflectance (no scale factor/offset needed)
    - no QA band: clouds are handled by the compositing pipeline
    - roughly one image per month
    """
    ee = _ee()
    return (
        ee.ImageCollection(COLLECTION_ID)
        .filterDate(date_start, date_end)
        .filterBounds(roi)
        .select(SPECTRAL_BANDS)
        .map(lambda img: img.set("time", img.get("system:time_start")))
    )


def get_fractions(image):
    ee = _ee()
    image = ee.Image(image)
    fractions = (
        image.select(UNMIX_BANDS)
        .unmix(ENDMEMBERS)
        .max(0)
        .rename(FRACTION_BANDS)
    )
    summed = fractions.expression('b("gv") + b("npv") + b("soil")')
    shade = summed.subtract(1.0).abs().rename("shade")
    fractions = fractions.addBands(shade)
    return image.addBands(fractions)


def get_ndfi(image):
    ee = _ee()
    image = ee.Image(image)
    summed = image.expression('b("gv") + b("npv") + b("soil")')
    gvs = image.select("gv").divide(summed).rename("gvs")
    npv_soil = image.expression('b("npv") + b("soil")')
    ndfi = ee.Image.cat(gvs, npv_soil).normalizedDifference().rename("ndfi")
    image = image.addBands(gvs)
    image = image.addBands(ndfi.clamp(-1, 1))
    return ee.Image(image)


def get_nbr(image):
    ee = _ee()
    image = ee.Image(image)
    nbr = image.normalizedDifference(["nir", "swir2"]).rename("nbr")
    return image.addBands(nbr)


def _prepare(image):
    """Adds every derived band to one image (fractions -> NDFI -> NBR), keeping the spectral bands."""
    return get_nbr(get_ndfi(get_fractions(image)))


def prepared_collection(date_start, date_end, roi):
    """get_collection() with _prepare() applied to every image, computed once per image."""
    return get_collection(date_start, date_end, roi).map(_prepare)


def get_dam(collection, threshold: float = 0.75):
    """Degradation ("damage") frequency over a prepared collection.

    For each pixel: `dam_count` = number of images with NDFI below `threshold`, `obs_count` = number
    of valid NDFI observations, `dam_freq` = dam_count / obs_count (0–1). An NDFI threshold of 0.75
    corresponds to 175 on the 0–200 NDFI scale commonly used for forest degradation.
    """
    ee = _ee()
    ndfi = ee.ImageCollection(collection).select("ndfi")
    dam = ndfi.map(lambda img: img.lt(threshold).rename("dam"))
    dam_count = dam.sum().rename("dam_count")
    obs_count = ndfi.count().rename("obs_count")
    dam_freq = dam_count.divide(obs_count.max(1)).rename("dam_freq")
    return ee.Image.cat(dam_count, obs_count, dam_freq).toFloat()

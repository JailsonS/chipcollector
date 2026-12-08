"""Google Earth Engine (acesso gratuito para ONGs, pesquisa e uso não comercial).

Autenticação (uma das opções):
  * conta de serviço: CHIPS_GEE_SERVICE_ACCOUNT + CHIPS_GEE_KEY_FILE (JSON)
  * credenciais de usuário: `earthengine authenticate` uma vez na máquina
Em ambos os casos informe CHIPS_GEE_PROJECT (projeto Cloud registrado no Earth Engine).

Os pixels são obtidos com `ee.data.computePixels` diretamente na grade do chip.
Planet NICFI (trópicos, 4,77 m) exige cadastro gratuito no programa NICFI para liberar o asset.

Além do composto do período (`fetch_gee`), cada fonte expõe a linha do tempo das imagens individuais que
cobrem o chip (`list_gee_images`, só metadados) e a busca de uma imagem por data (`fetch_gee_scene`).
"""
from __future__ import annotations

import threading
from datetime import date as _date, datetime, timedelta, timezone
from typing import Any

import numpy as np

from ..config import get_settings
from ..geo import ChipGrid
from . import ChipImage, ImageryError, derived_bands, scene_bands

_init_lock = threading.Lock()
_initialized = False


def init_ee():
    global _initialized
    try:
        import ee
    except ImportError as e:  # pragma: no cover
        raise ImageryError("Instale o extra 'gee': pip install 'chipcollector[gee]'") from e
    with _init_lock:
        if not _initialized:
            s = get_settings()
            kwargs = {"project": s.gee_project} if s.gee_project else {}
            try:
                if s.gee_service_account and s.gee_key_file:
                    creds = ee.ServiceAccountCredentials(s.gee_service_account, s.gee_key_file)
                    ee.Initialize(creds, **kwargs)
                else:
                    ee.Initialize(**kwargs)
            except Exception as e:
                raise ImageryError(f"Falha ao inicializar o Earth Engine: {e}") from e
            _initialized = True
    return ee


# Mapas banda canônica -> banda GEE
S2_BANDS = {b: b for b in ["B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B11", "B12"]}
S2_BANDS = {k: k.replace("B0", "B") if k != "B8A" else "B8A" for k in S2_BANDS}
L89_BANDS = {"blue": "SR_B2", "green": "SR_B3", "red": "SR_B4", "nir08": "SR_B5", "swir16": "SR_B6", "swir22": "SR_B7"}
L57_BANDS = {"blue": "SR_B1", "green": "SR_B2", "red": "SR_B3", "nir08": "SR_B4", "swir16": "SR_B5", "swir22": "SR_B7"}


MAX_TIMELINE = 1000  # imagens listadas por chip (proteção contra períodos enormes)


def _collection(ee, source: dict[str, Any], region, bands: list[str] | None = None):
    """Prepared collection (bands renamed/scaled) and the name of its cloud-cover property (or None)."""
    sensor = source["sensor"]
    start, end = source["start"], source["end"]
    cloud = float(source.get("max_cloud", 30))
    bands = list(bands or source["bands"])

    if sensor == "landsat-32day":
        # Compostos já sem nuvem; frações, NDFI e NBR calculados uma vez por imagem (landsat_ndfi._prepare).
        from .landsat_ndfi import prepared_collection
        return prepared_collection(start, end, region).select(bands), None

    if sensor == "sentinel-2":
        def prep(img):
            scl = img.select("SCL")
            ok = scl.eq(2).Or(scl.eq(4)).Or(scl.eq(5)).Or(scl.eq(6)).Or(scl.eq(7)).Or(scl.eq(11))
            return img.select([S2_BANDS[b] for b in bands], bands).multiply(1e-4).updateMask(ok) \
                .copyProperties(img, ["system:time_start", "CLOUDY_PIXEL_PERCENTAGE"])
        col = (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED").filterBounds(region).filterDate(start, end)
               .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", cloud)).sort("CLOUDY_PIXEL_PERCENTAGE"))
        return col.map(prep), "CLOUDY_PIXEL_PERCENTAGE"

    if sensor in ("landsat", "landsat-legacy"):
        ids, bmap = (("LANDSAT/LC08/C02/T1_L2", "LANDSAT/LC09/C02/T1_L2"), L89_BANDS) if sensor == "landsat" \
            else (("LANDSAT/LT05/C02/T1_L2", "LANDSAT/LE07/C02/T1_L2"), L57_BANDS)

        def prep(img):
            qa = img.select("QA_PIXEL")
            ok = qa.bitwiseAnd(0b11111).eq(0)
            return img.select([bmap[b] for b in bands], bands).multiply(2.75e-5).add(-0.2).updateMask(ok) \
                .copyProperties(img, ["system:time_start", "CLOUD_COVER"])
        col = ee.ImageCollection(ids[0]).merge(ee.ImageCollection(ids[1])) \
            .filterBounds(region).filterDate(start, end).filter(ee.Filter.lt("CLOUD_COVER", cloud)).sort("CLOUD_COVER")
        return col.map(prep), "CLOUD_COVER"

    if sensor == "sentinel-1":
        col = (ee.ImageCollection("COPERNICUS/S1_GRD").filterBounds(region).filterDate(start, end)
               .filter(ee.Filter.eq("instrumentMode", "IW"))
               .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VH")))
        col = col.map(lambda img: img.select(["VV", "VH"], ["vv", "vh"]).select(bands)
                      .copyProperties(img, ["system:time_start"]))
        return col, None

    if sensor == "nicfi":
        col = ee.ImageCollection(source.get("collection") or "projects/planet-nicfi/assets/basemaps/americas") \
            .filterBounds(region).filterDate(start, end)
        return col.map(lambda img: img.select(bands).multiply(1e-4).copyProperties(img, ["system:time_start"])), None

    if sensor == "custom":
        cid = source.get("collection")
        if not cid:
            raise ImageryError("Informe 'collection' (ID da ImageCollection no GEE) para sensor custom.")
        col = ee.ImageCollection(cid).filterBounds(region).filterDate(start, end)
        scale = float(source.get("scale", 1.0))
        offset = float(source.get("offset", 0.0))
        return col.map(lambda img: img.select(bands).multiply(scale).add(offset)
                       .copyProperties(img, ["system:time_start"])), source.get("cloud_property")

    raise ImageryError(f"Sensor {sensor} não suportado no GEE.")


def _region(ee, grid: ChipGrid):
    minx, miny, maxx, maxy = grid.bbox_wgs84()
    return ee.Geometry.Rectangle([minx, miny, maxx, maxy])


def _compute_pixels(ee, img, grid: ChipGrid, bands: list[str]) -> np.ndarray:
    request = {
        "expression": img.select(bands).toFloat(),
        "fileFormat": "NUMPY_NDARRAY",
        "grid": {
            "dimensions": {"width": grid.size_px, "height": grid.size_px},
            "affineTransform": {"scaleX": grid.resolution, "shearX": 0, "translateX": grid.minx,
                                "shearY": 0, "scaleY": -grid.resolution, "translateY": grid.maxy},
            "crsCode": grid.crs,
        },
    }
    try:
        arr = ee.data.computePixels(request)
    except Exception as e:
        raise ImageryError(f"Erro do Earth Engine: {e}") from e
    data = np.stack([np.asarray(arr[b], dtype="float32") for b in bands])
    data[~np.isfinite(data)] = np.nan
    return data


def fetch_gee(source: dict[str, Any], grid: ChipGrid) -> ChipImage:
    ee = init_ee()
    col, _ = _collection(ee, source, _region(ee, grid))
    col = col.limit(int(source.get("max_items", 8)) if source.get("composite") == "least_cloudy" else 200)
    n = col.size().getInfo()
    if n == 0:
        raise ImageryError("Nenhuma cena encontrada no GEE para o período/nuvens escolhidos.")
    img = col.mosaic() if source.get("composite") == "least_cloudy" else col.median()
    data = _compute_pixels(ee, img, grid, source["bands"])
    try:
        dates = col.aggregate_array("system:time_start").getInfo()
        dates = sorted({_utc_date(d) for d in dates})[:50]
    except Exception:
        dates = []
    meta = {"provider": "gee", "sensor": source["sensor"], "start": source["start"], "end": source["end"],
            "composite": source.get("composite", "median"), "n_scenes": n, "dates": dates,
            "valid_fraction": float(np.isfinite(data).all(axis=0).mean())}
    return ChipImage(data, list(source["bands"]), meta)


def _utc_date(ms) -> str:
    return datetime.fromtimestamp(float(ms) / 1000, timezone.utc).date().isoformat()


def group_images(rows: list[dict[str, Any]], bands: list[str], derived: list[str]) -> list[dict[str, Any]]:
    """Groups scene metadata by UTC date (one timeline entry per day; same-day scenes are mosaicked).

    rows: [{"time_start": ms, "id": "...", "cloud": float | None}, ...]
    """
    by_day: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("time_start") is None:
            continue
        day = _utc_date(r["time_start"])
        e = by_day.setdefault(day, {"date": day, "time_start": int(r["time_start"]), "ids": [], "cloud": None})
        e["time_start"] = min(e["time_start"], int(r["time_start"]))
        if r.get("id") is not None:
            e["ids"].append(str(r["id"]))
        if r.get("cloud") is not None:
            e["cloud"] = float(r["cloud"]) if e["cloud"] is None else min(e["cloud"], float(r["cloud"]))
    spectral = [b for b in bands if b not in derived]
    out = []
    for day in sorted(by_day):
        e = by_day[day]
        out.append({"id": e["ids"][0] if e["ids"] else day, "date": day, "time_start": e["time_start"],
                    "ids": sorted(e["ids"]), "n_scenes": max(1, len(e["ids"])), "cloud": e["cloud"],
                    "bands": spectral, "derived_bands": [b for b in derived if b in bands]})
    return out


def list_gee_images(source: dict[str, Any], grid: ChipGrid) -> list[dict[str, Any]]:
    """Metadata only (no pixels): date, ids, cloud cover and bands of every image covering the chip."""
    ee = init_ee()
    bands = scene_bands(source)
    col, cloud_prop = _collection(ee, source, _region(ee, grid), bands)
    col = col.sort("system:time_start").limit(MAX_TIMELINE)

    def as_feature(img):
        props = {"time_start": img.get("system:time_start"), "id": img.get("system:index")}
        if cloud_prop:
            props["cloud"] = img.get(cloud_prop)
        return ee.Feature(None, props)

    try:
        info = ee.FeatureCollection(col.map(as_feature)).getInfo()
    except Exception as e:
        raise ImageryError(f"Erro do Earth Engine: {e}") from e
    rows = [f.get("properties", {}) for f in info.get("features", [])]
    return group_images(rows, bands, derived_bands(source))


def fetch_gee_scene(source: dict[str, Any], grid: ChipGrid, date: str) -> ChipImage:
    """One timeline image: every scene of that UTC day over the chip (least cloudy on top), all bands
    of `scene_bands` including the derived ones."""
    ee = init_ee()
    try:
        day = _date.fromisoformat(date)
    except ValueError:
        raise ImageryError(f"Data inválida: {date}")
    bands = scene_bands(source)
    day_source = dict(source, start=day.isoformat(), end=(day + timedelta(days=1)).isoformat())
    col, cloud_prop = _collection(ee, day_source, _region(ee, grid), bands)
    n = col.size().getInfo()
    if n == 0:
        raise ImageryError(f"Nenhuma imagem do GEE em {date} para este chip.")
    # mosaic() põe a última imagem por cima: ordena da mais para a menos nublada
    img = (col.sort(cloud_prop, False) if cloud_prop else col).mosaic()
    data = _compute_pixels(ee, img, grid, bands)
    try:
        ids = col.aggregate_array("system:index").getInfo()
    except Exception:
        ids = []
    meta = {"provider": "gee", "sensor": source["sensor"], "date": date, "ids": ids, "n_scenes": n,
            "derived_bands": [b for b in derived_bands(source) if b in bands],
            "valid_fraction": float(np.isfinite(data).all(axis=0).mean())}
    return ChipImage(data, bands, meta)

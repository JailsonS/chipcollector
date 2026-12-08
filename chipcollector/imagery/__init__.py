"""Bases de imagem: sensores, períodos e provedores (STAC abertos, Google Earth Engine, raster local).

Uma *fonte de imagem* (image source) é um dicionário salvo no projeto:

    {
      "id": "s2-2024-seca",                 # identificador único no projeto
      "label": "Sentinel-2 · seca 2024",
      "provider": "planetary_computer",     # planetary_computer | earth_search | gee | local
      "sensor": "sentinel-2",               # chave de SENSORS (ou "custom" no GEE)
      "start": "2024-06-01", "end": "2024-09-30",
      "max_cloud": 20,                      # % de nuvens por cena (sensores ópticos)
      "composite": "median",                # median | least_cloudy
      "bands": ["B02","B03","B04","B08"],   # bandas exportadas (padrão: todas do sensor)
      "rgb": ["B04","B03","B02"],           # composição para visualização
      "raster_id": 3                        # apenas provider=local
    }

Fontes do GEE também oferecem uma *linha do tempo*: a lista das imagens individuais (cenas ou compostos)
do período que cobrem o chip. Cada imagem é buscada sozinha, com todas as bandas (inclusive as derivadas,
como NDFI no sensor `landsat-32day`), e fica em cache por chip e data — ver `list_images` e `fetch_scene`.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from PIL import Image

from ..geo import ChipGrid
from .landsat_ndfi import DERIVED_BANDS as NDFI_DERIVED, DERIVED_STRETCH as NDFI_STRETCH, \
    SPECTRAL_BANDS as L32_BANDS

# Bandas com nomes "canônicos" por sensor; cada provedor mapeia para seus próprios nomes de asset/banda.
SENSORS: dict[str, dict[str, Any]] = {
    "sentinel-2": {
        "label": "Sentinel-2 MSI L2A (10–20 m)",
        "optical": True,
        "bands": ["B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B11", "B12"],
        "rgb": ["B04", "B03", "B02"],
        "stretch": [0.0, 0.3],
        "since": "2017-03-28",
    },
    "landsat": {
        "label": "Landsat 8/9 OLI Collection 2 L2 (30 m)",
        "optical": True,
        "bands": ["blue", "green", "red", "nir08", "swir16", "swir22"],
        "rgb": ["red", "green", "blue"],
        "stretch": [0.0, 0.3],
        "since": "2013-04-11",
    },
    "landsat-legacy": {
        "label": "Landsat 5/7 TM/ETM+ Collection 2 L2 (30 m) — séries históricas",
        "optical": True,
        "bands": ["blue", "green", "red", "nir08", "swir16", "swir22"],
        "rgb": ["red", "green", "blue"],
        "stretch": [0.0, 0.3],
        "since": "1984-03-16",
    },
    "sentinel-1": {
        "label": "Sentinel-1 SAR (VV/VH, dB)",
        "optical": False,
        "bands": ["vv", "vh"],
        "rgb": ["vv", "vh", "vv"],
        "stretch": [-25.0, 0.0],
        "since": "2014-10-03",
    },
    "nicfi": {
        "label": "Planet NICFI mosaicos trópicos (4,77 m, mensal) — somente GEE",
        "optical": True,
        "bands": ["B", "G", "R", "N"],
        "rgb": ["R", "G", "B"],
        "stretch": [0.0, 0.25],
        "since": "2015-12-01",
    },
    "landsat-32day": {
        "label": "Landsat C2 L2 compostos de 32 dias + frações/NDFI/NBR (30 m) — somente GEE",
        "optical": True,
        "bands": L32_BANDS + NDFI_DERIVED,
        "derived": NDFI_DERIVED,  # calculadas pelo app (imagery/landsat_ndfi.py), sempre disponíveis nas imagens
        "rgb": ["swir1", "nir", "red"],
        "stretch": [0.0, 0.4],
        # faixa de exibição por banda quando o usuário não informa mín./máx. (None = automático 2–98%)
        "band_stretch": {**NDFI_STRETCH, "thermal": None},
        "since": "1984-01-01",
    },
    "custom": {"label": "Coleção personalizada (GEE)", "optical": True, "bands": [], "rgb": [], "stretch": None},
    "local": {"label": "Raster local enviado pelo usuário", "optical": True, "bands": [], "rgb": [], "stretch": None},
}

PROVIDERS = {
    "planetary_computer": {"label": "Microsoft Planetary Computer (STAC, gratuito)",
                           "sensors": ["sentinel-2", "landsat", "landsat-legacy", "sentinel-1"]},
    "earth_search": {"label": "Element84 Earth Search / AWS Open Data (STAC, gratuito)",
                     "sensors": ["sentinel-2"]},
    "gee": {"label": "Google Earth Engine (gratuito p/ ONGs, pesquisa e uso não comercial)",
            "sensors": ["sentinel-2", "landsat", "landsat-legacy", "landsat-32day", "sentinel-1", "nicfi", "custom"],
            "timeline": True},
    "local": {"label": "Raster local (GeoTIFF/COG enviado)", "sensors": ["local"]},
}


class ImageryError(RuntimeError):
    pass


@dataclass
class ChipImage:
    data: np.ndarray  # float32 (bandas, H, W), NaN = sem dado
    band_names: list[str]
    meta: dict[str, Any] = field(default_factory=dict)


def normalize_source(src: dict[str, Any], default_res: float, *, strict: bool = False) -> dict[str, Any]:
    """Fills defaults. Bands/RGB that don't belong to the sensor (e.g. left over after switching
    Sentinel-2 -> Landsat) are dropped; with `strict` (when saving) they raise ImageryError instead."""
    s = dict(src)
    s.setdefault("provider", "planetary_computer")
    s.setdefault("sensor", "local" if s["provider"] == "local" else "sentinel-2")
    if s["provider"] not in PROVIDERS:
        raise ImageryError(f"Provedor desconhecido: {s['provider']}")
    if s["sensor"] not in PROVIDERS[s["provider"]]["sensors"]:
        raise ImageryError(f"Sensor '{s['sensor']}' não disponível no provedor '{s['provider']}'.")
    spec = SENSORS[s["sensor"]]
    given = list(s.get("bands") or [])
    if spec["bands"] and given:  # sensor com bandas conhecidas: só aceita as dele
        known = set(spec["bands"])
        bad = [b for b in given + list(s.get("rgb") or []) if b not in known]
        if bad and strict:
            raise ImageryError(f"Fonte '{s.get('label') or s.get('id') or s['sensor']}': bandas {', '.join(dict.fromkeys(bad))} "
                               f"não existem no sensor {s['sensor']}. Bandas disponíveis: {', '.join(spec['bands'])}.")
        valid = [b for b in given if b in known]
        if not valid:  # nenhuma banda do sensor: configuração de outro sensor; volta ao padrão, inclusive contraste
            given, s["rgb"], s["stretch"] = [], None, None
        else:
            given = valid
    s["bands"] = given or list(spec["bands"])
    rgb = list(s.get("rgb") or [])
    if spec["bands"] and any(b not in s["bands"] for b in rgb):
        rgb = []
    s["rgb"] = rgb or [b for b in spec["rgb"] if b in s["bands"]] or s["bands"][:3]
    if s.get("stretch") is None:
        s["stretch"] = spec.get("stretch")
    s.setdefault("max_cloud", 30)
    s.setdefault("composite", "median")
    # Todas as fontes são reamostradas para a grade do chip (resolução do projeto), garantindo
    # que anotações feitas sobre um sensor fiquem alinhadas a qualquer outro.
    s["resolution"] = float(default_res)
    s.setdefault("max_items", 8)
    if not s.get("id"):
        s["id"] = f"{s['sensor']}-{s.get('start', '')}-{s.get('end', '')}".strip("-")
    s.setdefault("label", s["id"])
    return s


def fetch(source: dict[str, Any], grid: ChipGrid, *, local_path: str | None = None) -> ChipImage:
    prov = source["provider"]
    if prov in ("planetary_computer", "earth_search"):
        from .stac import fetch_stac
        return fetch_stac(source, grid)
    if prov == "gee":
        from .gee import fetch_gee
        return fetch_gee(source, grid)
    if prov == "local":
        from .local import fetch_local
        if not local_path:
            raise ImageryError("Fonte local sem raster associado.")
        return fetch_local(source, grid, local_path)
    raise ImageryError(f"Provedor desconhecido: {prov}")


def has_timeline(source: dict[str, Any]) -> bool:
    return bool(PROVIDERS.get(source.get("provider"), {}).get("timeline"))


def scene_bands(source: dict[str, Any]) -> list[str]:
    """Bands fetched for each timeline image: the source's bands plus every derived band of the sensor."""
    bands = list(source["bands"])
    return bands + [b for b in SENSORS.get(source["sensor"], {}).get("derived", []) if b not in bands]


def derived_bands(source: dict[str, Any]) -> list[str]:
    return list(SENSORS.get(source["sensor"], {}).get("derived", []))


def band_stretch(source: dict[str, Any], band: str) -> list[float] | None:
    """Default display range of one band: per-band range of the sensor, else the source's stretch."""
    per_band = SENSORS.get(source.get("sensor"), {}).get("band_stretch", {})
    if band in per_band:
        return per_band[band]
    return source.get("stretch")


def source_fingerprint(source: dict[str, Any]) -> str:
    """Short hash of the settings that define which images a source returns (for cache names)."""
    keys = ("provider", "sensor", "start", "end", "max_cloud", "collection", "bands", "scale", "offset")
    blob = json.dumps({k: source.get(k) for k in keys}, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:10]


def list_images(source: dict[str, Any], grid: ChipGrid) -> list[dict[str, Any]]:
    """Individual images of the source's period covering the chip, in chronological order."""
    if source["provider"] == "gee":
        from .gee import list_gee_images
        return list_gee_images(source, grid)
    raise ImageryError("A linha do tempo de imagens só está disponível para fontes do Google Earth Engine.")


def fetch_scene(source: dict[str, Any], grid: ChipGrid, date: str) -> ChipImage:
    if source["provider"] == "gee":
        from .gee import fetch_gee_scene
        return fetch_gee_scene(source, grid, date)
    raise ImageryError("A linha do tempo de imagens só está disponível para fontes do Google Earth Engine.")


def get_timeline(source: dict[str, Any], grid: ChipGrid, cache_path: Path, *,
                 refresh: bool = False) -> list[dict[str, Any]]:
    if cache_path.exists() and not refresh:
        try:
            return json.loads(cache_path.read_text())
        except (OSError, ValueError):
            pass
    images = list_images(source, grid)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_name(f".{cache_path.name}.{uuid.uuid4().hex}")
    tmp.write_text(json.dumps(images))
    os.replace(tmp, cache_path)
    return images


def get_scene_image(source: dict[str, Any], grid: ChipGrid, date: str, cache_path: Path, *,
                    refresh: bool = False) -> ChipImage:
    if cache_path.exists() and not refresh:
        return read_geotiff(cache_path)
    img = fetch_scene(source, grid, date)
    if img.data.shape[1:] != (grid.size_px, grid.size_px):
        raise ImageryError(f"Imagem com dimensão inesperada {img.data.shape}")
    write_geotiff(cache_path, img, grid)
    return img


# ---------------------------------------------------------------- cache em disco

def write_geotiff(path: Path, img: ChipImage, grid: ChipGrid) -> None:
    """Writes atomically (temp file + rename), so concurrent requests never read a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    profile = dict(driver="GTiff", width=grid.size_px, height=grid.size_px, count=img.data.shape[0],
                   dtype="float32", crs=grid.crs, transform=grid.transform, nodata=np.nan,
                   compress="deflate", predictor=3, tiled=grid.size_px >= 256,
                   blockxsize=min(256, grid.size_px), blockysize=min(256, grid.size_px))
    if not profile["tiled"]:
        profile.pop("blockxsize"), profile.pop("blockysize")
    tmp = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tif")
    try:
        with rasterio.open(tmp, "w", **profile) as dst:
            dst.write(img.data.astype("float32"))
            for i, name in enumerate(img.band_names, start=1):
                dst.set_band_description(i, name)
            dst.update_tags(chipcollector=json.dumps(img.meta, default=str))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_geotiff(path: Path) -> ChipImage:
    with rasterio.open(path) as src:
        data = src.read().astype("float32")
        names = [d or f"b{i}" for i, d in enumerate(src.descriptions, start=1)]
        meta = json.loads(src.tags().get("chipcollector", "{}"))
    return ChipImage(data, names, meta)


def get_chip_image(source: dict[str, Any], grid: ChipGrid, cache_path: Path, *,
                   local_path: str | None = None, refresh: bool = False) -> ChipImage:
    if cache_path.exists() and not refresh:
        return read_geotiff(cache_path)
    img = fetch(source, grid, local_path=local_path)
    if img.data.shape[1:] != (grid.size_px, grid.size_px):
        raise ImageryError(f"Imagem com dimensão inesperada {img.data.shape}")
    write_geotiff(cache_path, img, grid)
    return img


# ---------------------------------------------------------------- renderização

def parse_palette(text: str | list[str] | None) -> list[tuple[int, int, int]]:
    """'#440154,21918c,fde725' -> [(68, 1, 84), ...]. Raises ValueError on an invalid code."""
    if not text:
        return []
    items = text if isinstance(text, list) else str(text).replace(";", ",").split(",")
    out = []
    for raw in items:
        h = str(raw).strip().lstrip("#")
        if not h:
            continue
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) != 6 or any(c not in "0123456789abcdefABCDEF" for c in h):
            raise ValueError(f"Cor inválida na paleta: {raw}")
        out.append((int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)))
    return out


def _band_index(img: ChipImage, b: str) -> int | None:
    if b in img.band_names:
        return img.band_names.index(b)
    if str(b).isdigit() and 0 < int(b) <= len(img.band_names):
        return int(b) - 1
    return None


def _normalize(band: np.ndarray, stretch: list[float] | None) -> np.ndarray:
    if stretch:
        lo, hi = stretch
    else:
        vals = band[np.isfinite(band)]
        lo, hi = (np.percentile(vals, [2, 98]) if vals.size else (0, 1))
    if hi <= lo:
        hi = lo + 1e-6
    return np.clip((band - lo) / (hi - lo), 0, 1)


def _channel_stretches(stretch, n: int) -> list[list[float] | None]:
    """`stretch` is None, one [lo, hi] for every channel, or one [lo, hi] / None per channel."""
    if not stretch:
        return [None] * n
    if len(stretch) == 2 and all(isinstance(x, (int, float)) for x in stretch):
        return [list(stretch)] * n
    out = list(stretch)[:n]
    return out + [None] * (n - len(out))


def compose_png(channels: list[np.ndarray], stretch=None,
                palette: list[tuple[int, int, int]] | None = None) -> bytes:
    """PNG from 1–3 (H, W) arrays: an RGB composite or, with `palette`, the first array coloured by a
    linear ramp through the palette colours. Arrays may come from different images (same grid)."""
    if not channels:
        raise ValueError("Nenhuma banda para exibir.")
    if palette:
        band = channels[0].astype("float32")
        valid = np.isfinite(band)
        t = np.nan_to_num(_normalize(band, _channel_stretches(stretch, 1)[0]))
        cols = np.array(palette if len(palette) > 1 else palette * 2, dtype="float32")
        pos = np.linspace(0, 1, len(cols))
        rgb_arr = np.stack([np.interp(t, pos, cols[:, k]) for k in range(3)], axis=-1)
        rgba = np.zeros((band.shape[0], band.shape[1], 4), dtype="uint8")
        rgba[..., :3] = np.clip(np.round(rgb_arr), 0, 255).astype("uint8")
        rgba[..., 3] = np.where(valid, 255, 0)
    else:
        channels = list(channels[:3])
        while len(channels) < 3:
            channels.append(channels[-1])
        arr = np.stack(channels).astype("float32")
        valid = np.isfinite(arr).all(axis=0)
        st = _channel_stretches(stretch, 3)
        out = np.stack([_normalize(arr[i], st[i]) for i in range(3)])
        rgba = np.zeros((arr.shape[1], arr.shape[2], 4), dtype="uint8")
        rgba[..., :3] = (np.nan_to_num(np.moveaxis(out, 0, -1)) * 255).astype("uint8")
        rgba[..., 3] = np.where(valid, 255, 0)
    buf = io.BytesIO()
    Image.fromarray(rgba, "RGBA").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_png(img: ChipImage, rgb: list[str], stretch=None,
               palette: list[tuple[int, int, int]] | None = None) -> bytes:
    """RGB composite of up to 3 bands or, with `palette`, a single band (the first of `rgb`)
    coloured by a linear ramp through the palette colours. `stretch`: see _channel_stretches."""
    idx = [i for i in (_band_index(img, b) for b in rgb[:3]) if i is not None]
    if not idx:
        idx = list(range(min(3, img.data.shape[0])))
    return compose_png([img.data[i] for i in idx], stretch, palette)


def catalog() -> dict[str, Any]:
    return {"sensors": SENSORS, "providers": PROVIDERS}

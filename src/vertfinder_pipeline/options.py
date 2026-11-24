"""Build options recorded in reports: climb thresholds, sampling, tiling and batch sizes per elevation source."""

from . import process
from .models import JsonObject

BUILD_OPTIONS: JsonObject = {
    'min_dist_m': process.CLIMB_MIN_DIST_M,
    'min_avg_grad': process.CLIMB_MIN_GRAD,
    'min_prominence_m': process.DEFAULT_MIN_PROMINENCE_M,
    'elevation_source': 'copernicus',
    'distribution': 'AWS GLO-30 2021',
    'sampling': 'bilinear',
    'tile_minzoom': 10,
    'tile_maxzoom': 16,
    'layer': 'gradients',
    'tippecanoe_threads': 1,
    'graph_backend': 'sqlite',
    'graph_batch_size': 4096,
    'sqlite_cache_kib': 32768,
    'elevation_batch_size': 262144,
    'terrain_cache_bytes': 2 * 1024**3,
}


def build_options(source: str = 'viewfinder') -> JsonObject:
    if source not in ('viewfinder', 'copernicus'):
        raise ValueError('Regional source must be viewfinder or copernicus')
    return {
        **BUILD_OPTIONS,
        'elevation_source': source,
        'distribution': 'Viewfinder Panoramas 1 arcsecond' if source == 'viewfinder' else 'AWS GLO-30 2021',
    }

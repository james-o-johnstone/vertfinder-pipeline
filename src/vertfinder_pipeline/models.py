"""Shared types for ways, source parts, segments and tile features."""

from collections.abc import Sequence
from typing import Any, Literal, NotRequired, Protocol, TypedDict

import numpy as np
import numpy.typing as npt

type WayId = int | str
type Tags = dict[str, str]
type JsonObject = dict[str, Any]
type FloatArray = npt.NDArray[np.floating[Any]]
type Floats = Sequence[float] | FloatArray
type Coordinate = list[float]
type Float64Array = npt.NDArray[np.float64]
type Float32Array = npt.NDArray[np.float32]
type BoolArray = npt.NDArray[np.bool_]
type IntArray = npt.NDArray[np.intp]
type Bounds = tuple[float, float, float, float]  # (west, south, east, north) in WGS84 degrees


class TagLookup(Protocol):
    def get(self, key: str, /) -> str | None: ...


class SourcePart(TypedDict):
    way_id: WayId
    start: int
    end: int
    source_start: int
    source_end: int
    reversed: bool
    tags: Tags
    pavement: bool


class WayProperties(TypedDict):
    name: str
    highway: str
    pavement: bool


class Way(TypedDict):
    id: WayId
    name: str
    highway: str
    nodes: Sequence[int]
    pavement: bool
    source_parts: NotRequired[list[SourcePart]]
    tags: NotRequired[Tags]
    climb: NotRequired[bool]


class LineGeometry(TypedDict):
    type: Literal['LineString']
    coordinates: list[Coordinate]


class SegmentProperties(TypedDict):
    gradient: float
    highway: str
    name: str
    wayId: WayId
    wayDist: float
    wayAvgGrad: float
    wayGapDist: float


class SegmentFeature(TypedDict):
    type: Literal['Feature']
    geometry: LineGeometry
    properties: SegmentProperties


class StoredSegment(TypedDict):
    coords: list[Coordinate]
    gradient: float


class TileProperties(TypedDict):
    wayId: WayId
    highway: str
    wayDist: float
    wayAvgGrad: float
    wayGapDist: float
    colorAvg: str
    pavement: bool
    steps: bool
    sparse: NotRequired[bool]


class TileFeature(TypedDict):
    type: Literal['Feature']
    geometry: LineGeometry
    properties: TileProperties
    tippecanoe: NotRequired[dict[str, int]]

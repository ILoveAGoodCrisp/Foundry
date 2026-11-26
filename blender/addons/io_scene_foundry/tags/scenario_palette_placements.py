"""Stable Blender identities for scenario palette entries and placement rows."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    uid: str
    path: str


@dataclass(frozen=True)
class Catalog:
    revision: str
    palette: tuple
    rows: tuple


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int


def values(model):
    return model.palette, model.rows


def indices(model):
    return {p.uid: i for i, p in enumerate(model.palette)}


def index(row, palette):
    return palette[row.palette] if row.palette in palette else int(row.palette.removeprefix('#index:'))

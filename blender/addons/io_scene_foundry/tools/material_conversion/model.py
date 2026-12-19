"""Game-independent conversion data. Importing this module does not require Blender.

Signals are literals, Expressions, or handles supplied by a graph reader (currently
Blender output sockets). Keep texture sampling and runtime functions attached to
those handles until a target explicitly decides how to represent them.
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


@dataclass(frozen=True)
class GameProfile:
    name: str
    library: str
    reader: str = ''
    writer: str = ''


H3_GAMES = frozenset({'halo3', 'halo3odst'})
GEN3_GAMES = H3_GAMES | {'reach'}
MATERIAL_GAMES = frozenset({'halo4', 'halo2a'})
LINEAR_SOURCES = GEN3_GAMES | MATERIAL_GAMES


GAME_PROFILES = {
    'halo1': GameProfile('Halo CE', 'h1_nodes', reader='halo1', writer='halo1'),
    'halo2': GameProfile('Halo 2', 'h2_nodes', reader='halo2', writer='halo2'),
    'halo3': GameProfile('Halo 3', 'h3_nodes', reader='modern', writer='modern'),
    'halo3odst': GameProfile('Halo 3: ODST', 'h3_nodes', reader='modern', writer='modern'),
    'reach': GameProfile('Halo: Reach', 'reach_nodes', reader='modern', writer='modern'),
    'halo4': GameProfile('Halo 4', 'h4_nodes', reader='material', writer='halo4'),
    'halo2a': GameProfile('Halo 2 Anniversary MP', 'h2amp_nodes', reader='material', writer='halo4'),
}


class Status(str, Enum):
    UNCHANGED = 'unchanged'
    CONVERTED = 'converted'
    APPROXIMATE = 'converted_with_losses'
    UNSUPPORTED = 'unsupported'
    FAILED = 'failed'


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    severity: str = 'warning'


@dataclass
class ConversionResult:
    source_game: str
    target_game: str
    status: Status = Status.UNCHANGED
    template: str = ''
    family: str = ''
    strategy: str = ''
    diagnostics: list[Diagnostic] = field(default_factory=list)

    @property
    def converted(self):
        return self.status in {Status.CONVERTED, Status.APPROXIMATE}

    def as_dict(self):
        return dict(source_game=self.source_game, target_game=self.target_game,
                    status=self.status.value, template=self.template, family=self.family, strategy=self.strategy,
                    diagnostics=[vars(d) for d in self.diagnostics])


class UnsupportedMaterial(ValueError):
    """A feature has no reviewed conversion; the original must remain usable."""


@dataclass(frozen=True)
class Expression:
    operation: str
    arguments: tuple


@dataclass(frozen=True)
class TextureSample:
    """An internal sampler plus its authored colour space and static transform."""
    node: Any
    channel: str = 'Color'
    color_space: str = ''
    uv_map: str = ''
    scale: tuple = (1., 1., 1.)
    translation: tuple = (0., 0., 0.)
    texture_tiling: bool = False


def expression(operation, *arguments):
    return Expression(operation, arguments)


@dataclass
class MaterialDescription:
    source_game: str
    template: str
    family: str = 'surface'
    base_color: Any = (1., 1., 1., 1.)
    opacity: Any = 1.
    blend_mode: str = 'opaque'
    alpha_test: bool = False
    alpha_threshold: float = .5
    normal: Any = (0.5, 0.5, 1., 1.)
    normal_convention: str = 'DIRECTX'
    specular_mask: Any = 1.
    specular_color: Any = (1., 1., 1., 1.)
    glancing_specular_color: Any = (1., 1., 1., 1.)
    specular_power: Any = 32.
    specular_intensity: float = 1.
    reflection: Any = None
    reflection_color: Any = (1., 1., 1., 1.)
    reflection_intensity: float = 1.
    glancing_reflection_color: Any = None
    glancing_reflection_intensity: float | None = None
    reflection_mask: Any = None
    emission: Any = None
    two_sided: bool = False
    # Preserve original template identity/defaults for later adapters without
    # making the common model depend on Halo 2's parameter names.
    extensions: dict = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)


@dataclass
class ConversionPlan:
    target_game: str
    template: str
    description: MaterialDescription
    diagnostics: list[Diagnostic] = field(default_factory=list)
    strategy: str = 'semantic'


def reciprocal_specular_power(power):
    return 0. if abs(power) < 1e-6 else 1. / power


def roughness_to_specular_power(roughness):
    roughness = max(float(roughness), 1e-6)
    return reciprocal_specular_power(max(2. / (roughness * roughness) - 2., 1e-6))

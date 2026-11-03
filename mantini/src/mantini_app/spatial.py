"""Screenshot documents shared by the standalone placement dialogs."""
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtGui import QImageReader

from mantini_core import mantini_spatial as spatial, remote_mantini


def decode_image(path):
    path = Path(path).resolve()
    digest = spatial.image_digest(path)
    reader = QImageReader(str(path))
    # Keep the same pixel frame as the recorded camera/calibration, including
    # when an external JPEG has an EXIF orientation flag.
    reader.setAutoTransform(False)
    size = reader.size()
    if size.width() <= 0 or size.height() <= 0 or size.width()*size.height() > 64_000_000:
        raise ValueError('Choose a decodable screenshot of at most 64 million pixels.')
    image = reader.read()
    if image.isNull():
        raise ValueError('Could not decode this screenshot: ' + reader.errorString())
    if spatial.image_digest(path) != digest:
        raise ValueError('The screenshot changed while loading. Load it again.')
    return path, digest, image


@dataclass
class View:
    path: Path | None = None
    digest: str = ''
    size: tuple = ()
    camera: tuple | None = None
    anchors: list = field(default_factory=lambda: [dict(screen=[0., 0.], world=[0., 0.], placed=False) for _ in range(4)])
    mode: str = 'CALIBRATED'
    height: float = 0
    distance: float = 1000
    name: str = 'Map view'
    identifier: str = ''
    dirty: bool = False

    def image(self, decoded, camera=None):
        path, digest, image = decoded
        self.path, self.digest, self.size = path, digest, (image.width(), image.height())
        self.camera = tuple(camera) if camera is not None else None
        self.anchors = [dict(screen=[0., 0.], world=[0., 0.], placed=False) for _ in range(4)]
        self.mode, self.height = ('ENGINE' if self.camera else 'CALIBRATED'), 0
        self.identifier, self.dirty = '', True

    @classmethod
    def load(cls, project, scenario, identifier):
        data, path = spatial.read_calibration(project.root, identifier, scenario)
        decoded = decode_image(path)
        if (decoded[2].width(), decoded[2].height()) != tuple(data['size']):
            raise ValueError('The saved screenshot dimensions no longer match.')
        view = cls(path, data['sha256'], tuple(data['size']), data['camera'], deepcopy(data['anchors']),
            data['mode'], data['height'], data.get('distance', 1000), data['name'], identifier)
        return view, decoded[2]

    def save(self, project, scenario, *, copy=False):
        if not self.path:
            raise ValueError('Capture or load a screenshot first.')
        if spatial.image_digest(self.path) != self.digest:
            raise ValueError('The screenshot changed. Load it again and recalibrate.')
        self.identifier = spatial.save_calibration(project.root, scenario, self.name, self.path, self.size,
            deepcopy(self.anchors), camera=self.camera, mode=self.mode, height=self.height, distance=self.distance,
            identifier='' if copy else self.identifier)
        self.dirty = False
        return self.identifier

    def pick(self, uv):
        if self.mode == 'CALIBRATED':
            if not all(a['placed'] for a in self.anchors):
                raise ValueError('Mark all four anchors and enter their absolute world XY coordinates first.')
            x, y = spatial.project_point([a['screen'] for a in self.anchors], [a['world'] for a in self.anchors], uv)
            return dict(world=spatial.xyz((x, y, self.height)))
        if self.camera is None:
            raise ValueError('Use Capture + Camera for 3D picking, or select Four Anchors for an ordinary image.')
        ray = spatial.camera_ray(self.camera, self.size, uv)
        if self.mode == 'ENGINE':
            return dict(ray=ray)
        if self.mode == 'HEIGHT':
            return dict(world=spatial.plane_hit(*ray, self.height))
        raise ValueError('Select Four Anchors, Game Collision or Height Plane. Blender geometry is unavailable here.')


def reference_point(value):
    """Return only the reference frame; placement coordinates are replaced."""
    if getattr(value, 'space', 'WORLD') == 'WORLD':
        return None
    point = remote_mantini.Point(**{key: getattr(value, key) for key in
        ('space', 'object_name', 'marker', 'actor_index', 'follow')})
    point.validate()
    return point


def placement(result, offset, *, absolute=False):
    if result.get('local') is not None:
        return spatial.xyz(result['local'])
    x, y, z = spatial.xyz(result['world'])
    return (x, y, z) if absolute else spatial.xyz((x-offset[0], y-offset[1], z))

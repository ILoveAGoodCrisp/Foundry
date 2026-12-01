"""Map origin profiles and calibrated screenshot coordinates (no Blender API)."""
import json
import math
import hashlib
from pathlib import Path
import shutil
import uuid


def scenario_key(value):
    value = str(value).strip().replace('\\', '/').casefold().removesuffix('.scenario')
    if value and (value.startswith('/') or ':' in value or '..' in value.split('/')):
        raise ValueError('Choose a scenario relative to the project tags folder')
    return value


def xy(value):
    if len(value) != 2 or any(type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 100000 for v in value):
        raise ValueError('Coordinates must be finite and within 100000 game units')
    return tuple(float(v) for v in value)


def profiles(project):
    path = Path(project) / 'user/all/mantini/foundry/map_origins.json'
    if not path.exists(): return {}
    with path.open('rb') as stream: data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024: raise ValueError('Map origin profiles exceed 1 MiB')
    data = json.loads(data)
    if not isinstance(data, dict) or data.get('format') != 'foundry-mantini-origins' or data.get('version') != 1 or not isinstance(data.get('origins'), dict):
        raise ValueError('Unsupported map origin profile file')
    return {scenario_key(k): xy(v) for k, v in data['origins'].items()}


def save_origin(project, scenario, value):
    key = scenario_key(scenario)
    if not key: raise ValueError('Select an origin scenario before saving its offset')
    rows = profiles(project)
    rows[key] = xy(value)
    path = Path(project) / 'user/all/mantini/foundry/map_origins.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.origins_' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(dict(format='foundry-mantini-origins', version=1, origins=rows), indent=2) + '\n', encoding='utf-8')
        temporary.replace(path)
    finally: temporary.unlink(missing_ok=True)


def calibration(screen, world):
    """Four correspondences on one plane; solve normalized image -> world XY."""
    if len(screen) != 4 or len(world) != 4: raise ValueError('Set all four calibration anchors')
    screen, world = [xy(p) for p in screen], [xy(p) for p in world]
    if any(not 0 <= v <= 1 for p in screen for v in p): raise ValueError('Anchors must be inside the screenshot')
    # Normalize world coordinates before solving to keep large map offsets stable.
    center = tuple(sum(p[i] for p in world) / 4 for i in (0, 1))
    scale = max(abs(p[i] - center[i]) for p in world for i in (0, 1))
    if scale < 1e-8: raise ValueError('Calibration needs distinct world points')
    matrix = []
    for (u, v), point in zip(screen, world):
        x, y = ((point[i] - center[i]) / scale for i in (0, 1))
        matrix.extend(([u, v, 1, 0, 0, 0, -u*x, -v*x, x], [0, 0, 0, u, v, 1, -u*y, -v*y, y]))
    for column in range(8):
        pivot = max(range(column, 8), key=lambda row: abs(matrix[row][column]))
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        divisor = matrix[column][column]
        if abs(divisor) < 1e-10: raise ValueError('Calibration anchors overlap or are collinear; spread them around the usable surface')
        matrix[column] = [value / divisor for value in matrix[column]]
        for row in range(8):
            if row != column:
                factor = matrix[row][column]
                matrix[row] = [a - factor*b for a, b in zip(matrix[row], matrix[column])]
    h = tuple(row[-1] for row in matrix)
    determinant = h[0]*(h[4]-h[5]*h[7]) - h[1]*(h[3]-h[5]*h[6]) + h[2]*(h[3]*h[7]-h[4]*h[6])
    if abs(determinant) < 1e-10: raise ValueError('Calibration needs four world points spread over a surface')
    denominators = [h[6]*u + h[7]*v + 1 for u, v in screen]
    if min(denominators) <= 1e-7 <= max(denominators) or any(abs(d) < 1e-7 for d in denominators):
        raise ValueError('Calibration crosses the horizon; check the anchor pairs')
    return h, center, scale


def project_point(screen, world, point):
    h, center, scale = calibration(screen, world)
    u, v = xy(point)
    # Limit picking to the convex hull of the reference points; no extrapolation.
    mid = tuple(sum(p[i] for p in screen) / 4 for i in (0, 1))
    polygon = sorted(screen, key=lambda p: math.atan2(p[1]-mid[1], p[0]-mid[0]))
    crosses = [(b[0]-a[0])*(v-a[1]) - (b[1]-a[1])*(u-a[0]) for a, b in zip(polygon, polygon[1:]+polygon[:1])]
    if min(crosses) < -1e-7 and max(crosses) > 1e-7: raise ValueError('Pick inside the four calibration anchors')
    d = h[6]*u + h[7]*v + 1
    if abs(d) < 1e-7: raise ValueError('This point is too close to the calibrated horizon')
    return xy((center[0] + scale*(h[0]*u+h[1]*v+h[2])/d, center[1] + scale*(h[3]*u+h[4]*v+h[5])/d))


def image_rect(width, height, image_width, image_height):
    scale = min(max(1, width-80)/image_width, max(1, height-120)/image_height)
    w, h = image_width*scale, image_height*scale
    return (width-w)/2, (height-h)/2, w, h


def screen_point(rect, x, y):
    left, bottom, width, height = rect
    if not left <= x <= left+width or not bottom <= y <= bottom+height: return None
    return (x-left)/width, 1-(y-bottom)/height


def xyz(value):
    if len(value) != 3:
        raise ValueError('A position needs three coordinates')
    xy(value[:2]); xy((value[2], 0))
    return tuple(float(v) for v in value)


def camera_ray(camera, size, point):
    """Reach camera snapshot -> world ray, with top-left normalized image UV."""
    from foundry_runtime.remote_camera import camera_values
    camera = camera_values(' '.join(str(v) for v in camera))
    u, v = xy(point)
    if not 0 <= u <= 1 or not 0 <= v <= 1: raise ValueError('Pick inside the screenshot')
    width, height = size
    if width <= 0 or height <= 0: raise ValueError('The screenshot has no size')
    forward, up = camera[3:6], camera[6:9]
    right = (forward[1]*up[2]-forward[2]*up[1], forward[2]*up[0]-forward[0]*up[2], forward[0]*up[1]-forward[1]*up[0])
    x = (2*u-1)*math.tan(camera[9]/2)
    y = (1-2*v)*math.tan(camera[9]/2)*height/width
    direction = tuple(f+x*r+y*t for f, r, t in zip(forward, right, up))
    length = math.sqrt(sum(v*v for v in direction))
    return xyz(camera[:3]), tuple(v/length for v in direction)


def plane_hit(origin, direction, height):
    xyz(origin); xyz(direction); xy((height, 0))
    if abs(direction[2]) < 1e-8: raise ValueError('The ray is parallel to the height plane')
    distance = (height-origin[2])/direction[2]
    if distance < 0 or distance > 100000: raise ValueError('The height plane is behind the camera or too far away')
    return xyz(tuple(o+distance*d for o, d in zip(origin, direction)))


def image_digest(path):
    path = Path(path)
    if not 0 < path.stat().st_size <= 256*1024*1024: raise ValueError('Screenshots must be between 1 byte and 256 MiB')
    digest = hashlib.sha256()
    total = 0
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            total += len(chunk)
            if total > 256*1024*1024: raise ValueError('Screenshot grew beyond 256 MiB while reading')
            digest.update(chunk)
    return digest.hexdigest()


def calibration_folder(project):
    return Path(project) / 'user/all/mantini/foundry/calibrations'


def _profile_path(project, identifier):
    if not isinstance(identifier, str) or len(identifier) != 32 or any(c not in '0123456789abcdef' for c in identifier):
        raise ValueError('Invalid calibration profile')
    return calibration_folder(project) / (identifier + '.json')


def _profile(data):
    if not isinstance(data, dict) or data.get('format') != 'foundry-mantini-calibration' or data.get('version') != 1:
        raise ValueError('Unsupported screenshot calibration profile')
    if not scenario_key(data['scenario']): raise ValueError('Select a scenario before saving calibration')
    if not isinstance(data['name'], str) or not data['name'].strip() or len(data['name']) > 128:
        raise ValueError('Give the calibration a name of at most 128 characters')
    anchors = data['anchors']
    if len(anchors) != 4: raise ValueError('A calibration needs four anchor records')
    for a in anchors:
        if type(a['placed']) is not bool: raise ValueError('Invalid calibration anchor')
        if any(not 0 <= v <= 1 for v in xy(a['screen'])): raise ValueError('Anchor is outside the screenshot')
        xy(a['world'])
    if all(a['placed'] for a in anchors): calibration([a['screen'] for a in anchors], [a['world'] for a in anchors])
    xy((data['height'], 0))
    distance = data.get('distance', 1000)
    if type(distance) not in (int, float) or not math.isfinite(distance) or not 0 < distance <= 10000:
        raise ValueError('Invalid engine ray distance')
    if data['mode'] not in {'CALIBRATED', 'SURFACE', 'HEIGHT', 'ENGINE'}: raise ValueError('Unknown screenshot picking mode')
    if data['camera'] is not None: camera_ray(data['camera'], data['size'], (.5, .5))
    if len(data['size']) != 2 or any(type(v) is not int or not 0 < v <= 65536 for v in data['size']):
        raise ValueError('Invalid screenshot dimensions')
    digest = data['sha256']
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise ValueError('Invalid screenshot fingerprint')
    if data['image'] != digest + Path(data['image']).suffix or Path(data['image']).suffix not in {'.png', '.tif', '.tiff', '.jpg', '.jpeg', '.bmp'}:
        raise ValueError('Invalid calibration image filename')
    return data


def read_calibration(project, identifier, scenario, *, verify_image=True):
    path = _profile_path(project, identifier)
    with path.open('rb') as stream: raw = stream.read(65537)
    if len(raw) > 65536: raise ValueError('Calibration profile exceeds 64 KiB')
    try: data = _profile(json.loads(raw))
    except (KeyError, TypeError, IndexError) as exc: raise ValueError('Malformed calibration profile') from exc
    if scenario_key(data['scenario']) != scenario_key(scenario): raise ValueError('Calibration belongs to a different scenario')
    image = path.parent / 'images' / data['image']
    if verify_image and image_digest(image) != data['sha256']: raise ValueError('The saved screenshot has changed; recalibrate it')
    return data, image


def list_calibrations(project, scenario):
    rows = []
    for path in sorted(calibration_folder(project).glob('*.json')):
        try: data, _ = read_calibration(project, path.stem, scenario, verify_image=False)
        except (OSError, ValueError): continue
        rows.append((path.stem, data['name']))
    return sorted(rows, key=lambda row: (row[1].casefold(), row[0]))


def save_calibration(project, scenario, name, image, size, anchors, *, camera=None, height=0, mode='CALIBRATED', distance=1000, identifier=''):
    """Save an editable profile and its own immutable, content-addressed image."""
    image = Path(image)
    digest = image_digest(image)
    data = _profile(dict(format='foundry-mantini-calibration', version=1, scenario=scenario_key(scenario),
                         name=name.strip(), image=digest+image.suffix.lower(), sha256=digest,
                         size=list(size), anchors=anchors, camera=camera, height=height, mode=mode, distance=distance))
    identifier = identifier or uuid.uuid4().hex
    path = _profile_path(project, identifier)
    if path.exists(): read_calibration(project, identifier, scenario, verify_image=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    saved_image = path.parent / 'images' / data['image']
    saved_image.parent.mkdir(exist_ok=True)
    temporary = path.with_name('.' + uuid.uuid4().hex + '.tmp')
    image_temporary = saved_image.with_name('.' + uuid.uuid4().hex + '.tmp')
    try:
        if not saved_image.exists():
            shutil.copyfile(image, image_temporary)
            if image_digest(image_temporary) != digest: raise ValueError('Screenshot changed while saving; try again')
            image_temporary.replace(saved_image)
        elif image_digest(saved_image) != digest: raise ValueError('The saved screenshot has changed; choose a new image')
        temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
        image_temporary.unlink(missing_ok=True)
    return identifier

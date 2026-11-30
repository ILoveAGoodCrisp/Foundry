"""Check reused model intermediates against the skeleton being exported."""
from pathlib import Path


def skeleton_signature(bones):
    """Ignore mesh/marker nodes and the synthetic world node, including its name."""
    frames = {
        index: bone for index, bone in enumerate(bones)
        if not bone['props'].get('bungie_frame_world')
        and 'bungie_frame_ID1' in bone['props'] and 'bungie_frame_ID2' in bone['props']
    }
    result = {}
    for index, bone in frames.items():
        parent = bone['parent']
        visited = {index}
        while parent != -1:
            if not 0 <= parent < len(bones) or parent in visited:
                raise ValueError(f"Invalid skeleton hierarchy at bone '{bone['name']}'")
            visited.add(parent)
            if parent in frames:
                break
            parent = bones[parent]['parent']
        name = bone['name']
        if name in result:
            raise ValueError(f"Duplicate skeleton bone name '{name}'")
        props = bone['props']
        # Granny metadata may expose the same 32-bit ID as signed or unsigned.
        frame_id = tuple(int(props[key]) & 0xFFFFFFFF for key in ('bungie_frame_ID1', 'bungie_frame_ID2'))
        result[name] = (frame_id, frames[parent]['name'] if parent in frames else None)
    return result


def skeleton_difference(expected, actual):
    """Describe concrete incompatibilities; file age alone does not imply staleness."""
    shared = expected.keys() & actual.keys()
    different_ids = sorted((name for name in shared if expected[name][0] != actual[name][0]),
                           key=lambda name: (expected[name][1] is not None, name))
    different_parents = sorted(name for name in shared if expected[name][1] != actual[name][1])
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    reasons = []
    for names, description in ((different_ids, 'different bone IDs'),
                               (different_parents, 'different parents'),
                               (missing, 'missing bones'), (extra, 'extra bones')):
        if names:
            reasons.append(f"{description}: {len(names)} (for example '{names[0]}')")
    return '; '.join(reasons)


class ReusedSkeletonChecker:
    def __init__(self, bones, dll_path, *, reader_factory=None):
        self.bones = bones
        self.expected = None
        self.dll_path = dll_path
        self.reader_factory = reader_factory
        self.reader = None

    def check(self, path, component, permutation):
        path = Path(path)
        label = component.title()
        identity = f"{label} data for permutation '{permutation}' ({path})"
        remedy = f"Enable {label} and All Permutations, then export again."
        try:
            if self.expected is None:
                self.expected = skeleton_signature(self.bones)
            if not self.expected:
                return None
            if not path.is_file():
                return f"Reused {identity} is missing. {remedy}"
            if self.reader is None:
                factory = self.reader_factory
                if factory is not None:
                    self.reader = factory(self.dll_path)
                else:
                    from ..granny_import.native import NativeDecompressor, arm64_platform
                    if arm64_platform():
                        from ..granny_import import GrannyReader
                        self.reader = GrannyReader(decompress=NativeDecompressor(self.dll_path))
                    else:
                        from ..granny.reader import GrannyReader
                        self.reader = GrannyReader(self.dll_path)
            signatures = [skeleton_signature(skeleton['bones'])
                          for skeleton in self.reader.read_skeletons(path)]
            signatures = [signature for signature in signatures if signature]
            if not signatures:
                difference = 'no exported skeleton bones were found'
            else:
                difference = next((reason for signature in signatures
                                   if (reason := skeleton_difference(self.expected, signature))), '')
        except Exception as error:
            # This diagnostic must not turn a partial export into a hard failure.
            return f"Could not verify reused {identity}: {error}. {remedy}"
        if difference:
            return (f"Reusing stale {identity}: its skeleton does not match the current export "
                    f"({difference}). Mixing these files can cause duplicate root nodes or incorrect bone bindings. "
                    f"{remedy}")
        return None

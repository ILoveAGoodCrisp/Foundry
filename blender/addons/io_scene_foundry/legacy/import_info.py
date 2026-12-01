"""Select the export hierarchy retained in embedded authoring sources."""
from hashlib import sha1
from pathlib import PureWindowsPath
import re

BSP_TAG_KINDS = frozenset({'scenario_structure_bsp', 'structure_design', 'prefab'})
MODEL_TAG_KINDS = frozenset({'render_model', 'collision_model', 'physics_model',
                           'model', 'gbxmodel', 'sky', 'particle_model', 'decorator_set'})
FRAME_PREFIXES = ('frame_', 'frame ', 'bip_', 'bip ', 'b_', 'b ')


def ass_instance_scope(name):
    """Return the compiled instance name and its explicit ASS membership."""
    match = re.match(r'^%\((\S+)\s+(\S+)\)(.*)$', name)
    if match is None:
        return name, None
    return '%' + match[3].strip(), dict(region=match[2], permutations=[match[1]])


def model_instance_scopes(placements, regions):
    """Resolve compiled indices to names before importing an authoring scene.

    A membership in multiple regions is shared, as in native render-model
    import. A single region uses the existing editable include-list properties.
    No compiled tag blocks are retained on Blender objects.
    """
    memberships = {}
    for region in regions:
        for permutation in region.permutations:
            for index in permutation.instance_indices:
                memberships.setdefault(index, {}).setdefault(region.name, []).append(permutation.name)
    scopes = {}
    for placement in placements:
        membership = memberships.get(placement.index, {})
        scope = None
        if len(membership) == 1:
            region, permutations = next(iter(membership.items()))
            scope = dict(region=region, permutations=permutations)
        scopes[placement.name.casefold()] = scope
    return scopes


def shader_alias_path(value):
    """Stable H3/ODST source identity, shared by export and embedded-source import."""
    path = PureWindowsPath(value)
    digest = sha1(str(path).casefold().encode('utf-8')).hexdigest()[:16]
    # End in a letter: Tool can strip trailing material-instance digits.
    return path.with_name(f'foundry_{digest}_s{path.suffix.lower()}')


def add_shader_path(paths, reference, game, *, include_aliases=False):
    name, path = reference.ShortName.casefold(), reference.RelativePathWithExtension
    paths[name] = path if paths.get(name, path) == path else ''
    if include_aliases and game in {'halo3', 'halo3odst'}:
        # The saved tag references originals, while its embedded ASS/JMS can
        # still name the distinct aliases used during compilation.
        paths[shader_alias_path(path).stem] = path


def bsp_shader_paths(document, *, include_aliases=False):
    """Include collision-only shaders absent from the BSP's render materials."""
    field_name = 'shader' if document.game == 'halo2' else 'render method'
    paths = {}
    for block_name in ('materials', 'collision materials'):
        for element in document.block(document.tag.root(), block_name):
            if document.game == 'halo2' and block_name == 'collision materials':
                reference = (document.reference(element, 'new shader')
                             or document.reference(element, 'old shader'))
            else:
                reference = document.reference(element, field_name)
            if reference is None:
                continue
            add_shader_path(paths, reference, document.game, include_aliases=include_aliases)
    return paths


def bsp_game_object_paths(document):
    """Retain ASS BSP reference types even when their target tags are absent."""
    if document.game not in {'halo2', 'halo3', 'halo3odst'}:
        return ()
    return tuple(reference.RelativePathWithExtension
                 for element in document.block(document.tag.root(), 'environment object palette')
                 if (reference := document.reference(element, 'definition')) is not None)


def main_frame_scope(names, parents, order, identifiers=None):
    """Return the main frame's descendants, excluding scene wrappers and guides.

    ASS exporters can add several sentinel frames above the actual export frame.
    Their transforms still contribute to world matrices, but their other children
    are outside the asset. Files without any frame include every scene root.
    """
    frames = {i for i in order if names[i].casefold() == 'frame'
              or names[i].casefold().startswith(FRAME_PREFIXES)}
    authored = frames if identifiers is None else {i for i in frames if identifiers[i] != -1}
    candidates = authored or frames
    has_frame_ancestor = {}
    roots = []
    for i in order:
        parent = parents[i]
        has_frame_ancestor[i] = parent in candidates or has_frame_ancestor.get(parent, False)
        if i in candidates and not has_frame_ancestor[i]:
            roots.append(i)
    if not roots:
        roots = [i for i in order if parents[i] == -1]
    if not roots:
        return None
    selected_roots = set(roots[:1] if candidates else roots)
    included = set()
    for i in order:
        if i in selected_roots or parents[i] in included:
            included.add(i)
    return included

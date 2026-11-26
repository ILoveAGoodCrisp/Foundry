"""Name-based context for Reach markers that refer to empty permutations."""
from pathlib import Path

from ..tags.backend import TagDocument


def region_permutations(tags_root, template, destination=None):
    """Read names only, with an explicit in-project template as the gate.

    Saved scenes may still use exclusion lists. Existing destination names are
    included so manually added permutations retain their marker coverage. This
    does not restore marker blocks or change authored object properties.
    """
    if not template or not str(template).strip():
        return {}
    tags_root = Path(tags_root).resolve()

    def resolve(path):
        path = (tags_root / Path(str(path).strip('"'))).resolve()
        try:
            path.relative_to(tags_root)
        except ValueError:
            return None
        return path if path.is_file() else None

    template = resolve(template)
    if template is None:
        return {}
    paths = [template]
    if destination:
        destination = resolve(destination)
        if destination is not None and destination != template:
            paths.append(destination)
    regions = {}
    for path in paths:
        with TagDocument(path, tags_root=tags_root, game='reach', must_exist=True) as render:
            for region in render.block(render.tag.root(), 'regions'):
                names = regions.setdefault(str(render.value(region, 'name')), {})
                for permutation in render.block(region, 'permutations'):
                    empty = (int(render.value(permutation, 'mesh index')) < 0
                             or not int(render.value(permutation, 'mesh count')))
                    names.setdefault(str(render.value(permutation, 'name')), empty)
    return regions


def effective_scope(mode, listed, known):
    """Return an equivalent explicit scope when excluded names hide empties."""
    listed = set(listed)
    if mode == 'exclude' and known:
        included = set(known) - listed
        if any(known[name] for name in included):
            return 'include', included
    return mode, listed

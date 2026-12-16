"""Find missing sound references in an asset's existing tags."""
from pathlib import Path

from .backend import PROFILES, TagDocument, group_names, read_only_tags


SOUND_OWNERS = {"effect", "particle", "sound_looping", "sound_combiner", "dialogue"}


def tag_references(struct):
    if struct is None:
        return
    for field in struct.fields():
        if field.type_name == "tag reference":
            value = field.value
            if value and value[1]:
                yield value
        elif field.type_name == "struct":
            yield from tag_references(field.as_struct())
        elif field.type_name in {"block", "array"}:
            rows = field.as_block() if field.type_name == "block" else field.as_array()
            for row in rows if rows is not None else ():
                yield from tag_references(row)


def asset_tags(project, asset):
    if not asset.parent.is_dir():
        return set()
    groups = group_names(Path(__file__).parent / "definitions" / PROFILES[project.game] / "_meta.json")
    extensions = {"." + name for name in groups.values() if name != "sound"}
    return {path for path in asset.parent.iterdir()
            if path.stem.casefold() == asset.name.casefold() and path.suffix.lower() in extensions and path.is_file()}


def report_missing_sounds(project, asset, additional_tags=(), *, cancel_requested=None):
    root = Path(project.tags_directory).resolve()
    definitions = Path(__file__).parent / "definitions" / PROFILES[project.game]
    groups = group_names(definitions / "_meta.json")
    extensions = {"." + name for name in groups.values() if name != "sound"}
    tags = set(additional_tags) | asset_tags(project, asset)
    if not tags:
        return {}
    from blam_tags import BlamTagsError
    missing, visited = {}, set()
    while tags:
        if cancel_requested is not None and cancel_requested():
            raise KeyboardInterrupt
        path = tags.pop().resolve()
        if path in visited or path.suffix.lower() not in extensions or not path.is_relative_to(root):
            continue
        visited.add(path)
        try:
            with read_only_tags(), TagDocument(path, tags_root=root, game=project.game, must_exist=True) as document:
                sounds = set()
                for code, name in tag_references(document.tag.root()):
                    extension = groups.get(document.api.format_group_tag(code).rstrip())
                    if extension != "sound" and extension not in SOUND_OWNERS:
                        continue
                    relative = Path(name + "." + extension)
                    if relative.anchor or ".." in relative.parts:
                        continue
                    dependency = root / relative
                    if extension == "sound":
                        if not dependency.is_file():
                            sounds.add(relative)
                    elif dependency.is_file():
                        tags.add(dependency)
                if sounds:
                    missing[path.relative_to(root)] = sorted(sounds)
        except (BlamTagsError, OSError, RuntimeError, TypeError, ValueError):
            # Some classic tag groups have no readable schema.
            continue
    if missing:
        print("\nSound tags to recreate")
        for owner, sounds in sorted(missing.items()):
            print(f"  {owner}")
            for sound in sounds:
                print(f"    {sound}")
    return missing

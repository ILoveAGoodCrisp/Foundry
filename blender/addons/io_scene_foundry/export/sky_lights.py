"""Keep classic sky light metadata associated with persistent Blender lights."""
import json
from pathlib import Path
from uuid import uuid4

from ..exceptions import ExportCancelled
from ..tags.sky import SkyDocument


class ClassicSkyLights:
    """The data-side manifest maps tag rows after removals or reordering.

    Source indices alone cannot identify rows after the first deletion. Keep
    this mapping beside the asset sources, so saving/reopening Blender and
    repeated exports still preserve edits made directly to the output tag.
    """

    def __init__(self, destination, asset_path, asset_name, template, suns, *, seeded=False):
        self.path = Path(asset_path, asset_name + '.sky_lights.json')
        self.destination = Path(destination)
        self.template = template
        self.suns = suns
        self.ids = []
        self.previous = None
        if self.path.is_file() and self.destination.is_file() and not seeded:
            try:
                saved = json.loads(self.path.read_text(encoding='utf-8'))
                if (saved['version'] != 1 or saved['tag'] != self.destination.name
                        or not isinstance(saved['lights'], list)
                        or any(not isinstance(i, str) for i in saved['lights'])
                        or len(set(saved['lights'])) != len(saved['lights'])):
                    raise ValueError('invalid light identities')
                self.previous = saved['lights']
            except (ValueError, KeyError, TypeError) as exc:
                raise ExportCancelled(f'Cannot read sky light identities in {self.path}: {exc}') from exc
        for sun in suns:
            ob = getattr(sun, 'ob', sun)
            identity = ob.get('foundry_sky_light_id')
            if not identity or identity in self.ids:
                identity = uuid4().hex
                ob['foundry_sky_light_id'] = identity
            self.ids.append(identity)

    @property
    def managed(self):
        # Imported assets own their light list, including deletion of every sun.
        # Older, manually authored skies with no Blender suns retain tag lights.
        return bool(self.suns or self.template or self.previous is not None)

    def templates(self, tag):
        block = tag.block(tag.tag.root(), 'lights')
        if self.previous is not None and len(self.previous) != len(block):
            raise ExportCancelled('Sky light count changed outside Blender; restore the output '
                                  'light list before exporting so its metadata can be matched safely')
        existing = {identity: block.snapshot(index)
                    for index, identity in enumerate(self.previous or [])}
        sources = {}
        result = []
        for position, (sun, identity) in enumerate(zip(self.suns, self.ids)):
            if identity in existing:
                result.append(existing[identity])
                continue
            ob = getattr(sun, 'ob', sun)
            source = ob.get('foundry_sky_light_source', '')
            index = ob.get('foundry_sky_light_index', -1)
            same_source = source.replace('/', '\\').casefold() == self.template.replace('/', '\\').casefold()
            # First export of an existing or freshly seeded tag retains its rows.
            if self.previous is None and ((source and same_source) or (not source and not self.template)):
                old_index = index if source else position
                if 0 <= old_index < len(block):
                    result.append(block.snapshot(old_index))
                    continue
            # Clearing an H2 sky template on a fresh asset requests defaults,
            # including light metadata. Previously exported rows still belong
            # to their Blender lights and retain edits made in the output tag.
            if source and index >= 0 and (tag.game == 'halo1' or self.template):
                if source not in sources:
                    with SkyDocument(source, tags_root=tag.tags_root, game=tag.game, must_exist=True) as original:
                        original_block = original.block(original.tag.root(), 'lights')
                        sources[source] = [original_block.snapshot(i) for i in range(len(original_block))]
                if index >= len(sources[source]):
                    raise ExportCancelled(f'Source sky light {index + 1} is missing from {source}')
                result.append(sources[source][index])
            else:
                result.append(None)
        return result

    def save(self):
        if self.managed:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + '.tmp')
            temporary.write_text(json.dumps(dict(version=1, tag=self.destination.name,
                                                 lights=self.ids), indent=2) + '\n', encoding='utf-8')
            temporary.replace(self.path)


# Retain the name used by earlier standalone sky verification scripts.
Halo1SkyLights = ClassicSkyLights

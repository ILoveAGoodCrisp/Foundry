"""Blender-facing object metadata wrapper."""
from .blender import BlenderTag
from .object import ObjectDocument


class ObjectTag(BlenderTag, ObjectDocument):
    def __init__(self, path='', *, tag_must_exist=False, **kwargs):
        super().__init__(path, tag_must_exist=tag_must_exist, **kwargs)

    def read_object_functions(self):
        from .. import utils
        from .connected_material import Function, GameFunctionType, game_functions
        from .function_driver import Halo1Function

        result = {}
        if self.game == 'halo1':
            object_struct = self.object_struct()
            inputs = self.get_halo1_function_inputs()
            inputs = {name: source.replace(' ', '_') if source.replace(' ', '_') in game_functions
                      else source for name, source in inputs.items()}
            for index, element in enumerate(self.block(object_struct, 'functions')):
                if index >= 4:
                    break
                name = f'{chr(97 + index)} out'
                function = Halo1Function.read(self, element, inputs)
                result[name] = function
                usage = str(self.value(element, 'usage')).strip()
                if usage and usage != name:
                    result[usage] = function
            return result
        for element in self.block(self.object_struct(), 'functions'):
            name = self.value(element, 'export name')
            builtin = game_functions.get(name)
            if (not name.strip() or name == self.value(element, 'import name')
                    or (builtin is not None and builtin.function_type != GameFunctionType.OBJECT)):
                continue
            try:
                function = Function()
                function.from_native_object(self, element)
            except ValueError as exc:
                utils.print_warning(f'{self.path}: could not read object function {name!r} ({exc})')
                continue
            result[name] = function
        return result

    def attachments_to_blender(self, armature, markers, parent_collection):
        records = [record for record in self.get_attachments()
                   if record.reference is not None
                   and record.reference.Extension in {'light', 'cheap_light'}
                   and self.path_exists(record.reference)]
        if not records:
            return []

        import bpy
        from math import radians
        from mathutils import Matrix
        from types import SimpleNamespace
        from .. import utils
        from .. import import_transform
        from .light import LightTag
        from .cheap_light import CheapLightTag

        collection = bpy.data.collections.new(f'{self.tag_path.ShortName}_attachments')
        collection.nwo.type = 'exclude'
        parent_collection.children.link(collection)
        attachments = []
        for record in records:
            matching_markers = [marker for marker in markers
                                if marker.nwo.marker_model_group.strip().casefold()
                                == record.marker.strip().casefold()]
            if not matching_markers:
                utils.print_warning(
                    f'{self.tag_path.ShortName}: skipped {record.reference.RelativePathWithExtension}: '
                    f'no imported marker matched attachment group {record.marker!r}')
                continue
            attachment = SimpleNamespace(
                function_names={name for name in
                                (record.primary_scale, record.secondary_scale) if name},
                objects=[], armature=armature)
            cls = LightTag if record.reference.Extension == 'light' else CheapLightTag
            with cls(path=record.reference, tag_must_exist=True) as light:
                data = light.to_blender(
                    record.primary_scale, record.secondary_scale, attachment)
            if data is None:
                continue
            for marker in matching_markers:
                ob = bpy.data.objects.new(data.name, data)
                if self.corinth:
                    from ..rendering.corinth_lighting import configure_object
                    configure_object(ob)
                collection.objects.link(ob)
                ob.parent = marker
                ob.parent_type = 'OBJECT'
                if ob.type == 'LIGHT':
                    # Halo lights emit along marker +X; Blender lights emit
                    # along local -Z. This is a marker-local transform, so do
                    # not apply the Blender-to-Halo world rotation again.
                    local_rotation = Matrix.Rotation(radians(-90.0), 4, 'Y')
                    local_rotation = import_transform.rotation_matrix() @ local_rotation
                    ob.matrix_basis = utils.halo_transforms_matrix(local_rotation, rotation=0)
                    ob.scale *= (1 / 0.03048) * import_transform.scale_factor()
                attachment.objects.append(ob)
                if self.game == 'halo2' and ob.type == 'LIGHT' and cls is LightTag:
                    from .halo2_light import configure_object
                    companion = configure_object(ob, collection)
                    if companion is not None:
                        attachment.objects.append(companion)
            attachments.append(attachment)
        if not attachments:
            bpy.data.collections.remove(collection)
        return attachments

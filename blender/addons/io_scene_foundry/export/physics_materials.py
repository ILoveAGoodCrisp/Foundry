"""Local physics material bindings, independent of global surface materials."""
from pathlib import Path
import xml.etree.ElementTree as ET

from ..exceptions import ExportCancelled
from ..tags.backend import read_only_tags
from ..tags.physics import PhysicsDocument


def normalized(name):
    return name.strip().replace(' ', '_')


def collect_material(materials, nwo):
    """Return the Tool binding and retain only explicit Blender authoring data."""
    alias = normalized(nwo.physics_material_name)
    if not alias:
        return normalized(nwo.global_material)
    global_material = normalized(nwo.global_material)
    override = nwo.physics_material_override_global
    previous = materials.get(alias)
    if previous is not None and previous[0] != global_material:
        raise ExportCancelled(f'Physics material "{alias}" has conflicting global materials. '
                              'Use a different physics material name for each assignment')
    materials[alias] = (global_material, override or previous is not None and previous[1])
    return alias


def write_materials(metadata, materials):
    if not materials:
        return
    element = ET.SubElement(metadata, 'FoundryPhysicsMaterials')
    for alias, (global_material, override) in sorted(materials.items()):
        ET.SubElement(element, 'Material', Name=alias, GlobalMaterial=global_material,
                      OverrideGlobalMaterial='true' if override else 'false')


class PhysicsMaterials:
    """Let existing/template tag settings win unless Blender explicitly overrides them."""
    def __init__(self, path, tags_root, sidecar):
        self.path, self.tags_root = Path(path), tags_root
        self.materials = {}
        self.previous = {}
        tree = ET.parse(sidecar)
        if not any(element.get('Type') == 'physics_model' and element.find('ContentNetwork') is not None
                   for element in tree.iter('ContentObject')):
            return
        for element in tree.findall('./FoundryPhysicsMaterials/Material'):
            alias = element.get('Name', '')
            assignment = (element.get('GlobalMaterial', ''), element.get('OverrideGlobalMaterial') == 'true')
            if not alias or alias in self.materials:
                raise ExportCancelled('Invalid or duplicate physics material identity in sidecar')
            self.materials[alias] = assignment
        if self.materials and self.path.is_file():
            with read_only_tags(), PhysicsDocument(self.path, tags_root=tags_root, game='reach', must_exist=True) as document:
                self.previous = {document.value(row, 'name'): document.value(row, 'global material name')
                                 for row in document.block(document.tag.root(), 'materials')}

    def apply(self):
        if not self.materials or not self.path.is_file():
            return
        with PhysicsDocument(self.path, tags_root=self.tags_root, game='reach', must_exist=True) as document:
            for row in document.block(document.tag.root(), 'materials'):
                alias = document.value(row, 'name')
                if alias not in self.materials:
                    continue
                global_material, override = self.materials[alias]
                if not override and alias in self.previous:
                    assignment = self.previous[alias]  # Includes intentional tag clears.
                else:
                    # An empty Blender assignment means the default surface,
                    # while an empty tag override means "use the local name".
                    assignment = global_material or 'default'
                    if assignment == alias:
                        assignment = ''
                field = document.required_field(row, 'global material name')
                if field.value != assignment:
                    field.set(assignment)
                    document.tag_has_changes = True

"""Repair bundled normal groups using Blender 5.2+ in background mode.

Normal reconstruction preserves the bitmap's orientation. Only Normal Map
nodes select DirectX/OpenGL; the old Normal Flip input is no longer needed.
Run with: blender -b --factory-startup --python blender/repair_normal_conventions.py
"""
from pathlib import Path
import bpy


def repair_normalizer(tree):
    """Keep XY decoding, Z reconstruction and normalization; remove Y flipping."""
    green = tree.nodes.get('Math.108')
    combine = tree.nodes.get('Combine XYZ.004')
    if green is None or combine is None:
        raise ValueError(f'Unrecognized normalizer: {tree.name}')
    separate = tree.nodes.get('Separate XYZ.001') or tree.nodes.get('Separate Color')
    tree.links.new(separate.outputs[1], green.inputs[0])
    tree.links.new(green.outputs[0], combine.inputs['Y'])
    for name in ('Math.111', 'Math.112', 'Mix'):
        node = tree.nodes.get(name)
        if node is not None:
            tree.nodes.remove(node)
    for item in list(tree.interface.items_tree):
        if item.item_type == 'SOCKET' and item.in_out == 'INPUT' and item.name == 'Normal Flip':
            tree.interface.remove(item)


def main():
    root = Path(__file__).resolve().parent / 'addons/io_scene_foundry/blends'
    for library in ('h2', 'h3', 'reach', 'h4', 'h2amp'):
        path = root / f'{library}_nodes.blend'
        bpy.ops.wm.open_mainfile(filepath=str(path))
        count = 0
        for tree in bpy.data.node_groups:
            if 'norm normalize' in tree.name.casefold():
                repair_normalizer(tree)
                count += 1
            if library in {'h2', 'h3', 'reach'}:
                for node in tree.nodes:
                    if node.type == 'NORMAL_MAP' and node.space == 'TANGENT':
                        node.convention = 'DIRECTX'
        bpy.context.preferences.filepaths.save_version = 0
        bpy.ops.wm.save_as_mainfile(filepath=str(path), compress=True)
        print(f'Repaired {library}: {count} normal reconstruction groups', flush=True)


if __name__ == '__main__':
    main()

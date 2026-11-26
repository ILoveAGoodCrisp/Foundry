"""Reapply Reach decorator types using the stored placement frame."""
from concurrent.futures import CancelledError
from dataclasses import replace
from math import pi

import numpy as np

from . import scenario_decorator_points as points
from .scenario_decorator_brush import scope_rows, _settings


FIELDS = ('hover', 'orientation', 'scale', 'motion', 'color', 'ground')


def quaternion_product(a, b):
    av, aw = a[:, :3], a[:, 3:]
    bv, bw = b[:, :3], b[:, 3:]
    return np.column_stack((aw * bv + bw * av + np.cross(av, bv),
                            (aw * bw)[:, 0] - np.sum(av * bv, axis=1)))


def orientations(settings, normals, draws):
    """B1BBB0 applies roll, tilt, normal alignment and the optional slope alignment."""
    roll = pi * draws[:, 0] if settings.flags & 2 else np.zeros(len(draws))
    rotation = np.column_stack((np.zeros((len(draws), 2)), np.sin(roll), np.cos(roll)))
    if settings.tilt != (0., 0.):
        half = np.radians(settings.tilt[0] + draws[:, 1] * (settings.tilt[1] - settings.tilt[0])) * .5
        angle = draws[:, 2] * (2 * pi)
        tilt = np.column_stack((np.cos(angle) * np.sin(half), np.sin(angle) * np.sin(half),
                                np.zeros(len(draws)), np.cos(half)))
        rotation = quaternion_product(tilt, rotation)
    if settings.flags & 8:
        up = normals
    elif settings.flags & 16:
        height = 2 * draws[:, 3] - 1
        arc = 2 * pi * draws[:, 4]
        radial = np.sqrt(np.maximum(0., 1 - height * height))
        up = np.column_stack((np.cos(arc) * radial, np.sin(arc) * radial, height))
    else:
        up = np.tile((0., 0., 1.), (len(draws), 1))
    align = np.column_stack((-up[:, 1], up[:, 0], np.zeros(len(up)), 1 + up[:, 2]))
    align[up[:, 2] < -.999999] = (1., 0., 0., 0.)
    align /= np.linalg.norm(align, axis=1, keepdims=True)
    rotation = quaternion_product(align, rotation)
    if settings.flags & 4:
        up = points.rotate(rotation, (0., 0., 1.))
        sloped = np.abs(up[:, 2]) < .999
        normals = up[sloped]
        downhill = normals * normals[:, 2:3] - (0., 0., 1.)
        right = points.rotate(rotation[sloped], (1., 0., 0.))
        turn = .5 * np.arctan2(np.sum(normals * np.cross(right, downhill), axis=1),
                               np.sum(right * downhill, axis=1))
        delta = np.column_stack((normals * np.sin(turn)[:, None], np.cos(turn)))
        rotation[sloped] = quaternion_product(delta, rotation[sloped])
    return rotation / np.linalg.norm(rotation, axis=1, keepdims=True)


def apply_types(update, types, flags, inverse_frame, random, *, global_up=False, scale_multiplier=1., cancel=None):
    if not flags:return
    kinds = update['info'][:, 0]
    # Assign draws in source order so a seeded operation stays repeatable.
    draws = random.random((len(update), 14))
    multipliers = np.broadcast_to(scale_multiplier, kinds.shape)
    for kind in np.unique(kinds):
        if cancel is not None and cancel.is_set():raise CancelledError()
        if kind >= len(types) or not types[kind].valid:continue
        settings = types[kind].brush
        _settings(settings)
        mask = kinds == kind
        rows, u = update[mask], draws[mask]
        if flags & 3:
            # Sapien reads the stored fields directly, including legacy rows
            # whose generated pose reused normal.x for pre-frame scale.
            normals = rows['normal'].astype(np.float64)
            length = np.linalg.norm(normals, axis=1)
            reset = ~np.isfinite(length) | (length < 1e-6)
            normals[reset] = points.rotate(rows['rotation'][reset], (0., 0., 1.))
            length = np.linalg.norm(normals, axis=1, keepdims=True)
            if np.any(~np.isfinite(length) | (length < 1e-6)):
                raise ValueError('Restore invalid decorator orientations before reapplying type settings.')
            normals /= length
        if flags & 1:
            hover = settings.hover[0] + u[:, 0] * (settings.hover[1] - settings.hover[0])
            rows['position'] = rows['origin'] + (normals @ inverse_frame.T) * hover[:, None]
        if flags & 2:
            if global_up:
                settings=replace(settings,flags=settings.flags&~24)
            rows['rotation'] = orientations(settings, normals, u[:, 1:6])
        if flags & 4:
            scale = settings.scale[0] + u[:, 6] * (settings.scale[1] - settings.scale[0])
            rows['scale'] = np.maximum(1e-5, scale * multipliers[mask])
        if flags & 8:
            wind = settings.wind[0] + u[:, 7:11] * (settings.wind[1] - settings.wind[0])
            motion = np.where((wind[:, 0] > 0) & (wind[:, 1] >= 1), 1., np.where(wind[:, 2] > 0, wind[:, 3], 0.))
            rows['info'][:, 1] = np.clip(motion * 255, 0, 255).astype(np.uint8)
        if flags & 16:
            w = u[:, 11:13].copy()
            reflect = w.sum(axis=1) > 1
            w[reflect] = 1 - w[reflect]
            weights = np.column_stack((w, 1 - w.sum(axis=1)))
            rows['tint'] = weights @ np.asarray(settings.colors)
        if flags & 32:
            ground = settings.ground[0] + u[:, 13] * (settings.ground[1] - settings.ground[0])
            rows['info'][:, 2] = (np.clip(ground, 0, 1) * 255).astype(np.uint8)
        update[mask] = rows


def apply(cat, samples, metadata, radius, sets, *, shape='FLAT', entire_scope=False,
          flags=63, seed=0, selected=None, cancel=None):
    """Compute one draft; selection or shaped strokes use the same property updates."""
    if flags & ~63:raise ValueError('Use valid decorator type settings.')
    if not flags or (not samples and not selected):return cat
    inverse_frame=None
    if flags & 1:
        basis=points.frame(cat.group)[1]
        if not np.isfinite(basis).all() or abs(np.linalg.det(basis))<1e-10:
            raise ValueError('Restore an invertible decorator reference frame before reapplying hover.')
        inverse_frame=np.linalg.inv(basis)
    random=np.random.default_rng(seed)
    result={}
    for row,data,hit in scope_rows(cat,samples,metadata,radius,sets,shape=shape,entire_scope=entire_scope,selected=selected,cancel=cancel):
        update=data[hit].copy()
        apply_types(update,metadata[row.uid],flags,inverse_frame,random,cancel=cancel)
        changed = (data[hit].view(np.uint8).reshape(-1, points.WIRE.itemsize)
                   != update.view(np.uint8).reshape(-1, points.WIRE.itemsize)).any(axis=1)
        if changed.any():
            packed = np.frombuffer(row.rows, dtype=points.WIRE).copy()
            packed[hit[changed]] = update[changed]
            result[row.uid] = replace(row, rows=packed.tobytes())
    return replace(cat,sets=tuple(result.get(row.uid,row) for row in cat.sets))

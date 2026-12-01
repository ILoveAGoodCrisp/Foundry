"""Commands shared by normal lightmapping and detached Reach BSP review."""
from pathlib import PureWindowsPath


def steps(scenario, bsp, quality, light_group, job, *, reach):
    blob = str(PureWindowsPath('faux', job))
    yield 'Syncing lightmap inputs', ('faux_data_sync', scenario, bsp)
    group = light_group if reach else light_group or 'all'
    begin = ('faux_farm_begin', scenario, bsp, group, quality, job)
    yield 'Preparing the lightmap', (*begin, 'true') if reach else begin
    yield 'Direct illumination', 'dillum'
    yield 'Casting photons', 'pcast'
    if reach:
        yield 'Extended illumination', 'radest_extillum'
    else:
        yield 'Estimating radiance', 'radest'
        yield 'Extended illumination', 'extillum'
    yield 'Final gather', 'fgather'
    yield 'Finalizing the lightmap', ('faux_farm_finish', blob)
    if reach:
        yield 'Organizing analytical lights', ('faux-reorganize-mesh-for-analytical-lights', scenario, bsp)
        yield 'Building lightmap textures', ('faux-build-vmf-textures-from-quadratic', scenario, bsp, 'true', 'true')
    else:
        yield 'Building lightmap textures', ('faux-build-linear-textures-with-intensity-from-quadratic', scenario, bsp)
        yield 'Compressing lightmap textures', ('faux-compress-scenario-bitmaps-dxt5', scenario, bsp)
        yield 'Merging lightmap textures', ('faux-farm-compression-merge', scenario, bsp)


def worker(blob, stage, index, count):
    return 'faux_farm_' + stage, blob, str(index), str(count)


def merge(blob, stage, count):
    return 'faux_farm_' + stage + '_merge', blob, str(count)

"""Stable generated indices while a Reach encounter is running.

Retired indices are reserved for their Blender identity until Live View is
reloaded. Save writes only authored rows, so these slots never enter the tag.
"""
def allocate(previous, rows, count):
    result=dict(previous)
    for cue in rows:
        if cue.uid in result:
            if result[cue.uid][0]!=cue.kind:raise ValueError('A cue cannot change type in place.')
            continue
        if count>=256:
            raise ValueError('Live cue slots are full. Save Scenario Tag and reload Live View to reclaim deleted slots.')
        result[cue.uid]=(cue.kind,count);count+=1
    return result,count

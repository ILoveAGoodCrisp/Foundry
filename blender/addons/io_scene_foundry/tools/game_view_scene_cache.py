"""Reuse validated scene samples until identity, coordinates or evaluated pose change."""
from dataclasses import replace


class SceneCache:
    def __init__(self):
        self.candidates={}
        self.samples={}
        self.changed = {}
        self.next_sweep = 0.0

    @staticmethod
    def identity(ob,game):
        props=ob.nwo
        return (game,ob.name,ob.as_pointer(),props.marker_type,
                props.marker_game_instance_tag_name,props.scenario_object_unique_name,
                props.scenario_object_identifier,props.scenario_object_source_scenario,
                props.get('game_view_use_identifier',False))

    def candidate(self,ob,game):
        from .game_view import candidate
        key=self.identity(ob,game);uid=ob.session_uid
        previous=self.candidates.get(uid)
        if previous is None or previous[0]!=key:
            previous=key,candidate(ob,game)
            self.candidates[uid]=previous
        return previous[1]

    def sample(self,context,ob,game,handle,graph,coordinates):
        from .haloscript_transform import sample
        key=self.identity(ob,game),handle,coordinates
        uid=ob.session_uid
        matrix=ob.evaluated_get(graph).matrix_world.copy()
        previous=self.samples.get(uid)
        if previous is not None and previous[0]==key and previous[1]==matrix:return previous[2]
        value=replace(sample(context,ob=ob,selected_only=False,matrix=matrix,game=game),expected_handle=handle)
        self.samples[uid]=key,matrix,value
        return value

    def retain(self,objects):
        valid=set(objects)
        if len(self.candidates)>len(valid):self.candidates={k:v for k,v in self.candidates.items() if k in valid}
        if len(self.samples)>len(valid):self.samples={k:v for k,v in self.samples.items() if k in valid}

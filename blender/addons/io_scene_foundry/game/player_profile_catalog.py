"""Saved appearances resolved by name against the current game's source tags.

The packaged item names supply labels only. No MCC installation or save is
needed: available pieces and native indices always come from the editing kit.
"""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re

from . import tagtest_profiles as profiles
from .mcc_launch_profile import Appearance, ODST_COLORS

LABELS = {'halo1':'Halo 1', 'halo2':'Halo 2', 'halo3':'Halo 3', 'halo3odst':'ODST',
          'reach':'Reach', 'halo4':'Halo 4', 'halo2a':'Halo 2 Anniversary'}
BODY_ITEMS = ((profiles.DEFAULT, 'Game Default', 'Keep the game\'s character'),
    ('SPARTAN_MALE', 'Spartan', ''), ('SPARTAN_FEMALE', 'Female Spartan', ''), ('ELITE', 'Elite', ''))
CLASSIC_COLORS = ('White','Black','Red','Blue','Gray','Yellow','Green','Pink','Purple',
                  'Cyan','Cobalt','Orange','Teal','Sage','Brown','Tan','Maroon','Salmon')
H3_KEYS = {'helmet':'helmet', 'head':'elite_helmet', 'leftshoulder':'left_shoulder',
    'rightshoulder':'right_shoulder','chest':'chest','arms':'arms','legs':'legs',
    'techsuit':'techsuit','body':'elite_body','backpack':'backpack'}
AREA_LABELS = {'helmet':'Helmet','left_shoulder':'Left Shoulder','right_shoulder':'Right Shoulder',
    'chest':'Chest','arms':'Arms','legs':'Legs','techsuit':'Techsuit','backpack':'Backpack',
    'elite_helmet':'Elite Helmet','elite_left_shoulder':'Elite Left Shoulder',
    'elite_right_shoulder':'Elite Right Shoulder','elite_chest':'Elite Chest',
    'elite_arms':'Elite Arms','elite_legs':'Elite Legs','elite_body':'Elite Body',
    'elite':'Elite Armor','spartan_effect':'Armor Effect','elite_effect':'Elite Armor Effect',
    'character':'Firefight Character','visor':'Visor Color'}
MODERN_BLOCKS = (('helmet','helmet selections',0x10),('left_shoulder','left shoulder',0x11),
    ('right_shoulder','right shoulder',0x12),('chest','chest selections',0x13),
    ('arms','arms',0x14),('legs','legs',0x15),('spartan_effect','spartan armor effect selections',0x18))


def bodies(game):
    allowed = ({profiles.DEFAULT} if game in {'halo1','halo3odst'} else
               {profiles.DEFAULT,'SPARTAN_MALE','ELITE'} if game in {'halo2','halo3'} else
               {profiles.DEFAULT,'SPARTAN_MALE','SPARTAN_FEMALE'} if game=='halo4' else set(profiles.BODIES))
    return tuple(item for item in BODY_ITEMS if item[0] in allowed)


def color_fields(game):
    return ('primary_color',) if game=='halo1' else ('primary_color','secondary_color','tertiary_color') if game=='halo3' else profiles.ARMOR_COLORS


def _label(name):
    classic=name.startswith('legacy_')
    if name=='legacy':return 'Classic'
    if name=='base':return 'Default'
    if name.startswith('var_'):return 'Variant '+name.removeprefix('var_')
    name = re.sub(r'^(?:helmet|left_shoulder|right_shoulder|lshoulder|rshoulder|chest|arms|legs)_', '', name)
    name = re.sub(r'^(?:legacy|mp|el)_(?:helmet|leftshoulder|rightshoulder|chest|arms|legs)_', '', name)
    name = name.replace('_', ' ').strip().title()
    name = re.sub(r'\b(Cqb|Eod|Eva|Odst|Spi|Vi|Iv)\b', lambda m:m[0].upper(), name)
    return 'Classic '+name if classic else name


def _colors(game, count):
    if game in {'halo1','halo2'}:
        labels = list(CLASSIC_COLORS)
        if game=='halo2':labels[1]='Steel'
    elif game=='halo3odst':labels=[name.replace('_',' ').title() for name in ODST_COLORS]
    else:
        from ..mcc_customization import catalog
        labels = [f'Color {i+1}' for i in range(count)]
        for name,index in catalog().get('colors',{}).get('halo4' if game=='halo2a' else game,{}).items():
            if 0 <= index < count:
                labels[index]=re.sub(r'^H\dA?_(?:COLOR|Color)\d+_', '', name).replace('_',' ').title()
    return tuple(labels[i] if i<len(labels) else f'Color {i+1}' for i in range(count))


@dataclass(frozen=True)
class Catalog:
    game: str
    areas: dict
    colors: tuple
    offsets: dict
    groups: dict

    @property
    def specs(self):
        return tuple((key,AREA_LABELS.get(key,_label(key))) for key in self.areas)

    def resolve(self, profile):
        profiles.validate(profile)
        if profile.game != self.game:
            raise ValueError('The saved player profile belongs to another game')
        if profile.body not in {item[0] for item in bodies(self.game)}:
            raise ValueError(f'{LABELS[self.game]} does not support this character choice')
        if set(profile.armor)-set(self.areas):
            raise ValueError('This editing kit does not support an armor area in the saved profile')
        if profile.credits>=0 or profile.firefight_voice!=profiles.DEFAULT:
            raise ValueError('Saved credits and Firefight voice choices require Reach')
        writes={}
        for slot,attr in enumerate(color_fields(self.game)):
            value=getattr(profile,attr)
            if value<0:continue
            if value>=len(self.colors):raise ValueError(f'{profile.name}: an armor color is missing from this editing kit')
            writes[slot if self.game in {'halo1','halo2'} else slot+1]=value
        elite=profile.body=='ELITE'
        mask=0;flags=0
        if profile.body!=profiles.DEFAULT and self.game!='halo1':
            writes[4]=int(elite)
            mask=3 if self.game in {'halo4','halo2a'} else 1 if self.game=='halo3' else 0
            flags=mask if profile.body=='SPARTAN_FEMALE' else 0
        def choice(key, selected):
            found=next((c for c in self.areas.get(key,()) if c.id==selected),None)
            if found is None:raise ValueError(f'{profile.name}: {AREA_LABELS.get(key,key)} selection "{selected}" is missing from this editing kit. Edit the profile before launching')
            return found
        if self.game=='halo3odst':
            selected=profile.armor.get('character',profiles.DEFAULT)
            character=choice('character',selected) if selected!=profiles.DEFAULT else None
            model=character.index//128 if character else 0
            body=character.index%128 if character else 0
            helmet=profile.armor.get('helmet',profiles.DEFAULT)
            if character or helmet!=profiles.DEFAULT:
                # The kit has no shoulder choices; a four-byte write also fits
                # ODST TagTest's limited leaf-helper storage.
                index=choice('helmet',helmet).index if helmet!=profiles.DEFAULT else int(not model and body==5)
                base=0x12 if model else 0x0e
                writes.update({base:index,base+1:0,base+2:0,base+3:body})
            if character:
                writes[4]=model;mask=1;flags=model
        else:
            for key,selected in profile.armor.items():
                if selected==profiles.DEFAULT:continue
                group=self.groups.get(key,'all')
                if group!='all' and (group=='elite')!=elite:continue
                item=choice(key,selected)
                if not 0<=item.index<128:raise ValueError('Armor selection exceeds the game\'s supported range')
                writes[self.offsets[key]]=item.index
        if profile.visor!=profiles.DEFAULT:
            item=choice('visor',profile.visor)
            if not 0<=item.index<256:raise ValueError('Visor selection exceeds the game\'s supported range')
            writes[self.offsets['visor']]=item.index
        return Appearance(writes,mask,flags)


def catalog(tags_root, game):
    if game=='reach':return profiles.catalog(tags_root)
    if game not in profiles.GAMES:raise ValueError('Unsupported player profile game')
    root=Path(tags_root).resolve()
    paths=('globals/globals.globals','multiplayer/multiplayer_globals.multiplayer_globals',
           'globals/player_model_customization.player_model_customization_globals','globals/skins.render_skins_object_globals',
           'ui/strings/player_customization.multilingual_unicode_string_list','ui/supply_depot.cookie_purchase_globals')
    stamps=[]
    for relative in paths:
        path=root/relative
        try:
            info=path.stat();stamps.append((info.st_mtime_ns,info.st_size))
        except FileNotFoundError:stamps.append(None)
    return _catalog(str(root),game,tuple(stamps))


@lru_cache(maxsize=16)
def _catalog(root,game,stamps):
    from ..tags.backend import TagDocument,read_only_tags
    areas={};offsets={};groups={}
    def add(key,names,offset,group='all'):
        if names:
            areas[key]=tuple(profiles.Choice(name,_label(name),index) for index,name in names)
            offsets[key]=offset;groups[key]=group
    def selections(doc, row, block):
        field=row.field(block)
        return [(i,doc.value(e,'selection name')) for i,e in enumerate(field.as_block())] if field is not None else []
    with read_only_tags():
        with TagDocument('globals/globals.globals',tags_root=root,game=game,must_exist=True) as doc:
            data=doc.tag.root();field=data.field('profile colors')
            count=len(field.as_block()) if field is not None else 18 if game in {'halo1','halo2'} else 0
            colors=_colors(game,count)
            if game in {'halo4','halo2a'}:
                field=data.field('visor colors')
                if field is not None:add('visor',[(i,doc.value(e,'name')) for i,e in enumerate(field.as_block())],3,'spartan')
            elif game=='halo3':
                reference=doc.reference(data,'render object skins')
                if reference and Path(reference.Filename).is_file():
                    with TagDocument(reference.Filename,tags_root=root,game=game,must_exist=True) as skins:
                        names=[]
                        for i,row in enumerate(skins.block(skins.tag.root(),'render_skins_object')):
                            if skins.value(row,'types')!='skinned_object_visor' or i>=256:continue
                            name=skins.value(row,'name')
                            if name in {'visor_none','visor_default'} or any(skins.value(p,'type')=='albedo_color' for p in skins.block(row,'replace_params')):
                                names.append((i,name))
                        add('visor',names,0x2b,'spartan')
        if game in {'halo3','halo3odst'}:
            with TagDocument('multiplayer/multiplayer_globals.multiplayer_globals',tags_root=root,game=game,must_exist=True) as doc:
                universal=doc.block(doc.tag.root(),'universal')
                characters={doc.value(row,'character name'):row for row in doc.block(universal[0],'customized characters')} if universal else {}
                character_choices=[]
                for model,name in enumerate(('masterchief','dervish')):
                    character=characters.get(name)
                    if character is None:continue
                    for index,area in enumerate(doc.block(character,'customized areas')):
                        area_name=doc.value(area,'area name')
                        choices=selections(doc,area,'customized selection')
                        if game=='halo3odst':
                            if area_name=='body':character_choices.extend((model*128+i,f'{name}/{value}') for i,value in choices)
                            elif area_name=='helmet' and not model:add('helmet',choices,0x0e)
                        else:
                            key=H3_KEYS.get(area_name)
                            if key is None or index>=8:continue
                            if model:
                                if key=='backpack':continue
                                if not key.startswith('elite_'):key='elite_'+key
                            add(key,choices,0x0e+model*8+index,'elite' if model else 'spartan')
                if game=='halo3odst':
                    friendly={'odst_standard':'Rookie','odst_mickey':'Mickey','odst_dutch':'Dutch',
                        'odst_romeo':'Romeo','odst_sergeant':'Buck','odst_johnson':'Johnson',
                        'odst_sergeant_splatter':'Buck (Bug Splattered)','odst_romeo_damaged':'Romeo (Injured)','odst_oni':'Dare'}
                    add('character',character_choices,0)
                    areas['character']=tuple(profiles.Choice(c.id,friendly.get(c.id.split('/')[-1],_label(c.id.split('/')[-1])),c.index) for c in areas.get('character',()))
                    areas['helmet']=tuple(profiles.Choice(c.id,('Helmet On' if c.index==0 else 'Helmet Off'),c.index) for c in areas.get('helmet',()))
        elif game in {'halo4','halo2a'}:
            with TagDocument('globals/player_model_customization.player_model_customization_globals',tags_root=root,game=game,must_exist=True) as doc:
                data=doc.tag.root()
                for key,block,offset in MODERN_BLOCKS:
                    names=selections(doc,data,block)
                    if game=='halo2a':names=[(i,n) for i,n in names if '_elite_' not in n]
                    add(key,names,offset,'spartan')
                if game=='halo2a':add('elite',selections(doc,data,'elite selections'),0x17,'elite')
        if game=='halo4':
            strings={};labels={}
            string_path=Path(root)/'ui/strings/player_customization.multilingual_unicode_string_list'
            purchase_path=Path(root)/'ui/supply_depot.cookie_purchase_globals'
            if string_path.is_file() and purchase_path.is_file():
                with TagDocument(string_path,tags_root=root,game=game,must_exist=True) as doc:
                    raw=doc.value(doc.tag.root(),'string data utf8')
                    for row in doc.block(doc.tag.root(),'string references'):
                        offset=doc.value(row,'english offset')
                        if 0<=offset<len(raw):strings[doc.value(row,'string id')]=raw[offset:].split(b'\0',1)[0].decode('utf-8',errors='replace')
                with TagDocument(purchase_path,tags_root=root,game=game,must_exist=True) as doc:
                    for item in doc.block(doc.tag.root(),'purchasable appearance items'):
                        label=strings.get(doc.value(item,'display name'))
                        if not label:continue
                        appearance=item.field('purchase player appearance').as_struct()
                        for row in doc.block(appearance,'permutations'):
                            labels[doc.value(row,'model_customization_selection_name')]=label
                        for row in doc.block(appearance,'visor tints'):
                            labels[doc.value(row,'visor color name')]=label
                areas={key:tuple(profiles.Choice(c.id,labels.get(c.id,c.label),c.index) for c in choices) for key,choices in areas.items()}
    return Catalog(game,areas,colors,offsets,groups)

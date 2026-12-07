"""Typed AI metadata mappings, including the Halo CE split between actor and variant."""

# CE struct -> later character block. Extra names are explicit layout changes.
ACTOR_FIELDS = (
    ("perception", "perception properties", {}),
    ("movement", "movement properties", {"dive from grenade chance": "dive grenade chance"}),
    ("looking", "look properties", {}),
    ("defensive", "cover properties", {}),
    ("berserk", "charge properties", {"melee attack delay": "melee attack delay timer"}),
    ("communication", "vocalization properties", {}),
)
PERCEPTION_ALIASES = (
    ("perception flags", "flags"),
    ("max vision distance", "maximum vision distance"),
    ("peripheral distance", "maximum peripheral vision distance"),
    ("central vision angle", "focus interior angle"),
    ("max vision angle", "focus exterior angle"),
    ("combat perception time", "perception time"),
    ("first ack. surprise distance", "surprise distance"),
)
VARIANT_FIELDS = (
    ("unit properties", "vitality properties",
     {"body vitality": "normal body vitality", "shield vitality": "normal shield vitality"}),
    ("metagame properties", "campaign metagame bucket", {}),
    ("grenades", "grenades properties", {}),
    ("items", "grenades properties", {}),
    ("ranged combat", "weapons properties", {"maximum firing distance": "maximum firing range"}),
    ("burst geometry", "weapons properties", {}),
    ("special-case firing properties", "weapons properties",
     {"special fire mode": "special-fire mode", "special fire situation": "special-fire situation",
      "special fire chance": "special-fire chance", "special fire delay": "special-fire delay"}),
    ("berserking and melee", "charge properties", {"melee range": "melee attack range"}),
)


def ai_fields(copier, source, get_target, *, section="", aliases=None, excluded=()):
    from .template_metadata import portable_name, unique_fields
    if source is None or get_target() is None:
        return
    destinations = {name: field.clean_name for name, field in unique_fields(get_target()).items()}
    for name, left in unique_fields(source).items():
        if name in excluded or name.startswith(("inverse ", "cosine ", "runtime")):
            continue
        if not portable_name(name) and not (name == "type" and left.type_name.endswith("enum")):
            if name != "forced shader permutation" or copier.source.game != copier.target.game:
                continue
        target_name = name
        if name not in destinations:
            target_name = (aliases or {}).get(name, name)
            if section in {"perception", "perception properties"}:
                for old, new in PERCEPTION_ALIASES:
                    if name == old:
                        target_name = new
                    elif name == new:
                        target_name = old

        label = destinations.get(target_name)
        if label is None:
            continue

        def destination():
            return get_target().field(label)

        right = destination()
        if left.type_name == right.type_name == "struct":
            ai_fields(copier, left.as_struct(), lambda: destination().as_struct(), section=name)
        elif left.type_name == right.type_name == "block":
            if len(destination().as_block()):
                continue
            for row in left.as_block():
                index = destination().as_block().add()
                ai_fields(copier, row, lambda: destination().as_block()[index], section=name)
        elif left.type_name not in {"block", "struct", "array", "tag resource", "tag interop"}:
            try:
                copier.scalar(left, right)
            except (ValueError, TypeError, OverflowError):
                copier.skip("incompatible values", left.path)


def style_fields(copier):
    from .template_metadata import option_names, unique_fields
    source, target = copier.source.tag.root(), copier.target.tag.root
    fields = unique_fields(source)
    behavior_words = {key for key in fields if key.startswith("behaviors")}
    # The engine indexes the behavior-name list against its own bit positions.
    # Populate the destination list in destination order and map flags by name.
    ai_fields(copier, source, target, excluded=behavior_words | {"behavior list"})
    enabled = {}
    for key in behavior_words:
        field = fields[key]
        if field.options():
            for name, label in option_names(field.options()).items():
                enabled[name] = field.get_flag(label)
    names = []
    for key, field in unique_fields(target()).items():
        if key.startswith("behaviors") and field.options():
            for index, label, _ in field.options().flags:
                names.append(label)
                value = enabled.get(label.casefold().strip())
                if value is not None:
                    field.set_flag(label, value)
                    copier.count += 1
    def behavior_list():
        return target().field("Behavior list")

    source_list = source.field("Behavior list")
    dest_list = behavior_list()
    if (source_list and len(source_list.as_block()) and dest_list and not len(dest_list.as_block())):
        for label in names:
            index = behavior_list().as_block().add()
            behavior_list().as_block()[index].field("behavior name").set(label[:31])
            copier.count += 1


def transfer_ai_metadata(copier, kind):
    source, target = copier.source.tag.root(), copier.target.tag.root
    source_kind = copier.source.system_path.suffix[1:]
    if kind == source_kind:
        if kind == "style":
            style_fields(copier)
        else:
            ai_fields(copier, source, target, excluded={"unit"})
        return
    if kind == "character" and source_kind in {"actor", "actor_variant"}:
        pairs = ACTOR_FIELDS if source_kind == "actor" else VARIANT_FIELDS
        for classic, modern, aliases in pairs:
            left, right = source.field(classic), target().field(modern)
            if not left or not right or left.as_struct() is None:
                continue
            if not len(right.as_block()):
                right.as_block().add()
            ai_fields(copier, left.as_struct(), lambda: target().field(modern).as_block()[0],
                      section=modern, aliases=aliases)
        if source_kind == "actor" and source.field("type") and target().field("general properties"):
            block = target().field("general properties").as_block()
            if not len(block):
                block.add()
            field = target().field("general properties").as_block()[0].field("type")
            if field:
                copier.scalar(source.field("type"), field)
    elif source_kind == "character" and kind in {"actor", "actor_variant"}:
        for classic, modern, aliases in ACTOR_FIELDS if kind == "actor" else VARIANT_FIELDS:
            left, right = source.field(modern), target().field(classic)
            if left and right and len(left.as_block()):
                ai_fields(copier, left.as_block()[0], lambda: target().field(classic).as_struct(),
                          section=classic, aliases={new: old for old, new in aliases.items()})
        general = source.field("general properties")
        if kind == "actor" and general and len(general.as_block()):
            field = general.as_block()[0].field("type")
            if field and target().field("type"):
                copier.scalar(field, target().field("type"))

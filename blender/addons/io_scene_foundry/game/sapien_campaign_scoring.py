"""Stage campaign scoring changes for the verified Reach editor."""
from dataclasses import dataclass

from ..tags import scenario_campaign_scoring as tags
from .sapien_edit_status import PendingEdit


OFFSET = 0x7a0
STRIDE = 16
BONUS_HEADER = 4


@dataclass(frozen=True)
class Snapshot:
    header: int
    address: int
    row: bytes
    bonus_address: int
    bonuses: bytes
    value: tags.Scoring
    guards: list


class CampaignScoring:
    def __init__(self, owner, schema):
        self.owner = owner
        self.layout = schema.get(tags.BLOCK)

    def read(self):
        owner = self.owner
        if self.layout != (OFFSET, STRIDE):
            raise PendingEdit('Unverified Reach campaign scoring layout.')
        header = owner.root + OFFSET
        address, count, guards = owner.block_data(header, STRIDE, 1)
        if not count:
            return Snapshot(header, 0, b'', 0, b'', tags.Scoring(), guards)
        raw = owner.process.read(address, STRIDE)
        guards.append((address, raw))
        bonus_address, count, extra = owner.block_data(address + BONUS_HEADER, tags.BONUS.size, tags.MAX_BONUSES)
        guards.extend(extra)
        bonuses = owner.process.read(bonus_address, count * tags.BONUS.size) if count else b''
        if bonuses:
            guards.append((bonus_address, bonuses))
        score, = tags.SCORE.unpack_from(raw)
        value = tags.Scoring(score, tuple(tags.BONUS.iter_unpack(bonuses)))
        return Snapshot(header, address, raw, bonus_address, bonuses, value, guards)

    def prepare(self, expected, desired):
        if desired is None or desired == expected:
            return None
        current = self.read()
        if current.value != expected:
            raise PendingEdit('The loaded campaign scoring settings differ from Blender. Reload Live View.')
        return current

    def stage(self, current, desired, arena, guards, writes, published, deadline):
        guards.extend(current.guards)
        bonus_data = b''.join(tags.BONUS.pack(*row) for row in desired.bonuses)
        child_count = len(desired.bonuses)
        if not current.address or desired.par_score is None:
            previous = current.guards[0][1]
            parent = arena.allocate(int(desired.par_score is not None), STRIDE, previous[8:], deadline, limit=1)
            if parent.address and desired.par_score is not None:
                arena.write(parent.address, tags.SCORE.pack(desired.par_score))
                if bonus_data:
                    header = parent.address + BONUS_HEADER
                    definition = self.owner.process.read(header + 8, 4)
                    child = arena.allocate(child_count, tags.BONUS.size, definition, deadline, limit=tags.MAX_BONUSES)
                    arena.write(child.address, bonus_data)
                    arena.link(header, child)
            writes.append((current.header, previous, parent.header))
            published.append((parent, previous))
            return

        score = tags.SCORE.pack(desired.par_score)
        if score != current.row[:BONUS_HEADER]:
            writes.append((current.address, current.row[:BONUS_HEADER], score))
        if len(bonus_data) != len(current.bonuses):
            previous = current.row[BONUS_HEADER:]
            child = arena.allocate(child_count, tags.BONUS.size, previous[8:], deadline, limit=tags.MAX_BONUSES)
            if bonus_data:
                arena.write(child.address, bonus_data)
            writes.append((current.address + BONUS_HEADER, previous, child.header))
            published.append((child, previous))
        elif bonus_data != current.bonuses:
            writes.append((current.bonus_address, current.bonuses, bonus_data))

"""Authored Reach par score and campaign completion time bonuses."""
from dataclasses import dataclass
from math import isfinite
import struct


BLOCK = 'campaign metagame'
BONUSES = 'time bonuses'
MAX_BONUSES = 8
SCORE = struct.Struct('<f')
BONUS = struct.Struct('<2f')


@dataclass(frozen=True)
class Scoring:
    par_score: float | None = None
    bonuses: tuple[tuple[float, float], ...] = ()

    def encode(self):
        return self.par_score, self.bonuses

    @classmethod
    def decode(cls, data):
        score, bonuses = data
        return cls(score, tuple(tuple(row) for row in bonuses))


@dataclass(frozen=True)
class CompletionPreview:
    score: int
    multiplier: float
    threshold: float | None


def preview_completion(scoring, minutes, subtotal, *, insertion_point=0):
    """Apply Reach's authored completion-time multiplier to a score subtotal."""
    scoring = validate(scoring)
    if not isfinite(minutes) or minutes < 0:
        raise ValueError('Enter a finite, non-negative completion time.')
    if not 0 <= subtotal < 2**31:
        raise ValueError('Enter a non-negative Reach score subtotal.')

    threshold, multiplier = None, 1.
    if scoring.par_score is not None and insertion_point <= 0:
        # Reach takes the first stored row whose limit exceeds the elapsed time.
        threshold, multiplier = next(((limit, factor) for limit, factor in scoring.bonuses
                                      if minutes < limit), (None, 1.))

    try:
        subtotal, = SCORE.unpack(SCORE.pack(subtotal))
        total, = SCORE.unpack(SCORE.pack(subtotal * multiplier))
    except OverflowError as exc:
        raise ValueError('The result is outside Reach’s score range.') from exc
    if not -2**31 <= total < 2**31:
        raise ValueError('The result is outside Reach’s score range.')
    return CompletionPreview(int(total), multiplier, threshold)


def read(root):
    rows = root.field(BLOCK).as_block()
    if not len(rows):
        return Scoring()
    if len(rows) != 1:
        raise ValueError('Reach supports one campaign scoring settings row.')
    row = rows[0]
    return Scoring(row.field('par score').value, tuple(
        (entry.field('time').value, entry.field('score multiplier').value)
        for entry in row.field(BONUSES).as_block()))


def validate(desired):
    if desired.par_score is None:
        if desired.bonuses:
            raise ValueError('Enable campaign scoring overrides to author time bonuses.')
        return desired
    if len(desired.bonuses) > MAX_BONUSES:
        raise ValueError(f'Reach supports at most {MAX_BONUSES} campaign time bonuses.')
    try:
        score, = SCORE.unpack(SCORE.pack(desired.par_score))
        bonuses = tuple(BONUS.unpack(BONUS.pack(*row)) for row in desired.bonuses)
    except (OverflowError, struct.error) as exc:
        raise ValueError('Enter a finite par score, time threshold and score multiplier.') from exc
    if not isfinite(score) or any(not isfinite(n) for row in bonuses for n in row):
        raise ValueError('Enter a finite par score, time threshold and score multiplier.')
    return Scoring(score, bonuses)


def stage(root, before, desired):
    if desired is None or desired == before:
        return
    rows = root.field(BLOCK).as_block()
    if desired.par_score is None:
        rows.clear()
        return
    row = rows[0] if len(rows) else rows[rows.add()]
    row.field('par score').set(desired.par_score)
    if desired.bonuses != before.bonuses:
        bonuses = row.field(BONUSES).as_block()
        bonuses.clear()
        for time, multiplier in desired.bonuses:
            entry = bonuses[bonuses.add()]
            entry.field('time').set(time)
            entry.field('score multiplier').set(multiplier)

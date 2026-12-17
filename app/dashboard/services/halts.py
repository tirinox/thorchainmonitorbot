"""
The halts page: the changes of the halt mimirs (see dashboard/halts.py) -> the intervals when a key was on -> how often
and for how long it was on in a window. All but get_halts is pure.
"""
from collections import Counter, defaultdict
from statistics import median
from typing import NamedTuple, Optional

from dashboard.context import DashboardContext
from dashboard.halts import Change, active_range, classify
from lib.constants import THOR_BLOCK_TIME
from lib.date_utils import DAY


class Interval(NamedTuple):
    start_ts: float
    end_ts: Optional[float]  # None: still on
    by: str = ''  # who turned it on, empty: it was on before the history begins


def build_intervals(key: str, baseline: int, changes: list[Change], from_point, to_point) -> list[Interval]:
    """from_point, to_point: (height, ts) of both ends of the history; changes: of this key only, in order."""
    segments = [Change(*from_point, key, baseline, '')] + changes
    to_height, to_ts = to_point
    result = []
    last_end = None
    for i, seg in enumerate(segments):
        seg_end, seg_end_ts = (segments[i + 1].height, segments[i + 1].ts) if i + 1 < len(segments) \
            else (to_height + 1, to_ts)
        on = active_range(key, seg.value, seg.height, seg_end)
        if not on:
            continue
        start, end = on
        # a range that starts or ends between two changes (a scheduled halt, an expired pause): by the block time
        start_ts = seg.ts + (start - seg.height) * THOR_BLOCK_TIME
        end_ts = seg_end_ts if end == seg_end else seg.ts + (end - seg.height) * THOR_BLOCK_TIME
        end_ts = None if end > to_height else end_ts
        if result and last_end == start:
            result[-1] = result[-1]._replace(end_ts=end_ts)  # just another value, e.g. 28956940 -> 1
        else:
            result.append(Interval(start_ts, end_ts, seg.by))
        last_end = end
    return result


def key_stats(key: str, intervals: list[Interval], changes: list[Change], since: float, until: float) -> Optional[dict]:
    """The stats of one key in the window; None if it was not on there."""
    shown = [i for i in intervals if i.end_ts is None or i.end_ts > since]
    if not shown:
        return None

    # durations are of whole halts, even if one began before the window; the time halted is inside the window only
    durations = [(i.end_ts or until) - i.start_ts for i in shown]
    gaps = [b.start_ts - a.end_ts for a, b in zip(shown, shown[1:])]
    halted = sum((i.end_ts or until) - max(i.start_ts, since) for i in shown)
    recent = [c for c in changes if c.ts >= since]
    kind, chain = classify(key)
    return {
        'key': key,
        'kind': kind,
        'chain': chain,
        'active': shown[-1].end_ts is None,
        'halts': len(shown),
        'halted_sec': halted,
        'share': min(1.0, halted / (until - since)),
        'median_sec': median(durations),
        'max_sec': max(durations),
        'median_gap_sec': median(gaps) if gaps else None,
        'last_change_ts': changes[-1].ts if changes else None,
        'changed_by': [{'who': who, 'count': n} for who, n in Counter(c.by for c in recent).most_common()],
        'intervals': [i._asdict() for i in shown],
    }


def make_report(state: Optional[dict], window_sec: float) -> dict:
    if not state:
        return {'since_ts': None, 'until_ts': None, 'height': None, 'rows': []}

    until = state['to'][1]
    since = max(until - window_sec, state['from'][1])
    by_key = defaultdict(list)
    for c in state['changes']:
        by_key[c.key].append(c)

    rows = []
    for key in state['baseline'].keys() | by_key.keys():
        intervals = build_intervals(key, state['baseline'].get(key, 0), by_key[key], state['from'], state['to'])
        if row := key_stats(key, intervals, by_key[key], since, until):
            rows.append(row)
    rows.sort(key=lambda r: (-r['halts'], -r['halted_sec'], r['key']))
    return {'since_ts': since, 'until_ts': until, 'height': state['to'][0], 'rows': rows}


async def get_halts(ctx: DashboardContext, days: float) -> dict:
    await ctx.halts.refresh()
    return {
        **make_report(ctx.halts.state, days * DAY),
        'syncing': ctx.halts.is_syncing,
        'error': ctx.halts.error,
    }

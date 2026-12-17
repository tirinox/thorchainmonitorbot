"""
The history of the halt mimirs of THORChain for the halts page (services/halts.py).

thornode emits a `set_mimir` event in the tx that changes a mimir, and the RPC node indexes it, so the history comes
from `tx_search` with exact block heights and no scanning. HaltHistory keeps the changes of the last month in Redis and
asks the node only for the blocks it has not seen. The bot process is not involved.
"""
import asyncio
import json
import logging
import re
from datetime import timezone
from typing import NamedTuple, Optional
from urllib.parse import quote

from lib.constants import Chains, THOR_BLOCK_TIME
from lib.date_utils import DAY, date_parse_rfc, now_ts
from lib.depcont import DepContainer
from models.mimir_naming import MIMIR_PAUSE_GLOBAL

HISTORY_DAYS = 31
PAGE_SIZE = 100  # the RPC does not give more
# the search is case-sensitive: votes and the solvency checker write HALTETHTRADING, the slasher writes HaltETHTrading
KEY_PATTERNS = ('HALT', 'Halt', 'PAUSE', 'Pause')
VOTE_ACTIONS = ('/types.MsgMimir', '/types.MsgNodePauseChain')
AUTO = 'auto'  # changed by thornode itself (the solvency checker, the slasher), not by a vote of a node


class HaltKind:
    TRADING = 'trading'
    SIGNING = 'signing'
    CHAIN = 'chain'
    SOLVENCY = 'solvency'
    LP = 'lp'


_CHAIN = '|'.join(Chains.META_ALL)
_KEY_RULES = [
    (re.compile(rf'HALT({_CHAIN})?TRADING'), HaltKind.TRADING),
    (re.compile(rf'HALTSIGNING({_CHAIN})?'), HaltKind.SIGNING),
    (re.compile(rf'HALT({_CHAIN})CHAIN'), HaltKind.CHAIN),
    (re.compile(r'HALTCHAINGLOBAL()|NODEPAUSECHAINGLOBAL()'), HaltKind.CHAIN),
    (re.compile(rf'SOLVENCYHALT({_CHAIN})CHAIN'), HaltKind.SOLVENCY),
    (re.compile(rf'PAUSELP({_CHAIN})?'), HaltKind.LP),
]


def classify(key: str) -> Optional[tuple[str, str]]:
    """(kind, chain) of a halt mimir, the chain is empty for a global one. None: not a halt of the network."""
    for pattern, kind in _KEY_RULES:
        if m := pattern.fullmatch(key):
            return kind, m.group(1) or ''
    return None


class Change(NamedTuple):
    height: int
    ts: float
    key: str
    value: int
    by: str = AUTO  # the address of the node whose vote made the change


def active_range(key: str, value: int, start: int, end: int) -> Optional[tuple[int, int]]:
    """
    The part of the blocks [start, end) when the key is on, given it holds the value there. The same rule as
    MimirHolder.is_halt_active: a halt holds the height it starts from, the node pause holds the last paused height.
    """
    if value <= 0:
        return None
    if key == MIMIR_PAUSE_GLOBAL:
        end = min(end, value + 1)
    else:
        start = max(start, value)
    return (start, end) if start < end else None


class HaltHistory:
    DB_KEY = 'Dashboard:HaltHistory'
    FRESH_SEC = 20
    WAIT_SEC = 8  # the first load takes longer: the page gets an answer at once and polls

    def __init__(self, deps: DepContainer):
        self.deps = deps
        self.logger = logging.getLogger(self.__class__.__name__)
        self.state: Optional[dict] = None  # from, to: [height, ts]; baseline: {key: value at `from`}; changes
        self.error = ''
        self._task: Optional[asyncio.Task] = None
        self._synced_at = 0.0
        self._semaphore = asyncio.Semaphore(8)

    @property
    def is_syncing(self) -> bool:
        return self._task is not None and not self._task.done()

    async def refresh(self):
        if not self.is_syncing and now_ts() - self._synced_at > self.FRESH_SEC:
            self._task = asyncio.create_task(self._sync_safe())
        if self._task:
            await asyncio.wait([self._task], timeout=self.WAIT_SEC)

    async def close(self):
        if self.is_syncing:
            self._task.cancel()
            await asyncio.wait([self._task])

    async def _sync_safe(self):
        try:
            if self.state is None:
                self.state = await self._load()
            self.state = await self._sync(self.state)
            await self._save(self.state)
            self.error = ''
        except Exception as e:
            self.logger.exception('Failed to update the halt history')
            self.error = f'Failed to update the halt history: {e or type(e).__name__}'
        self._synced_at = now_ts()

    async def _load(self) -> Optional[dict]:
        raw = await self.deps.db.redis.get(self.DB_KEY)
        if not raw:
            return None
        state = json.loads(raw)
        state['changes'] = [Change(*c) for c in state['changes']]
        return state

    async def _save(self, state: dict):
        await self.deps.db.redis.set(self.DB_KEY, json.dumps(state))

    # ---- node queries: each one raises when there is no data, so that a gap never looks like "no halts" ----

    async def _rpc(self, path: str) -> dict:
        async with self._semaphore:
            data = await self.deps.thor_connector.query_raw(path, is_rpc=True)
        if not data or 'result' not in data:
            raise ConnectionError(f'RPC {path.split("?")[0]}: {(data or {}).get("error") or "no answer"}')
        return data['result']

    @staticmethod
    def _parse_time(s: str) -> float:
        return date_parse_rfc(s).replace(tzinfo=timezone.utc).timestamp()

    async def _block_ts(self, height: int) -> float:
        return self._parse_time((await self._rpc(f'/header?height={height}'))['header']['time'])

    async def _mimir(self, height: int) -> dict[str, int]:
        mimir = await self.deps.thor_connector.query_mimir(height)
        if not mimir.constants or 'code' in mimir.constants:
            raise ConnectionError(f'No mimir at the block {height}')
        return {k: int(v) for k, v in mimir.constants.items() if classify(k)}

    async def _search(self, start: int, end: int) -> list[tuple[int, str, int, str]]:
        """Halt changes in the blocks [start, end]: (height, key, value, by), in order."""

        async def page(pattern, n):
            query = quote(f'"set_mimir.key CONTAINS \'{pattern}\' AND tx.height>={start} AND tx.height<={end}"')
            return await self._rpc(f'/tx_search?query={query}&per_page={PAGE_SIZE}&page={n}&order_by=%22asc%22')

        found = {}  # by the place in the chain: a tx may match several patterns
        for pattern in KEY_PATTERNS:
            first = await page(pattern, 1)
            pages = -(-int(first['total_count']) // PAGE_SIZE)
            rest = await asyncio.gather(*(page(pattern, n) for n in range(2, pages + 1)))
            for tx in (tx for result in (first, *rest) for tx in result['txs']):
                found.update(parse_tx(tx))
        return [found[place] for place in sorted(found)]

    async def _sync(self, state: Optional[dict]) -> dict:
        status = (await self._rpc('/status'))['sync_info']
        # one block back: the last one may be not indexed yet
        to_height = int(status['latest_block_height']) - 1
        horizon = to_height - int(HISTORY_DAYS * DAY / THOR_BLOCK_TIME)

        if not state or state['to'][0] < horizon:
            self.logger.info(f'Loading the halt history from the block {horizon}')
            state = {
                'from': [horizon, await self._block_ts(horizon)],
                'to': [horizon, 0],
                'baseline': await self._mimir(horizon),
                'changes': [],
            }
        if to_height <= state['to'][0]:
            return state

        found = await self._search(state['to'][0] + 1, to_height)
        live = await self._mimir(to_height)
        heights = sorted({f[0] for f in found} | {to_height})
        times = dict(zip(heights, await asyncio.gather(*(self._block_ts(h) for h in heights))))

        values = {**state['baseline'], **{c.key: c.value for c in state['changes']}}
        changes = list(state['changes'])
        for height, key, value, by in found:
            if values.get(key, 0) != value:  # several txs of a block may set the same value
                changes.append(Change(height, times[height], key, value, by))
                values[key] = value

        # a change made outside of a tx (a migration of an upgrade) has no indexed event: trust the mimir itself
        for key in live.keys() | values.keys():
            value = live.get(key, 0)
            if bool(active_range(key, value, to_height, to_height + 1)) != \
                    bool(active_range(key, values.get(key, 0), to_height, to_height + 1)):
                self.logger.warning(f'{key} is {value} at the block {to_height}, but there was no event for it')
                changes.append(Change(to_height, times[to_height], key, value))

        return trim({**state, 'to': [to_height, times[to_height]], 'changes': changes}, horizon)


def parse_tx(tx: dict) -> dict[tuple, tuple[int, str, int, str]]:
    """Halt changes of a tx found by `tx_search`: {place in the chain: (height, key, value, by)}"""
    result = tx['tx_result']
    if result.get('code', 0) != 0:
        return {}
    height = int(tx['height'])
    events = [(e['type'], {a['key']: a.get('value') for a in e['attributes']}) for e in result['events']]
    by = next((a.get('sender') for t, a in events if t == 'message' and a.get('action') in VOTE_ACTIONS), None) or AUTO
    changes = {}
    for i, (event_type, attrs) in enumerate(events):
        key = (attrs.get('key') or '').upper()
        if event_type == 'set_mimir' and classify(key):
            changes[height, int(tx['index']), i] = height, key, int(attrs['value']), by
    return changes


def trim(state: dict, horizon: int) -> dict:
    """Forgets the changes before the horizon: they move into the baseline."""
    old = [c for c in state['changes'] if c.height <= horizon]
    if not old:
        return state
    return {
        **state,
        'from': [old[-1].height, old[-1].ts],
        'baseline': {**state['baseline'], **{c.key: c.value for c in old}},
        'changes': state['changes'][len(old):],
    }

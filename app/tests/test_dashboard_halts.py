import re
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from api.aionode.types import ThorMimir
from dashboard.halts import AUTO, Change, HaltHistory, classify, parse_tx, trim
from dashboard.services.halts import build_intervals, make_report
from tests.fakes import FakeDB, FakePubSubRedis

KEY = 'HALTBTCTRADING'
PAUSE = 'NODEPAUSECHAINGLOBAL'
NODE = 'thor15d8'


def ts(height):
    return 1_000_000 + height * 6.0


def change(height, value, key=KEY, by=NODE):
    return Change(height, ts(height), key, value, by)


def intervals(key, baseline, *changes, start=1000, end=2000):
    result = build_intervals(key, baseline, list(changes), (start, ts(start)), (end, ts(end)))
    return [((i.start_ts - ts(0)) / 6, None if i.end_ts is None else (i.end_ts - ts(0)) / 6, i.by) for i in result]


@pytest.mark.parametrize('key, expected', [
    ('HALTBTCTRADING', ('trading', 'BTC')),
    ('HALTTRADING', ('trading', '')),
    ('HALTSIGNING', ('signing', '')),
    ('HALTSIGNINGETH', ('signing', 'ETH')),
    ('HALTGAIACHAIN', ('chain', 'GAIA')),
    ('HALTCHAINGLOBAL', ('chain', '')),
    (PAUSE, ('chain', '')),
    ('SOLVENCYHALTTRONCHAIN', ('solvency', 'TRON')),
    ('PAUSELP', ('lp', '')),
    ('PAUSELPBSC', ('lp', 'BSC')),
    # not halts of the network, or typos in the real mimir
    ('PAUSEONSLASHTHRESHOLD', None), ('PAUSELPDEPOSIT-BTC-BTC', None), ('HALTWASMGLOBAL', None),
    ('HALTTRRONTRADING', None), ('HALTCHURNING', None), ('STOPSOLVENCYCHECKBTC', None),
])
def test_classify(key, expected):
    assert classify(key) == expected


def test_intervals():
    assert intervals(KEY, 0) == []
    assert intervals(KEY, 0, change(1100, 1), change(1150, 0)) == [(1100, 1150, NODE)]
    # on before the history, and still on
    assert intervals(KEY, 1, change(1100, 0), change(1900, 1)) == [(1000, 1100, ''), (1900, None, NODE)]
    # another value is the same halt; -1 is a deleted mimir
    assert intervals(KEY, 0, change(1100, 1100, by=AUTO), change(1120, 1), change(1200, -1)) == [(1100, 1200, AUTO)]


def test_intervals_by_height():
    # a halt scheduled for a block ahead; one that has not come yet
    assert intervals(KEY, 0, change(1100, 1500)) == [(1500, None, NODE)]
    assert intervals(KEY, 0, change(1100, 2500)) == []
    # the node pause is on until its height, the next vote extends it
    assert intervals(PAUSE, 900, change(1100, 1200, PAUSE)) == [(1100, 1201, NODE)]
    assert intervals(PAUSE, 900, change(1100, 1200, PAUSE), change(1150, 1300, PAUSE)) == [(1100, 1301, NODE)]
    assert intervals(PAUSE, 900, change(1900, 2500, PAUSE)) == [(1900, None, NODE)]


def make_state(*changes, baseline=None, start=1000, end=2000):
    return {'from': [start, ts(start)], 'to': [end, ts(end)], 'baseline': baseline or {}, 'changes': list(changes)}


def test_report():
    state = make_state(
        change(1100, 1), change(1200, 0),  # out of the window
        change(1450, 1), change(1550, 0),  # half of it is in the window
        change(1600, 1), change(1610, 0),
        change(1990, 1, by='other'),
        change(1300, 1, 'HALTETHTRADING'), change(1400, 0, 'HALTETHTRADING'),
        baseline={'PAUSELP': 1},
    )
    report = make_report(state, window_sec=500 * 6)
    assert [r['key'] for r in report['rows']] == [KEY, 'PAUSELP']  # ETH was not halted in the window
    btc, lp = report['rows']
    assert btc['active'] and btc['halts'] == 3
    assert btc['halted_sec'] == (50 + 10 + 10) * 6 and btc['share'] == pytest.approx(0.14)
    assert btc['median_sec'] == 60 and btc['max_sec'] == 600
    assert btc['median_gap_sec'] == (50 + 380) / 2 * 6
    assert btc['changed_by'] == [{'who': NODE, 'count': 3}, {'who': 'other', 'count': 1}]
    assert lp['share'] == 1.0 and lp['active'] and lp['changed_by'] == []

    assert make_report(None, 100)['rows'] == []


def test_trim_keeps_the_state():
    state = trim(make_state(change(1100, 1), change(1300, 0)), horizon=1200)
    assert state['from'] == [1100, ts(1100)] and state['baseline'] == {KEY: 1} and len(state['changes']) == 1


def make_tx(height, key, value, index=0, action='/types.MsgMimir', code=0):
    def event(event_type, **attrs):
        return {'type': event_type, 'attributes': [{'key': k, 'value': v} for k, v in attrs.items()]}

    return {'height': str(height), 'index': index, 'tx_result': {'code': code, 'events': [
        event('message', action=action, sender=NODE), event('set_mimir', key=key, value=str(value))]}}


def test_parse_tx():
    assert parse_tx(make_tx(5, KEY, 1)) == {(5, 0, 1): (5, KEY, 1, NODE)}
    # the slasher: its own spelling, and the sender is only an observer
    assert parse_tx(make_tx(5, 'HaltSigningETH', 5, action='/types.MsgObservedTxQuorum')) == \
           {(5, 0, 1): (5, 'HALTSIGNINGETH', 5, AUTO)}
    assert parse_tx(make_tx(5, KEY, 1, code=5)) == {}
    assert parse_tx(make_tx(5, 'HALTWASMGLOBAL', 1)) == {}


class FakeThor:
    """A node with the given txs; the mimir at a height is what the txs made of it, plus `migrated`."""

    def __init__(self, top, txs, migrated=None):
        self.top, self.txs, self.migrated = top, txs, migrated or {}
        self.searches = 0
        self.down = False

    async def query_raw(self, path, is_rpc):
        assert is_rpc
        if self.down:
            return None
        path = unquote(path)
        if path == '/status':
            return {'result': {'sync_info': {'latest_block_height': str(self.top + 1)}}}
        if path.startswith('/header'):
            height = int(path.split('=')[1])
            minutes, sec = divmod(height % 600 * 6, 60)
            return {'result': {'header': {'time': f'2026-12-01T10:{minutes:02}:{sec:02}.123456789Z'}}}
        self.searches += 1
        pattern = re.search(r"CONTAINS '(\w+)'", path).group(1)
        start, end = map(int, re.findall(r'height[<>]=(\d+)', path))
        page, size = int(re.search(r'&page=(\d+)', path).group(1)), int(re.search(r'per_page=(\d+)', path).group(1))
        hits = [tx for tx in self.txs if start <= int(tx['height']) <= end
                and any(pattern in a['value'] for a in tx['tx_result']['events'][1]['attributes'])]
        return {'result': {'txs': hits[(page - 1) * size:page * size], 'total_count': str(len(hits))}}

    async def query_mimir(self, height):
        values = {'SOMETHING': 5}
        for tx in self.txs:
            if int(tx['height']) <= height:
                for _, key, value, _ in parse_tx(tx).values():
                    values[key] = value
        return ThorMimir({**values, **(self.migrated if height >= self.top else {})})


@pytest.mark.asyncio
async def test_history_sync():
    top = 1_000_000
    # 250 changes are three pages of the search
    txs = [make_tx(top - 1000 + i, KEY, i % 2) for i in range(250)] + [
        make_tx(top - 500, 'HaltETHTrading', top - 500, action='/types.MsgObservedTxQuorum'),
        make_tx(top - 500, 'HaltETHTrading', top - 500, index=1, action='/types.MsgObservedTxQuorum'),
    ]
    txs.append(make_tx(10, 'HALTSOLTRADING', 1))  # long before the history
    thor = FakeThor(top, txs, migrated={'PAUSELP': 1})
    deps = SimpleNamespace(db=FakeDB(FakePubSubRedis()), thor_connector=thor)

    history = HaltHistory(deps)
    await history.refresh()
    assert not history.error and not history.is_syncing
    state = history.state
    assert state['baseline'] == {'HALTSOLTRADING': 1}
    by_key = {k: [c for c in state['changes'] if c.key == k] for k in (KEY, 'HALTETHTRADING', 'PAUSELP')}
    assert len(by_key[KEY]) == 249  # the first one sets 0 over 0
    assert len(by_key['HALTETHTRADING']) == 1 and by_key['HALTETHTRADING'][0].by == AUTO
    assert by_key['PAUSELP'][0].height == top  # no event, found by the mimir itself

    # a restart: continues from Redis, asks only for the new blocks
    thor.top += 100
    thor.txs.append(make_tx(top + 50, KEY, 0))
    n = thor.searches
    again = HaltHistory(deps)
    await again.refresh()
    assert thor.searches - n == 4 and len(again.state['changes']) == len(state['changes']) + 1
    assert again.state['to'][0] == top + 100

    # the node is down: the old data stays
    thor.down = True
    again._synced_at = 0
    await again.refresh()
    assert again.error and len(again.state['changes']) == len(state['changes']) + 1

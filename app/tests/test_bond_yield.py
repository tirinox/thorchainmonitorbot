from types import SimpleNamespace

import pytest

from comm.localization.eng_base import BaseLocalization
from comm.localization.rus import RussianLocalization
from jobs.scanner.block_result import BlockResult
from jobs.scanner.bond_yield import bond_yield_events, BondYieldDetector
from lib.config import Config
from lib.constants import THOR_BLOCK_TIME
from lib.date_utils import DAY
from lib.money import calculate_apy
from models.node_info import NodeInfo, BondProvider, NodeEventType, EventProviderBondChange
from notify.personal.bond_provider import PersonalBondProviderNotifier
from tests.fakes import FakeDB

NODE = 'thor1h4kjq4xrxsm7ajpkstqgp9jcwxlc8khyfpwkfr'
PROVIDER = 'thor1qht0hc2g4dgdlmf4lzut9uvvvtm99y7h906vju'
OTHER_WALLET = 'thor1xazgmh7sv0p393t9ntj6q9p52ahycc8jjlaap9'
BLOCK_NO = 28_767_914
CHURN_PERIOD_BLOCKS = 43_200  # 3 days


def _block(memos=(), code=0, log='', payouts=()):
    """The parts of a block of thornode's /thorchain/block the detector reads (shapes of mainnet #28767914/#28766910)"""
    return BlockResult.load_block({
        'header': {'time': '2026-11-21T10:00:00.000000000Z'},
        'begin_block_events': [],
        'end_block_events': [{'type': 'bond_yield', 'mode': 'EndBlock', 'node_address': NODE, **p} for p in payouts],
        'txs': [{
            'hash': f'6A2E17{i}',
            'result': {'code': code, 'log': log, 'events': []},
            'tx': {'body': {'memo': '', 'messages': [{
                '@type': '/types.MsgDeposit',
                'coins': [{'asset': 'THOR.RUNE', 'amount': '0', 'decimals': '0'}],
                'memo': memo,
                'signer': PROVIDER,
            }]}},
        } for i, memo in enumerate(memos)],
    }, BLOCK_NO)


def _prev_nodes(bps=0, target='', bond=1000.0):
    return [NodeInfo(status=NodeInfo.ACTIVE, node_address=NODE, active_block_height=BLOCK_NO - CHURN_PERIOD_BLOCKS,
                     bond_providers=[BondProvider(PROVIDER, bond, yield_bps=bps, payout_target=target)])]


def test_provider_fields_are_read_from_thornode():
    node = NodeInfo.from_json({'node_address': NODE, 'total_bond': '300', 'bond_providers': {
        'node_operator_fee': '1500',
        'providers': [{'bond_address': PROVIDER, 'bond': '100', 'bps': 7200, 'payout_target': 'pe'},
                      {'bond_address': OTHER_WALLET, 'bond': '200'}],
    }})
    a, b = node.bond_providers
    assert (a.yield_bps, a.payout_target) == (7200, 'pe')
    assert (b.yield_bps, b.payout_target) == (0, '')


def test_share_change_knows_what_was_before():
    [ev] = bond_yield_events(_block([f'BONDYIELD:{NODE}:5000']), _prev_nodes(7000, OTHER_WALLET))
    assert ev.type == NodeEventType.BOND_YIELD_SET and ev.address == NODE
    d = ev.data
    assert (d.bond_provider, d.bps, d.prev_bps, d.error) == (PROVIDER, 5000, 7000, '')
    assert d.payout_target == d.prev_payout_target == OTHER_WALLET  # an omitted target keeps the stored one
    assert d.is_changed


def test_zero_share_clears_the_target():
    [ev] = bond_yield_events(_block([f'bondyield:{NODE}:0:{OTHER_WALLET}']), _prev_nodes(7000, OTHER_WALLET))
    assert (ev.data.bps, ev.data.payout_target, ev.data.prev_bps) == (0, '', 7000)


def test_failed_tx_is_reported_with_its_reason():
    log = 'failed to execute message; message index: 0: bond yield is not enabled: unknown request'
    [ev] = bond_yield_events(_block([f'BONDYIELD:{NODE}:5000:{PROVIDER}'], code=99, log=log), _prev_nodes(7000))
    assert ev.data.error == log and ev.data.bps == 5000 and ev.data.prev_bps == 7000


def test_events_survive_without_the_previous_nodes():
    [ev] = bond_yield_events(_block([f'BONDYIELD:{NODE}:5000']), [])
    assert ev.data.prev_bps is None and ev.address == NODE


def test_other_deposits_are_not_bond_yield():
    block = _block([f'BOND:{NODE}', '=:BTC.BTC:bc1q', '', 'nonsense'])
    assert not BondYieldDetector.has_bond_yield(block)
    assert bond_yield_events(block, _prev_nodes()) == []


def test_payout_of_a_reward():
    payouts = [
        {'bps': '7000', 'payout_amount': '700000000', 'rebonded_amount': '300000000', 'reward_share': '1000000000',
         'payout_target': 'a2', 'provider_address': PROVIDER},
        {'bps': '0', 'payout_amount': '0', 'rebonded_amount': '500', 'reward_share': '500',
         'payout_target': '', 'provider_address': OTHER_WALLET},  # nothing is paid out: not an event
    ]
    block = _block(payouts=payouts)
    assert BondYieldDetector.has_bond_yield(block)
    [ev] = bond_yield_events(block, _prev_nodes(7000, 'a2', bond=1000.0))
    assert ev.type == NodeEventType.BOND_YIELD_PAYOUT
    d = ev.data
    assert (d.bond_provider, d.payout, d.rebonded, d.reward, d.bps, d.payout_target) == (PROVIDER, 7, 3, 10, 7000, 'a2')
    assert d.churn_period_sec == CHURN_PERIOD_BLOCKS * THOR_BLOCK_TIME
    assert d.apy == pytest.approx(calculate_apy(1000.0, 1010.0, d.churn_period_sec))  # of the whole reward


def test_bond_change_apy_counts_the_paid_out_part():
    # the reward is 10, 70% of it is paid out, so the bond grows by 3 only
    plain = EventProviderBondChange(PROVIDER, 1000.0, 1010.0, on_churn=True, churn_period_sec=3 * DAY)
    with_yield = EventProviderBondChange(PROVIDER, 1000.0, 1003.0, on_churn=True, churn_period_sec=3 * DAY,
                                         yield_bps=7000)
    assert with_yield.apy == pytest.approx(plain.apy)
    assert plain._replace(yield_bps=10000).apy is None


@pytest.mark.asyncio
async def test_notifier_tells_the_provider_and_the_wallet_that_is_paid():
    deps = SimpleNamespace(cfg=SimpleNamespace(as_float=lambda _key, default: default), db=FakeDB())
    notifier = PersonalBondProviderNotifier(deps)
    sent = []

    async def capture(addresses, events, **_):
        sent.append((addresses, events))

    notifier.group_and_send_messages = capture
    payout = {'bps': '10000', 'rebonded_amount': '0', 'provider_address': PROVIDER}
    await notifier.on_data(None, bond_yield_events(_block(payouts=[
        {**payout, 'payout_amount': '700000000', 'payout_target': OTHER_WALLET},
        {**payout, 'payout_amount': '1000', 'payout_target': 'a2'},  # dust, below min_bond_delta_to_react_rune
    ]), _prev_nodes()))

    [(addresses, [ev])] = sent
    assert addresses == {PROVIDER, OTHER_WALLET} and ev.data.payout == 7
    assert notifier.get_users_from_event(ev, {PROVIDER: ['u1'], OTHER_WALLET: ['u1', 'u2']}) == {'u1', 'u2'}


@pytest.mark.parametrize('loc_class', [BaseLocalization, RussianLocalization])
def test_texts(loc_class):
    loc = loc_class(Config(data={}))
    nodes = _prev_nodes(7000, OTHER_WALLET)
    events = bond_yield_events(_block([f'BONDYIELD:{NODE}:5000', f'BONDYIELD:{NODE}:0']), nodes)
    events += bond_yield_events(_block([f'BONDYIELD:{NODE}:5000'], code=1, log='not enabled'), nodes)
    events += bond_yield_events(_block(payouts=[{
        'bps': '5000', 'payout_amount': '500000000', 'rebonded_amount': '500000000',
        'payout_target': PROVIDER, 'provider_address': PROVIDER}]), nodes)
    events = [e._replace(usd_per_rune=2.0) for e in events]

    text = loc.notification_text_bond_provider_alert({PROVIDER: {NODE: events}}, None)
    lines = [line for line in text.splitlines() if '└' in line][1:]  # without the line of the node
    changed, turned_off, failed, payout = lines
    assert '50%' in changed and '70%' in changed and '6A2E170' in changed and OTHER_WALLET[-4:] in changed
    assert '70%' in turned_off and '6A2E171' in turned_off
    assert failed.strip().startswith('└ ❌') and 'not enabled' in failed
    assert loc.TEXT_BOND_YIELD_THIS_WALLET in payout and '$10' in payout and '50%' in payout

    menu = loc.text_bond_provision([(nodes[0], nodes[0].bond_providers[0])], usd_per_rune=2.0)
    assert '70%' in menu and OTHER_WALLET[-4:] in menu
    plain_menu = loc.text_bond_provision([(nodes[0], BondProvider(PROVIDER, 10.0))], usd_per_rune=2.0)
    assert '💸' not in plain_menu

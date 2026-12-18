from types import SimpleNamespace

import pytest

from api.aionode.types import ThorChainInfo
from lib.config import Config
from lib.date_utils import MINUTE
from lib.flagship import Flagship
from notify.public import chain_notify
from notify.public.chain_notify import HaltDebounce, debounce_halt, TradingHaltedNotifier
from tests.fakes import FakeDB

HALT, RESUME = 30 * MINUTE, 15 * MINUTE


def test_debounce_halt():
    # first sight: remembered, not posted
    rec, post = debounce_halt(None, True, 0, HALT, RESUME)
    assert rec == HaltDebounce(True) and not post

    up = HaltDebounce(False)
    # a halt is held back until it lasts the delay
    rec, post = debounce_halt(up, True, 100, HALT, RESUME)
    assert rec == HaltDebounce(False, 100) and not post
    rec, post = debounce_halt(rec, True, 100 + HALT - 1, HALT, RESUME)
    assert not post
    rec, post = debounce_halt(rec, True, 100 + HALT, HALT, RESUME)
    assert rec == HaltDebounce(True) and post

    # a resume needs its own (shorter) delay
    rec, post = debounce_halt(rec, False, 5000, HALT, RESUME)
    assert not post
    rec, post = debounce_halt(rec, False, 5000 + RESUME, HALT, RESUME)
    assert rec == HaltDebounce(False) and post


def test_debounce_flap_is_not_posted():
    rec = HaltDebounce(False)
    rec, _ = debounce_halt(rec, True, 0, HALT, RESUME)
    rec, post = debounce_halt(rec, False, 14 * MINUTE, HALT, RESUME)  # back up before the delay
    assert rec == HaltDebounce(False) and not post
    # the next halt counts from its own start
    rec, _ = debounce_halt(rec, True, 20 * MINUTE, HALT, RESUME)
    rec, post = debounce_halt(rec, True, 40 * MINUTE, HALT, RESUME)
    assert not post


def test_debounce_without_delay_posts_at_once():
    rec, post = debounce_halt(HaltDebounce(False), True, 0, 0, 0)
    assert rec == HaltDebounce(True) and post


def btc(halted):
    return {'BTC': ThorChainInfo(chain='BTC', pub_key='pk', address='addr', halted=halted)}


@pytest.mark.asyncio
@pytest.mark.parametrize('delay_on', [True, False])
async def test_notifier_honours_the_flag(monkeypatch, delay_on):
    db = FakeDB()
    deps = SimpleNamespace(db=db, flagship=Flagship(db), mimir_const_holder=None,
                           cfg=Config(data={'chain_halt_state': {'cooldown': '1s', 'max_hits_before_cd': 100}}))
    await deps.flagship.set_flag(TradingHaltedNotifier.FLAG_DELAY, delay_on)

    notifier = TradingHaltedNotifier(deps)
    posted = []

    async def collect(alert):
        posted.append([c.chain for c in alert.changed_chains])

    notifier.pass_data_to_listeners = collect

    clock = [1000.0]
    monkeypatch.setattr(chain_notify, 'now_ts', lambda: clock[0])

    await notifier.on_data(None, btc(False))  # first sight
    await notifier.on_data(None, btc(True))
    assert posted == ([] if delay_on else [['BTC']])

    clock[0] += 31 * MINUTE
    await notifier.on_data(None, btc(True))
    assert posted == [['BTC']]

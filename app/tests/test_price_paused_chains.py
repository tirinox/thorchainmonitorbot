from lib.constants import ETH_USDC_SYMBOL, TRON_USDT_SYMBOL
from models.pool_info import PoolInfo
from models.price import PriceHolder


def _pool(asset, rune, usd):
    return PoolInfo(asset, balance_asset=int(usd * 1e8), balance_rune=int(rune * 1e8), pool_units=1, status='Available')


POOLS = {
    ETH_USDC_SYMBOL: _pool(ETH_USDC_SYMBOL, 4_000_000, 1_600_000),  # frozen at $0.40
    TRON_USDT_SYMBOL: _pool(TRON_USDT_SYMBOL, 1_000_000, 500_000),  # live at $0.50
}
STABLES = [ETH_USDC_SYMBOL, TRON_USDT_SYMBOL]


def test_paused_chain_stable_pool_is_skipped():
    assert PriceHolder(STABLES).update_pools(POOLS).usd_per_rune == 0.42  # weighted, ETH dominates
    assert PriceHolder(STABLES, paused_chains=['ETH']).update_pools(POOLS).usd_per_rune == 0.5
    assert ETH_USDC_SYMBOL in PriceHolder(STABLES, paused_chains=['ETH']).stable_coins  # still a stable coin


def test_all_paused_falls_back_to_all_pools():
    assert PriceHolder(STABLES, paused_chains=['ETH', 'TRON']).update_pools(POOLS).usd_per_rune == 0.42

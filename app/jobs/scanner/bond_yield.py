from typing import List, Optional

from jobs.scanner.block_result import BlockResult
from jobs.scanner.tx import ThorMessageType
from lib.constants import thor_to_float, THOR_BLOCK_TIME
from lib.delegates import WithDelegates, INotified
from lib.depcont import DepContainer
from lib.logs import WithLogger
from models.memo import THORMemo, ActionType
from models.node_info import NodeInfo, NodeEvent, NodeEventType, BondProvider, EventBondYieldSet, \
    EventBondYieldPayout

EVENT_BOND_YIELD = 'bond_yield'


def bond_yield_events(block: BlockResult, prev_nodes: List[NodeInfo]) -> List[NodeEvent]:
    """
    Bond Yield of thornode: a bond provider sets the share of its future rewards that is paid out to a wallet
    by a deposit with the memo BONDYIELD:NODE:BPS:TARGET, the rest is rebonded as before.
    Makes the events of a block:
      - a BONDYIELD tx, a failed one too (the reason is the log of the tx)
      - a payout: thornode emits a "bond_yield" event for it when a churn pays the rewards
    prev_nodes are the nodes one block before: the previous share, the bond that earned the reward and
    the height of the previous churn. Without them (empty) the events only lack those details.
    """
    nodes = {n.node_address: n for n in prev_nodes}

    def find_node(node_address) -> NodeInfo:
        return nodes.get(node_address) or NodeInfo(node_address=node_address)

    def find_provider(node_address, address) -> Optional[BondProvider]:
        return next((bp for bp in find_node(node_address).bond_providers if bp.address == address), None)

    events = []

    for tx in block.txs:
        for message in tx.messages:
            if message.type != ThorMessageType.MsgDeposit:
                continue
            memo = THORMemo.parse_memo(message.memo, no_raise=True) if message.memo else None
            if not memo or memo.action != ActionType.BOND_YIELD:
                continue

            provider_address = message.get('signer', '')
            prev = find_provider(memo.node_address, provider_address)
            bps = int(memo.withdraw_portion_bp)
            target = memo.dest_address
            if tx.is_success:
                # thornode: 0 clears the target, an omitted target keeps the stored one
                target = '' if bps == 0 else (target or (prev.payout_target if prev else ''))

            events.append(NodeEvent.new(find_node(memo.node_address), NodeEventType.BOND_YIELD_SET, EventBondYieldSet(
                provider_address, bps, target,
                prev_bps=prev.yield_bps if prev else None,
                prev_payout_target=prev.payout_target if prev else '',
                tx_hash=tx.tx_hash,
                error=tx.error_message or ('' if tx.is_success else f'code {tx.code}'),
            )))

    # nodes become active only at a churn, so the newest active_block_height before this block is the previous churn
    prev_churn_height = max((n.active_block_height for n in prev_nodes if n.is_active), default=0)
    churn_period_sec = (block.block_no - prev_churn_height) * THOR_BLOCK_TIME if prev_churn_height else 0

    for ev in block.end_block_events:
        if ev.type != EVENT_BOND_YIELD:
            continue
        payout = thor_to_float(ev.get('payout_amount', 0))
        if payout <= 0:
            continue
        node_address, provider_address = ev.get('node_address', ''), ev.get('provider_address', '')
        prev = find_provider(node_address, provider_address)
        events.append(NodeEvent.new(find_node(node_address), NodeEventType.BOND_YIELD_PAYOUT, EventBondYieldPayout(
            provider_address, payout,
            rebonded=thor_to_float(ev.get('rebonded_amount', 0)),
            bps=int(ev.get('bps', 0)),
            payout_target=ev.get('payout_target', ''),
            bond=prev.rune_bond if prev else 0.0,
            churn_period_sec=churn_period_sec,
        )))

    return events


class BondYieldDetector(WithDelegates, INotified, WithLogger):
    """Block scanner -> the Bond Yield events of the block (see bond_yield_events) -> PersonalBondProviderNotifier"""

    def __init__(self, deps: DepContainer):
        super().__init__()
        self.deps = deps

    @staticmethod
    def has_bond_yield(block: BlockResult) -> bool:
        return any(ev.type == EVENT_BOND_YIELD for ev in block.end_block_events) or any(
            message.type == ThorMessageType.MsgDeposit and (message.memo or '').lower().startswith('bondyield:')
            for tx in block.txs for message in tx.messages
        )

    async def on_data(self, sender, block: BlockResult):
        if not self.has_bond_yield(block):
            return

        try:
            prev_nodes = await self.deps.node_cache.fetch_node_list(block.block_no - 1)
        except Exception as e:
            self.logger.warning(f'No nodes before block #{block.block_no}, Bond Yield events go without details: {e!r}')
            prev_nodes = []

        events = bond_yield_events(block, prev_nodes)
        self.logger.info(f'Block #{block.block_no}: {len(events)} Bond Yield events')
        await self.pass_data_to_listeners(events)

import json
import random
from typing import Dict, NamedTuple, List, Optional, Tuple

from api.aionode.types import ThorChainInfo
from lib.cooldown import Cooldown
from lib.date_utils import MINUTE, HOUR, now_ts
from lib.delegates import INotified, WithDelegates
from lib.depcont import DepContainer
from lib.logs import WithLogger
from models.chains import ChainAspect, AspectState, ChainAspectStatus, ChainStatusRow, ChainStatusTable


class AlertChainHalt(NamedTuple):
    changed_chains: List[ThorChainInfo]
    status_table: Optional[ChainStatusTable] = None


class HaltDebounce(NamedTuple):
    halted: bool  # the state the channels were last told of
    since: float = 0.0  # when the chain left that state (0: it has not)


def debounce_halt(rec: Optional[HaltDebounce], halted: bool, now: float,
                  halt_delay: float, resume_delay: float) -> Tuple[HaltDebounce, bool]:
    """
    A halt is told of only when it has lasted `halt_delay`, a resume when it has lasted `resume_delay`:
    a chain that flaps back within the delay is not posted at all. Returns the new record and whether to post.
    """
    if rec is None:  # first sight: nothing to compare with
        return HaltDebounce(halted), False
    if halted == rec.halted:
        return HaltDebounce(halted), False
    since = rec.since or now
    if now - since >= (halt_delay if halted else resume_delay):
        return HaltDebounce(halted), True
    return HaltDebounce(rec.halted, since), False


class ChainIncidentTracker(WithLogger):
    """
    Remembers when every chain aspect (scanning/trading/LP/signing) was last seen paused.
    The infographic uses it to mark recently recovered aspects as "unstable" (a yellow dot),
    even though they are available again right now.
    """

    KEY_LAST_INCIDENT = 'Chain:LastIncident'

    def __init__(self, deps: DepContainer, window_sec: float):
        super().__init__()
        self.deps = deps
        self.window_sec = window_sec

    @staticmethod
    def _field(chain: str, aspect: str):
        return f'{chain}:{aspect}'

    async def register(self, paused_flags: Dict[str, Dict[str, Optional[bool]]]):
        """
        Save "now" as the last incident timestamp for every aspect that is paused at the moment.
        """
        now = now_ts()
        fresh = {
            self._field(chain, aspect): now
            for chain, aspects in paused_flags.items()
            for aspect, paused in aspects.items()
            if paused
        }
        if not fresh:
            return

        db = await self.deps.db.get_redis()
        await db.hset(self.KEY_LAST_INCIDENT, mapping={k: str(v) for k, v in fresh.items()})

    async def recent_incidents(self) -> Dict[str, float]:
        """
        Returns "{chain}:{aspect}" -> seconds since the last incident, for recent incidents only.
        Outdated records are pruned along the way, so the hash does not grow forever.
        """
        db = await self.deps.db.get_redis()
        raw = await db.hgetall(self.KEY_LAST_INCIDENT)
        if not raw:
            return {}

        now, recent, outdated = now_ts(), {}, []
        for field, raw_ts in raw.items():
            try:
                ago = now - float(raw_ts)
            except (TypeError, ValueError):
                outdated.append(field)
                continue

            if 0 <= ago <= self.window_sec:
                recent[field] = ago
            else:
                outdated.append(field)

        if outdated:
            await db.hdel(self.KEY_LAST_INCIDENT, *outdated)

        return recent

    def aspect_status(self, chain: str, aspect: str, paused: Optional[bool],
                      recent: Dict[str, float]) -> ChainAspectStatus:
        if paused is None:
            return ChainAspectStatus(AspectState.UNKNOWN)
        elif paused:
            return ChainAspectStatus(AspectState.PAUSED)
        else:
            return ChainAspectStatus(AspectState.AVAILABLE, recent.get(self._field(chain, aspect)))


class TradingHaltedNotifier(INotified, WithDelegates, WithLogger):
    def __init__(self, deps: DepContainer):
        super().__init__()
        self.deps = deps

        self.cooldown_sec = self.deps.cfg.as_interval('chain_halt_state.cooldown', 10 * MINUTE)
        self.max_hits_before_cd = self.deps.cfg.as_int('chain_halt_state.max_hits_before_cd', 5)
        recent_window = self.deps.cfg.as_interval('chain_halt_state.recent_incident_window', 2 * HOUR)
        self.incident_tracker = ChainIncidentTracker(deps, recent_window)
        self.halt_delay = self.deps.cfg.as_interval('chain_halt_state.halt_delay', 30 * MINUTE)
        self.resume_delay = self.deps.cfg.as_interval('chain_halt_state.resume_delay', 15 * MINUTE)
        self.logger.info(f'Chain Halt cooldown: {self.cooldown_sec} sec, max hits: {self.max_hits_before_cd}, '
                         f'recent incident window: {recent_window} sec, '
                         f'delay: halt {self.halt_delay} sec, resume {self.resume_delay} sec '
                         f'(flag "{self.FLAG_DELAY}")')

    # the delay is switched off from the dashboard (Flags); off, every change is posted at once
    FLAG_DELAY = 'public:chain_halt:delay'

    def _dbg_randomize_chain_dic_halted(self, data: Dict[str, ThorChainInfo]):
        for item in data.values():
            item.halted = random.uniform(0, 1) > 0.5
        return data

    def _make_spam_control(self, chain: str):
        return Cooldown(
            self.deps.db, f'TradingHalted:{chain}',
            self.cooldown_sec, max_times=self.max_hits_before_cd
        )

    async def _can_notify_on_chain(self, chain: str):
        if not chain:
            return False
        can_do = await self._make_spam_control(chain).can_do()
        if not can_do:
            self.logger.warning(f"Attention! {chain} halt state changed again, but spam control didn't let it through")
        return can_do

    def _paused_flags(self, info: ThorChainInfo) -> Dict[str, Optional[bool]]:
        """
        Which aspects of this chain are paused right now? None means "no data" (mimir is not loaded yet).
        """
        chain = info.chain.upper()
        mimir = self.deps.mimir_const_holder
        mimir_loaded = mimir is not None and mimir.is_loaded

        # Inbound addresses do not report signing halts, so it comes from Mimir only
        signing_paused = bool(mimir.get_constant(f'HALTSIGNING{chain}')) if mimir_loaded else None

        # The global PAUSELP switch is not reflected in `chain_lp_actions_paused` either
        lp_paused = info.chain_lp_actions_paused or (bool(mimir.get_constant('PAUSELP')) if mimir_loaded else False)

        return {
            ChainAspect.SCANNING: info.halted,
            ChainAspect.TRADING: info.chain_trading_paused or info.global_trading_paused,
            ChainAspect.LP: lp_paused,
            ChainAspect.SIGNING: signing_paused,
        }

    async def build_status_table(self, data: Dict[str, ThorChainInfo],
                                 changed_chains: List[ThorChainInfo] = None) -> ChainStatusTable:
        """
        Builds the full network status snapshot for the infographic: one row per chain,
        one cell per aspect, plus "recently recovered" marks from the incident tracker.
        """
        paused_flags = {
            chain: self._paused_flags(info)
            for chain, info in data.items() if info.is_ok
        }

        await self.incident_tracker.register(paused_flags)
        recent = await self.incident_tracker.recent_incidents()

        changed_names = {c.chain for c in changed_chains} if changed_chains else set()

        rows = [
            ChainStatusRow(
                chain=chain,
                aspects={
                    aspect: self.incident_tracker.aspect_status(chain, aspect, paused, recent)
                    for aspect, paused in aspects.items()
                },
                changed=chain in changed_names,
            )
            for chain, aspects in sorted(paused_flags.items())
        ]

        return ChainStatusTable(rows=rows, recent_window_sec=self.incident_tracker.window_sec)

    async def on_data(self, sender, data: Dict[str, ThorChainInfo]):
        # data = self._dbg_randomize_chain_dic_halted(data)

        if await self.deps.flagship.is_flag_set(self.FLAG_DELAY):
            halt_delay, resume_delay = self.halt_delay, self.resume_delay
        else:
            halt_delay = resume_delay = 0

        db = await self.deps.db.get_redis()
        saved = await db.hgetall(self.KEY_HALT_ANNOUNCED) or {}
        now = now_ts()
        changed_chains, updates = [], {}

        for chain, new_info in data.items():
            new_info: ThorChainInfo
            if not new_info.is_ok:
                continue
            old_rec = self._parse_record(saved.get(chain))
            rec, publish = debounce_halt(old_rec, new_info.halted, now, halt_delay, resume_delay)
            if publish and await self._can_notify_on_chain(chain):
                changed_chains.append(new_info)
            if rec != old_rec:
                updates[chain] = json.dumps(list(rec))

        if updates:
            await db.hset(self.KEY_HALT_ANNOUNCED, mapping=updates)

        # this also keeps the incident history up to date, so it must run on every tick
        status_table = await self.build_status_table(data, changed_chains)

        if changed_chains:
            await self.pass_data_to_listeners(AlertChainHalt(changed_chains, status_table))

            # after notification trigger the involved cooldown timers
            for chain_info in changed_chains:
                chain_info: ThorChainInfo
                await self._make_spam_control(chain_info.chain).do()

    # chain -> [halted, since]: the halt state last posted and since when the chain is out of it
    KEY_HALT_ANNOUNCED = 'Chain:HaltAnnounced'

    @staticmethod
    def _parse_record(raw) -> Optional[HaltDebounce]:
        try:
            halted, since = json.loads(raw)
            return HaltDebounce(bool(halted), float(since))
        except (TypeError, ValueError):
            return None

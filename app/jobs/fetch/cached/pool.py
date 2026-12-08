import json
from contextlib import suppress
from json import JSONDecodeError
from typing import Optional, List, Dict, Iterable

from redis.asyncio import Redis
from tqdm import tqdm

from jobs.fetch.cached.base import CachedDataSource
from lib.constants import THOR_BLOCK_TIME
from lib.date_utils import parse_timespan_to_seconds, DAY
from lib.depcont import DepContainer
from lib.utils import grouper, parallel_run_in_groups
from models.pool_info import PoolInfo, PoolInfoMap, parse_thor_pools
from models.price import PriceHolder


class PoolCache(CachedDataSource[PriceHolder]):
    def __init__(self, deps: DepContainer):
        super().__init__(cache_period=THOR_BLOCK_TIME, retry_times=5, retry_exponential_growth_factor=2)
        self.deps = deps
        self._pool_cache_saves = 0
        self._pool_cache_clear_every = 1000

        self.stable_coins = deps.cfg.stable_coins

        self.pool_cache_max_age = parse_timespan_to_seconds(deps.cfg.price.pool_cache_max_age)
        assert self.pool_cache_max_age > 0

        # the latest pools are fetched about every block, but only every Nth block goes to the history cache
        self.pool_cache_save_every_blocks = max(1, deps.cfg.as_int('price.pool_cache_save_every_blocks', 10))
        self._last_saved_block = 0

    async def _cache_redis(self) -> Redis:
        keydb = getattr(self.deps, 'keydb', None)
        if keydb is not None:
            return await keydb.get_redis()
        return await self.deps.db.get_redis()

    async def get_usd_per_rune(self) -> float:
        ph = await self.deps.pool_cache.get()
        if not ph or not ph.usd_per_rune:
            raise RuntimeError('USD per RUNE is not available in the pool cache!')
        return ph.usd_per_rune

    async def get_pools(self) -> PoolInfoMap:
        """
        Get the current pools from the cache.
        If the cache is empty, it will fetch the pools from THORChain.
        """
        ph = await self.deps.pool_cache.get()
        if not ph or not ph.pool_info_map:
            self.logger.warning('Pool cache is empty! Fetching pools from THORChain...')
            ph = await self._load()
        return ph.pool_info_map

    async def _load(self) -> PriceHolder:
        current_pools = await self.load_pools()

        # sometimes clear the cache
        await self.automatic_clear()

        paused = [c for c, info in self.deps.chain_info.state_dict.items() if info.trading_paused]
        ph = PriceHolder(self.stable_coins, paused_chains=paused)
        ph.update_pools(current_pools)
        return ph

    async def load_as_price_holder(self, height, caching=True) -> PriceHolder:
        pool_map = await self.load_pools(height=height, caching=caching)
        ph = PriceHolder(self.stable_coins)
        ph.update_pools(pool_map)
        return ph

    async def load_pools(self, height=None, caching=True) -> PoolInfoMap:
        if caching:
            if height is None:
                # latest
                pool_map = await self._fetch_pool_data_from_thornode()
                cache_key = await self.deps.last_block_cache.get_thor_block()
                if cache_key:
                    if abs(cache_key - self._last_saved_block) >= self.pool_cache_save_every_blocks:
                        await self._save_historic_data(cache_key, pool_map)
                        self._last_saved_block = cache_key
                else:
                    self.logger.error(f'Last thor block = {cache_key}. Cannot save to cache!')
            else:
                pool_map = await self._load_history_data(subkey=height)
                if not pool_map:
                    pool_map = await self._fetch_pool_data_from_thornode(height)
                    await self._save_historic_data(height, pool_map)
        else:
            pool_map = await self._fetch_pool_data_from_thornode(height)
        return pool_map

    async def load_pools_at(self, height, ts, pools: Iterable[str]) -> PoolInfoMap:
        """
        Historical pool states. THORNodes keep only recent state (about a month), so when none of them
        can serve the height, the given pools are rebuilt from Midgard as of the moment ts.
        """
        try:
            return await self.load_pools(height=height, caching=True)
        except RuntimeError as e:
            self.logger.warning(f'{e} Rebuilding pools {sorted(pools)} from Midgard at {ts = }...')
            pool_map = await self.load_pools_from_midgard(ts, pools)
            if not pool_map:
                raise
            return pool_map

    async def load_pools_from_midgard(self, ts, pools: Iterable[str]) -> PoolInfoMap:
        """
        Partial pool map from Midgard's depth history: only the given pools, each with Midgard's USD price
        (there are no stable coin pools to price RUNE). It is the state at the end of the 5-min interval
        that contains ts. Not cached: other readers of the height cache expect complete maps.
        """
        pool_map = {}
        for name in pools:  # one by one: Midgard stalls on bursts of parallel requests
            entry = await self.deps.midgard_connector.query_pool_depth_at(name, ts)
            # a pool that did not exist at that moment comes back with zero depths
            if entry and entry.asset_depth and entry.rune_depth:
                pool_map[name] = entry.to_pool_info(name)
        return pool_map

    async def _fetch_pool_data_from_thornode(self, height=None) -> PoolInfoMap:
        try:
            thor_pools = await self.deps.thor_connector.query_pools(height)

            # in case of empty response, try to load from the archive
            if not thor_pools:
                thor_pools = await self.deps.thor_connector_archive.query_pools(height)

            # still empty?
            if not thor_pools:
                raise RuntimeError(f'No thor pools found for height {height}!')

            return parse_thor_pools(thor_pools)
        except (TypeError, IndexError, JSONDecodeError) as e:
            self.logger.error(f'thor_connector.query_pools failed! Err: {e} at {height = }')
            raise

    @staticmethod
    def convert_pool_list_to_dict(pool_list: List[PoolInfo]) -> Dict[str, PoolInfo]:
        return {p.asset: p for p in pool_list} if pool_list else {}

    async def load_historic_data(self,
                                 blocks_ago,
                                 block_interval: int = 10,
                                 forced=False,
                                 group_size=10,
                                 use_tqdm=False):
        current_block = await self.deps.last_block_cache.get_thor_block()
        if not current_block:
            raise RuntimeError(f'current_block = {current_block}. Cannot load historic data!')

        block_heights = list(range(current_block, current_block - blocks_ago, -abs(block_interval)))

        async def load_for_block(block_no):
            pool_map = await self.load_pools(height=block_no, caching=not forced)
            if not pool_map:
                self.logger.warning(f'Pool map is empty for block #{block_no}. Skipping...')
            return pool_map

        tasks = [load_for_block(block_no) for block_no in block_heights]

        results = await parallel_run_in_groups(
            tasks,
            concurrency=group_size,
            delay=0.0,
            use_tqdm=use_tqdm
        )

        return results  # Optionally, filter or process this further

    DB_KEY_POOL_INFO_HASH = 'PoolInfo:hashtable_v2'

    async def clear(self, max_age=1000 * DAY):
        r = await self._cache_redis()

        top_block = await self.deps.last_block_cache.get_thor_block()
        if top_block is None or top_block < 1:
            self.logger.warning(f'Failed to get top block from the store ({top_block = })')
            return

        min_block = int(max(1, top_block - max_age / THOR_BLOCK_TIME))
        block_numbers = await r.hkeys(self.DB_KEY_POOL_INFO_HASH)

        cache_size = len(block_numbers)
        blocks_to_delete = [b for b in block_numbers if int(b) < min_block or int(b) > top_block]
        self.logger.info(f'Cache size: {cache_size}, entries to delete: {len(blocks_to_delete)}')

        for block_number in blocks_to_delete:
            await r.hdel(self.DB_KEY_POOL_INFO_HASH, block_number)

        self.logger.info('Cache cleared successfully!')

    async def _save_historic_data(self, subkey, pool_map: PoolInfoMap):
        if not pool_map:
            self.logger.warning(f'Pool map is empty for {subkey = }. Cannot save to cache!')
            return

        if not subkey:
            self.logger.error('Subkey is empty! Cannot save to cache!')
            return

        r = await self._cache_redis()
        j_pools = json.dumps({key: p.to_dict() for key, p in pool_map.items()})
        await r.hset(self.DB_KEY_POOL_INFO_HASH, str(subkey), j_pools)

    async def _load_history_data(self, subkey) -> Optional[PoolInfoMap]:
        try:
            r = await self._cache_redis()
            cached_item = await r.hget(self.DB_KEY_POOL_INFO_HASH, str(subkey))
            if cached_item:
                raw_dict = json.loads(cached_item)
                pool_map = {k: PoolInfo.from_dict_brief(it) for k, it in raw_dict.items()}
                if all(p is not None for p in pool_map.values()):
                    return pool_map
        except (TypeError, ValueError):
            self.logger.warning(f'Failed to load PoolInfoMap from the cache ({subkey = })')
            return None

    async def purge(self):
        r = await self._cache_redis()
        await r.delete(self.DB_KEY_POOL_INFO_HASH)

    async def automatic_clear(self):
        # sometimes clear the cache
        self.logger.info('Automatic cache clearing...')
        with suppress(Exception):
            if self._pool_cache_saves % self._pool_cache_clear_every == 0:
                self.logger.info('Clearing the cache...')
                await self.clear(self.pool_cache_max_age)
            self._pool_cache_saves += 1

    async def scan_all_keys(self, hash_name=DB_KEY_POOL_INFO_HASH, scan_batch_size: int = 1000):
        r = await self._cache_redis()
        cursor = 0
        while True:
            cursor, data = await r.hscan(name=hash_name, cursor=cursor, count=scan_batch_size)
            if cursor == 0:
                break
            for block_no, v in data.items():
                yield int(block_no), v

    @staticmethod
    def thin_out_heights(block_heights: Iterable[int], min_distance: int = 10) -> list[int]:
        """
        Heights to delete so that the remaining ones are at least min_distance blocks apart.
        The lowest height always stays.
        """
        to_delete = []
        last = None
        for h in sorted(set(block_heights)):
            if last is None or h - last >= min_distance:
                last = h
            else:
                to_delete.append(h)
        return to_delete

    async def get_thin_out_keys(self,
                                min_distance: int = 10,
                                scan_batch_size: int = 10000,
                                max_keys_to_scan: Optional[int] = None,
                                ) -> list[str]:
        """
        max_keys_to_scan stops the scan early (HSCAN order is arbitrary, so it is only good for a quick trial);
        None scans the whole hash.
        """
        r = await self._cache_redis()
        hash_name = self.DB_KEY_POOL_INFO_HASH

        cursor = 0
        block_heights = []

        # We don’t know total size, so we use tqdm without total
        pbar = tqdm(desc="Scanning Redis hash", unit="keys")

        while True:
            cursor, data = await r.hscan(name=hash_name, cursor=cursor, count=scan_batch_size)
            new_keys = 0

            for key in data.keys():
                try:
                    block_heights.append(int(key))
                    new_keys += 1
                except ValueError:
                    continue

            pbar.update(new_keys)

            if max_keys_to_scan and len(block_heights) >= max_keys_to_scan:
                self.logger.warning(f"Reached max keys to scan: {max_keys_to_scan}. Stopping scan.")
                break

            if cursor == 0:
                break

        pbar.close()

        self.logger.info(f'Scanned {len(block_heights)} keys. Thinning out...')
        return [str(h) for h in self.thin_out_heights(block_heights, min_distance)]

    async def backup_hash(self,
                          hash_name: str = DB_KEY_POOL_INFO_HASH,
                          backup_name: str = "",
                          scan_batch_size: int = 1000
                          ):
        r = await self._cache_redis()

        backup_name = backup_name or f"{hash_name}__backup"
        cursor = 0

        while True:
            cursor, data = await r.hscan(name=hash_name, cursor=cursor, count=scan_batch_size)
            if data:
                await r.hset(backup_name, mapping=data)
            if cursor == 0:
                break

        self.logger.info(f"Backed up hash '{hash_name}' to '{backup_name}' with batched copy.")

    async def delete_keys_batched(self, keys):
        if not keys:
            self.logger.warning("No keys to delete.")
            return

        r = await self._cache_redis()
        for batch in tqdm(grouper(1000, keys)):
            await r.hdel(self.DB_KEY_POOL_INFO_HASH, *batch)

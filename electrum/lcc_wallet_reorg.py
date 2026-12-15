"""Reconcile short Hive forks without rolling back the active wallet first."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace

from . import constants
from .blockchain import BlockchainManager, HEADER_SIZE, hash_raw_header
from .lcc_experimental_catchup import _lcc_decode_header_batch, run_experimental_catchup
from .lcc_experimental_hive_spv import wallet_hive_sync_enabled
from .lcc_header_rules import FIRST_HIVE_BLOCK_HEIGHT


MAX_REORG_DEPTH = 48


async def _common_ancestor(interface, chain, height):
    first = max(FIRST_HIVE_BLOCK_HEIGHT, constants.net.max_checkpoint(), height - MAX_REORG_DEPTH)
    if first >= height:
        raise RuntimeError("Cannot replace headers at the Hive boundary")
    count = height - first + 1
    response = await interface.session.send_request(
        'blockchain.block.headers', [first, count], timeout=20)
    headers = _lcc_decode_header_batch(response, count)
    if len(headers) != count:
        raise RuntimeError("Incomplete fork history")
    hashes = [hash_raw_header(raw) for raw in headers]
    for i, raw in enumerate(headers[1:]):
        if raw[4:36][::-1].hex() != hashes[i]:
            raise RuntimeError("Unlinked fork history")
    if chain.check_hash(height, hashes[-1]):
        raise RuntimeError("Server changed branches during recovery")
    for i in reversed(range(count - 1)):
        if chain.check_hash(first + i, hashes[i]):
            return first + i, hashes[-1]
    raise RuntimeError("Hive fork exceeds the automatic recovery limit")


async def _stage_prefix(source, folder, ancestor):
    remaining = (ancestor + 1) * HEADER_SIZE
    with source.open('rb') as src, (folder / 'blockchain_headers').open('xb') as dst:
        while remaining:
            data = src.read(min(remaining, 2 ** 20))
            if not data:
                raise RuntimeError("Incomplete local header history")
            dst.write(data)
            remaining -= len(data)
            await asyncio.sleep(0)
    chain = BlockchainManager(headers_dir=folder).get_best_chain()
    if chain.height() != ancestor:
        raise RuntimeError("Invalid staged prefix")
    return chain


async def recover_wallet_tip(interface, announced, peers):
    """Replace only a validated, strictly heavier suffix. No work on normal appends."""
    from .interface import Interface

    network = interface.network
    chain = interface.blockchain
    session = interface.session
    old_height = chain.height()
    old_tip = chain.get_hash(old_height)
    height = announced['block_height']
    source = chain.path()

    def selected():
        return (interface.is_main_server() and interface.session is session
                and interface.blockchain is chain and network.blockchain() is chain
                and wallet_hive_sync_enabled(network) and not network.config.NETWORK_PROXY_ENABLED)

    def check_original():
        if (not selected() or chain.parent is not None or chain.get_max_child() is not None
                or chain.height() != old_height or chain.get_hash(old_height) != old_tip
                or source.is_symlink() or source.stat().st_size != (old_height + 1) * HEADER_SIZE):
            raise RuntimeError("Selected Hive chain or connection changed")

    if not peers or height <= old_height:
        raise RuntimeError("Recovery requires a higher server tip and Hive peers")
    check_original()
    ancestor, replacement_hash = await _common_ancestor(interface, chain, old_height)
    check_original()
    # Validate in an isolated manager. The ordinary SPV verifier still checks
    # every replacement header, including the first one after the split.
    with TemporaryDirectory(prefix='.hive-reorg-', dir=source.parent) as tmp:
        candidate = await _stage_prefix(source, Path(tmp), ancestor)
        if candidate.get_hash(ancestor) != chain.get_hash(ancestor):
            raise RuntimeError("Staged ancestor changed")
        staging = SimpleNamespace(
            blockchain=candidate, is_main_server=selected, session=session, logger=interface.logger,
            network=SimpleNamespace(blockchain=lambda: candidate, config=network.config, bhi_lock=asyncio.Lock()),
        )
        staging.lcc_collect_hive_candidate = MethodType(Interface.lcc_collect_hive_candidate, staging)
        # Bound staging to one normal batch. Longer gaps resume on the normal path.
        end = min(height, ancestor + 96)
        while candidate.height() < end:
            previous = candidate.height()
            await run_experimental_catchup(staging, start_height=previous + 1,
                                           max_headers=end - previous, wallet_peers=peers)
            if not previous < candidate.height() <= end:
                raise RuntimeError("Invalid staged catchup progress")
        if (not candidate.check_hash(old_height, replacement_hash)
                or (end == height and not candidate.check_header(announced))):
            raise RuntimeError("Replacement conflicts with server announcement")
        remote = await session.send_request('blockchain.block.header', [end], timeout=20)
        if (not isinstance(remote, str) or len(remote) != 160
                or not candidate.check_hash(end, hash_raw_header(bytes.fromhex(remote)))):
            raise RuntimeError("Server changed branches during validation")
        if candidate.get_chainwork(after_height=ancestor) <= chain.get_chainwork(after_height=ancestor):
            raise RuntimeError("Replacement does not have greater cumulative work")
        with candidate.path().open('rb+') as f:
            os.fsync(f.fileno())
        async with network.bhi_lock:
            with chain.lock:
                check_original()
                generation, earliest = chain.lcc_reorg or (0, ancestor)
                os.replace(candidate.path(), source)
                chain.update_size()
                chain.lcc_reorg = (generation + 1, min(ancestor, earliest))
        interface.logger.info("Verified Hive reorg at %d, replaced %d headers, now at %d",
                              ancestor, old_height - ancestor, end)

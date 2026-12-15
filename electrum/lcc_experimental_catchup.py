
"""Experimental LCC PoW/Hive header catchup.

Not a full-consensus validator. Never enabled by default.
"""

import asyncio
from collections import deque
import os

from .blockchain import deserialize_header, hash_header
from .lcc_header_rules import (
    FIRST_HIVE_BLOCK_HEIGHT,
    classify_header,
)
from .lcc_experimental_hive_spv import (
    accept_first_hive_spv, verify_wallet_hive_header_context, wallet_hive_sync_enabled,
)
from .lcc_p2p_blocks import HiveBlockPeerPool, LCCP2PError



class HiveParentMismatch(RuntimeError):
    """A downloaded batch does not extend the selected local tip."""


# LCC_EXPERIMENTAL_HEADER_BATCH_V1
def _lcc_decode_header_batch(reply, requested):
    """Decode ElectrumX headers without trusting remote metadata."""
    if (
        type(requested) is not int
        or not 1 <= requested <= 96
        or not isinstance(reply, dict)
    ):
        raise ValueError("Invalid header batch arguments")

    count = reply.get("count")

    if (
        type(count) is not int
        or not 0 <= count <= requested
    ):
        raise ValueError("Invalid ElectrumX header count")

    has_hex = "hex" in reply
    has_list = "headers" in reply

    if has_hex == has_list:
        raise ValueError("Ambiguous ElectrumX header encoding")

    if has_hex:
        value = reply["hex"]

        if (
            not isinstance(value, str)
            or len(value) != count * 160
        ):
            raise ValueError("Invalid concatenated headers")

        try:
            raw = bytes.fromhex(value)
        except ValueError as exc:
            raise ValueError("Invalid header hex") from exc

        if len(raw) != count * 80:
            raise ValueError("Incorrect header byte count")

        return tuple(
            raw[i * 80:(i + 1) * 80]
            for i in range(count)
        )

    values = reply["headers"]

    if not isinstance(values, (list, tuple)):
        raise ValueError("Invalid header array")

    if len(values) != count:
        raise ValueError("Header array count mismatch")

    decoded = []

    for item in values:
        if not isinstance(item, str) or len(item) != 160:
            raise ValueError("Invalid individual header")

        try:
            raw = bytes.fromhex(item)
        except ValueError as exc:
            raise ValueError("Invalid header hex") from exc

        if len(raw) != 80:
            raise ValueError("Invalid header length")

        decoded.append(raw)

    return tuple(decoded)



# LCC_EXPERIMENTAL_HIVE_FULLBLOCK_PREFETCH_V1
class _LCCExperimentalHiveP2PPrefetch:
    """Fetch full blocks and historical inclusion evidence ahead of acceptance."""

    WINDOW_SIZE = 6
    BCT_CONCURRENCY = 3

    def __init__(
        self, batch_headers, start_height, chain_path, *, wallet_peers=None, wallet_interface=None,
    ):
        self.enabled = wallet_peers is not None or (
            os.environ.get(
                "ELECTRUM_LCC_EXPERIMENTAL_HIVE_PREFETCH"
            ) == "1"
        )

        self.tasks = {}
        self.peers = None
        self.pending = deque()
        self.pool = None
        self.retries = 0
        self.bct_ready = 0
        self.bct_failures = 0
        self.wallet_interface = wallet_interface
        self.bct_heights = set()

        if not self.enabled:
            return

        self.peers = (
            tuple(wallet_peers) if wallet_peers is not None else self._laboratory_peers(chain_path)
        )
        self.pool = HiveBlockPeerPool(self.peers)
        expected_parent = None
        if wallet_interface is not None:
            expected_parent = wallet_interface.blockchain.get_hash(start_height - 1)
            self.bct_slots = asyncio.Semaphore(self.BCT_CONCURRENCY)
            self.bct_locks = {}

        for offset, raw in enumerate(batch_headers):
            height = start_height + offset
            header = deserialize_header(raw, height)
            linked = expected_parent is not None and header["prev_block_hash"] == expected_parent
            expected_parent = hash_header(header) if linked else None
            if classify_header(height, header["version"], header["nonce"]) == "hive":
                self.pending.append((height, header))
                if linked:
                    self.bct_heights.add(height)

    @staticmethod
    def _laboratory_peers(chain_path):
        import ipaddress
        from pathlib import Path

        if os.environ.get(
            "ELECTRUM_LCC_EXPERIMENTAL_HIVE_SPV"
        ) != "1":
            raise ValueError("Experimental SPV opt-in required")

        path = Path(chain_path)

        if (
            path.name != "blockchain_headers"
            or not path.parent.name.startswith(
                "beta2-hive-experimental-"
            )
        ):
            raise ValueError("Non-isolated blockchain path")

        value = os.environ.get(
            "ELECTRUM_LCC_EXPERIMENTAL_HIVE_PREFETCH_PEERS",
            "",
        )

        parts = [x.strip() for x in value.split(",") if x.strip()]

        if not 1 <= len(parts) <= 4:
            raise ValueError(
                "Configure 1-4 explicit IPv4 P2P peers"
            )

        peers = []

        for item in parts:
            address, separator, port_text = item.rpartition(":")

            if not separator or not port_text.isdecimal():
                raise ValueError("Invalid P2P peer address")

            address = str(ipaddress.IPv4Address(address))
            port = int(port_text)

            if not 1 <= port <= 65535:
                raise ValueError("Invalid P2P peer port")

            peer = (address, port)

            if peer not in peers:
                peers.append(peer)

        return tuple(peers)

    async def _fetch(self, header):
        block = await self.pool.fetch(header)
        height = header["block_height"]
        if height in self.bct_heights:
            await self._prefetch_bct(height, block["structure"]["bct_reference"])
        return block

    async def _prefetch_bct(self, height, reference):
        from aiorpcx.jsonrpc import CodeMessageError
        from .interface import NetworkException
        from .lcc_bct import BEE_GESTATION, BEE_LIFESPAN
        from .lcc_bct_proof import BCTProofError, fetch_bct_inclusion_evidence

        txid, bct_height = reference
        age = height - bct_height
        if bct_height <= 0 or not BEE_GESTATION <= age <= BEE_GESTATION + BEE_LIFESPAN:
            return

        interface = self.wallet_interface
        # A per-reference lock avoids competing RPCs for the same BCT. The
        # normal inclusion cache still validates the selected header hash.
        lock = self.bct_locks.setdefault((txid.lower(), bct_height), asyncio.Lock())
        async with lock, self.bct_slots:
            if (
                not interface.is_main_server()
                or interface.blockchain is not interface.network.blockchain()
            ):
                return
            try:
                await fetch_bct_inclusion_evidence(
                    interface=interface, network=interface.network, txid=txid, bct_height=bct_height,
                )
                self.bct_ready += 1
            except (BCTProofError, CodeMessageError, NetworkException, OSError) as exc:
                self.bct_failures += 1
                interface.logger.debug("Could not prefetch BCT evidence for Hive block %d: %s", height, exc)

    def start(self):
        while self.pending and len(self.tasks) < self.WINDOW_SIZE:
            height, header = self.pending.popleft()
            self.tasks[height] = (header, asyncio.create_task(self._fetch(header)))

    async def get(self, height):
        # The chain can already contain some of this batch's headers.
        for skipped in tuple(self.tasks):
            if skipped >= height:
                break
            _, task = self.tasks[skipped]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            del self.tasks[skipped]
        while self.pending and self.pending[0][0] < height:
            self.pending.popleft()
        self.start()
        if height not in self.tasks:
            raise RuntimeError(f"Missing prefetched Hive block at {height}")

        candidate, task = self.tasks[height]
        try:
            result = await task
        except (OSError, asyncio.TimeoutError, LCCP2PError):
            self.retries += 1
            await asyncio.sleep(0.3)
            result = await self._fetch(candidate)
        del self.tasks[height]
        self.start()
        return result

    async def close(self):
        tasks = [task for _, task in self.tasks.values()]
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self.tasks.clear()
            if self.pool is not None:
                await self.pool.close()


# LCC_BETA2_BHI_DEADLOCK_FIX_V4
import asyncio as _lcc_asyncio
from contextvars import ContextVar as _LCCContextVar

_lcc_bhi_owner = _LCCContextVar(
    "lcc_beta2_bhi_owner",
    default=None,
)

class _LCCAlreadyLockedContext:
    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc, tb):
        return False


async def run_experimental_catchup(
    interface,
    *,
    start_height,
    max_headers=96,
    max_seconds=70,
    wallet_peers=None,
):
    wallet_preview = wallet_peers is not None
    if wallet_preview:
        if (
            not wallet_peers
            or not wallet_hive_sync_enabled(interface.network)
            or interface.network.config.NETWORK_PROXY_ENABLED
            or not interface.is_main_server()
        ):
            raise RuntimeError("Experimental wallet sync is unavailable on this interface")
    elif os.environ.get(
        "ELECTRUM_LCC_EXPERIMENTAL_HIVE_SPV"
    ) != "1":
        raise RuntimeError("Experimental mode disabled")

    chain = interface.blockchain

    if (
        chain is None
        or (not wallet_preview and "beta2-hive-experimental-" not in str(chain.path()))
        or chain is not interface.network.blockchain()
    ):
        raise RuntimeError("Invalid chain for experimental catchup")

    loop = asyncio.get_running_loop()
    started_at = loop.time()
    deadline = started_at + max_seconds

    accepted_pow = 0
    accepted_hive = 0
    already_present = 0
    height = start_height

    try:
        # LCC_EXPERIMENTAL_HEADER_BATCH_V1
        # Fetch together; verify and save strictly one by one.
        # Never treat downloaded headers as consensus-valid.
        if type(max_headers) is not int or not 1 <= max_headers <= 96:
            raise ValueError("Invalid experimental batch size")

        batch_reply = await interface.session.send_request(
            "blockchain.block.headers",
            [start_height, max_headers],
            timeout=20,
        )

        headers_rpc_seconds = loop.time() - started_at
        batch_headers = _lcc_decode_header_batch(
            batch_reply, max_headers
        )

        # Prefetch block and BCT evidence. Acceptance still runs in height order.
        prefetch = _LCCExperimentalHiveP2PPrefetch(
            batch_headers,
            start_height,
            interface.blockchain.path(),
            wallet_peers=wallet_peers,
            wallet_interface=interface if wallet_preview else None,
        )

        height = start_height

        try:
            prefetch.start()
            for height in range(
                start_height, start_height + len(batch_headers)
            ):
                if loop.time() >= deadline:
                    break

                if not wallet_preview and height > FIRST_HIVE_BLOCK_HEIGHT + 2048:
                    # LCC_EXPERIMENTAL_POSTFORK_CATCHUP_V1
                    # Additional opt-in for MinotaurX/Hive 1.2.
                    if os.environ.get(
                        "ELECTRUM_LCC_EXPERIMENTAL_HIVE11_CONTINUATION"
                    ) != "1":
                        break

                    if (
                        height >= 2540160
                        and os.environ.get(
                            "ELECTRUM_LCC_EXPERIMENTAL_MINOTAURX_CONTINUATION"
                        ) != "1"
                    ):
                        break

                raw_header = batch_headers[height - start_height]
                candidate = deserialize_header(raw_header, height)
                candidate_hash = hash_header(candidate)

                kind = classify_header(
                    height,
                    candidate["version"],
                    candidate["nonce"],
                )

                if wallet_preview:
                    verify_wallet_hive_header_context(candidate)

                # Check ancestry and median-time-past
                # against the current local historical branch.
                _lcc_owner_here = (
                    _lcc_bhi_owner.get() is _lcc_asyncio.current_task()
                )
                if (
                    _lcc_owner_here
                    and not interface.network.bhi_lock.locked()
                ):
                    raise RuntimeError('BHI ownership inconsistent')
                async with (
                    _LCCAlreadyLockedContext()
                    if _lcc_owner_here
                    else interface.network.bhi_lock
                ):
                    chain = interface.blockchain

                    if chain is not interface.network.blockchain() or (
                        wallet_preview and not interface.is_main_server()
                    ):
                        raise RuntimeError("Selected chain changed")

                    current_height = chain.height()

                    if current_height >= height:
                        if chain.get_hash(height) != candidate_hash:
                            raise RuntimeError(
                                f"Different existing header at {height}"
                            )
                        already_present += 1
                        continue

                    if current_height != height - 1:
                        raise RuntimeError(
                            f"Unexpected chain height {current_height}"
                        )

                    if (
                        candidate["prev_block_hash"]
                        != chain.get_hash(height - 1)
                    ):
                        raise HiveParentMismatch(
                            f"Parent mismatch at {height}"
                        )

                    timestamps = []
                    for h in range(max(0, height - 11), height):
                        previous = chain.read_header(h)

                        if previous is None:
                            raise RuntimeError(
                                f"Missing MTP header {h}"
                            )

                        timestamps.append(previous["timestamp"])

                    median = sorted(timestamps)[len(timestamps) // 2]

                    if candidate["timestamp"] <= median:
                        raise RuntimeError(
                            f"Median-time-past failure at {height}"
                        )

                if kind in ("sha256d", "minotaurx"):
                    _lcc_owner_here = (
                        _lcc_bhi_owner.get() is _lcc_asyncio.current_task()
                    )
                    if (
                        _lcc_owner_here
                        and not interface.network.bhi_lock.locked()
                    ):
                        raise RuntimeError('BHI ownership inconsistent')
                    async with (
                        _LCCAlreadyLockedContext()
                        if _lcc_owner_here
                        else interface.network.bhi_lock
                    ):
                        chain = interface.blockchain

                        if chain is not interface.network.blockchain() or (
                            wallet_preview and not interface.is_main_server()
                        ):
                            raise RuntimeError(
                                "Selected chain changed before PoW"
                            )

                        if chain.height() == height - 1:
                            if not chain.can_connect(candidate, lcc_wallet_hive_sync=wallet_preview):
                                raise RuntimeError(
                                    f"PoW/difficulty verification failed at {height}"
                                )

                            chain.save_header(candidate)
                            accepted_pow += 1

                        elif (
                            chain.height() >= height
                            and chain.get_hash(height) == candidate_hash
                        ):
                            already_present += 1

                        else:
                            raise RuntimeError(
                                f"PoW branch changed at {height}"
                            )

                elif kind == "hive":
                    full_block = await prefetch.get(height) if prefetch.enabled else None
                    result = await interface.lcc_collect_hive_candidate(
                        height,
                        peers=prefetch.peers,
                        prefetched_full_block=full_block,
                        prefetched_raw_header=raw_header,
                    )

                    verified = result["candidate_header"]

                    if hash_header(verified) != candidate_hash:
                        raise RuntimeError(
                            f"Hive evidence hash mismatch at {height}"
                        )

                    accepted = await accept_first_hive_spv(
                        interface, result, wallet_preview=wallet_preview,
                    )

                    if not accepted:
                        raise RuntimeError(
                            f"Hive acceptance refused at {height}"
                        )

                    accepted_hive += 1

                    interface.logger.info(
                        "LCC HIVE CATCHUP: Hive %d accepted",
                        height,
                    )

                else:
                    raise RuntimeError(
                        f"Unsupported algorithm {kind} at {height}"
                    )

                total = accepted_pow + accepted_hive

                if total <= 5 or total % 10 == 0:
                    interface.logger.warning(
                        "LCC HIVE CATCHUP: height=%d "
                        "PoW=%d Hive=%d",
                        height,
                        accepted_pow,
                        accepted_hive,
                    )
        finally:
            await prefetch.close()

    except HiveParentMismatch:
        interface.logger.warning("LCC Hive parent changed at height %d", height)
        raise
    except Exception:
        interface.logger.exception(
            "LCC HIVE CATCHUP FAILED at height %d",
            height,
        )
        raise

    interface.logger.warning(
        "LCC HIVE CATCHUP FINISHED: height=%d "
        "PoW=%d Hive=%d existing=%d "
        "p2p_retries=%d bct_prefetched=%d bct_prefetch_errors=%d headers_rpc=%.3fs elapsed=%.2fs",
        interface.blockchain.height(),
        accepted_pow,
        accepted_hive,
        already_present,
        prefetch.retries,
        prefetch.bct_ready,
        prefetch.bct_failures,
        headers_rpc_seconds,
        loop.time() - started_at,
    )

    if prefetch.pool is not None:
        stats = prefetch.pool.stats
        interface.logger.info(
            "LCC LAB P2P: tcp_attempts=%d connections=%d handshakes=%d "
            "getdata=%d bytes=%d connect=%.3fs handshake=%.3fs "
            "request=%.3fs structure=%.3fs",
            stats.tcp_attempts, stats.connections, stats.handshakes,
            stats.requests, stats.block_bytes, stats.connect_seconds,
            stats.handshake_seconds, stats.request_seconds, stats.structure_seconds,
        )

    return {
        "height": interface.blockchain.height(),
        "pow": accepted_pow,
        "hive": accepted_hive,
        "existing": already_present,
    }

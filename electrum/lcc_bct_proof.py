"""Authenticated BCT inclusion verification for Litecoin Cash.

The inclusion verifier takes transaction bytes, a Merkle branch and a header.
Header authenticity is an external prerequisite. The network coordinator
retrieves evidence anchored to the selected local branch.
"""

import asyncio
from collections import OrderedDict
import os

from .blockchain import hash_header

from .lcc_hive import verify_bct_merkle


class BCTProofError(Exception):
    pass


def verify_bct_inclusion(
    *,
    raw_transaction,
    expected_txid,
    merkle_branch,
    position,
    block_header,
    block_height,
):
    """Verify a BCT transaction against its historical block header.

    The block header must already belong to a consensus-validated
    branch. This function cannot validate the header itself.
    """
    if not isinstance(raw_transaction, bytes) or not raw_transaction:
        raise BCTProofError("Invalid raw transaction")

    if not isinstance(expected_txid, str) or len(expected_txid) != 64:
        raise BCTProofError("Invalid expected TXID")

    if block_header is None:
        raise BCTProofError("Missing historical block header")

    if block_header.get("block_height") != block_height:
        raise BCTProofError("BCT block height mismatch")

    # Use the transaction's non-witness serialization for TXID.
    # Hashing complete SegWit bytes would produce a WTXID instead.
    from .transaction import Transaction

    try:
        actual_txid = Transaction(
            raw_transaction.hex()
        ).txid()
    except Exception as exc:
        raise BCTProofError("Invalid BCT transaction") from exc

    if not isinstance(actual_txid, str):
        raise BCTProofError("Could not calculate BCT TXID")

    if actual_txid != expected_txid.lower():
        raise BCTProofError("BCT transaction hash mismatch")

    root = block_header.get("merkle_root")

    if not isinstance(root, str) or len(root) != 64:
        raise BCTProofError("Missing block merkle root")

    try:
        verify_bct_merkle(
            actual_txid,
            merkle_branch,
            position,
            root,
        )
    except Exception as exc:
        raise BCTProofError("BCT inclusion proof failed") from exc

    return True


class _BCTInclusionCache:
    """Bounded cache of immutable evidence for a particular historical block."""

    max_entries = 256
    max_bytes = 4 * 1024 * 1024

    def __init__(self):
        self._entries = OrderedDict()
        self._bytes = 0
        self.hits = 0
        self.misses = 0

    def get(self, key, header_hash):
        entry = self._entries.get(key)
        if entry is not None and entry[0]["header_hash"] == header_hash:
            self._entries.move_to_end(key)
            self.hits += 1
            return dict(entry[0], merkle_branch=list(entry[0]["merkle_branch"]))
        if entry is not None:
            _, size = self._entries.pop(key)
            self._bytes -= size
        self.misses += 1
        return None

    def put(self, key, proof):
        branch = tuple(proof["merkle_branch"])
        size = len(proof["raw_transaction"]) + sum(map(len, branch))
        if size > self.max_bytes:
            return
        if key in self._entries:
            _, old_size = self._entries.pop(key)
            self._bytes -= old_size
        self._entries[key] = (dict(proof, merkle_branch=branch), size)
        self._bytes += size
        while len(self._entries) > self.max_entries or self._bytes > self.max_bytes:
            _, (_, evicted_size) = self._entries.popitem(last=False)
            self._bytes -= evicted_size


def _branch_lock(network):
    from .lcc_experimental_catchup import (
        _LCCAlreadyLockedContext,
        _lcc_bhi_owner,
    )

    owned = (
        os.environ.get("ELECTRUM_LCC_EXPERIMENTAL_WALLET_SYNC") == "1"
        and _lcc_bhi_owner.get() is asyncio.current_task()
    )
    if owned and not network.bhi_lock.locked():
        raise RuntimeError("BCT BHI lock ownership inconsistent")
    return _LCCAlreadyLockedContext() if owned else network.bhi_lock


async def _fetch_electrumx_proof(interface, txid, bct_height):
    requests = (
        asyncio.create_task(interface.session.send_request("blockchain.transaction.get", [txid])),
        asyncio.create_task(interface.session.send_request(
            "blockchain.transaction.get_merkle", [txid, bct_height],
        )),
    )
    try:
        raw_hex, merkle = await asyncio.gather(*requests)
    except BaseException:
        # A failed request must not leave the other half running outside
        # the caller's concurrency and cancellation limits.
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
        raise

    if not isinstance(raw_hex, str) or len(raw_hex) > 8_000_000:
        raise BCTProofError("Invalid transaction response")

    try:
        raw_transaction = bytes.fromhex(raw_hex)
    except ValueError as exc:
        raise BCTProofError("Invalid transaction encoding") from exc

    if not isinstance(merkle, dict) or merkle.get("block_height") != bct_height:
        raise BCTProofError("Merkle block height mismatch")

    branch = merkle.get("merkle")
    position = merkle.get("pos")
    if not isinstance(branch, list) or len(branch) > 64:
        raise BCTProofError("Invalid Merkle branch")
    if type(position) is not int or position < 0:
        raise BCTProofError("Invalid Merkle position")

    return {"raw_transaction": raw_transaction, "merkle_branch": branch, "position": position}


async def fetch_bct_inclusion_evidence(
    *,
    interface,
    network,
    txid,
    bct_height,
):
    """Verify BCT inclusion relative to the selected local historical header."""
    if (
        not isinstance(txid, str)
        or len(txid) != 64
        or any(c not in "0123456789abcdef" for c in txid.lower())
    ):
        raise BCTProofError("Invalid BCT TXID")
    if type(bct_height) is not int or bct_height < 0:
        raise BCTProofError("Invalid BCT height")

    txid = txid.lower()
    key = (txid, bct_height)
    cache = None
    experimental = os.environ.get("ELECTRUM_LCC_EXPERIMENTAL_HIVE_SPV") == "1"
    from .lcc_experimental_hive_spv import wallet_hive_sync_enabled

    async with _branch_lock(network):
        chain = network.blockchain()
        header = chain.read_header(bct_height)
        if header is None:
            raise BCTProofError("BCT historical header unavailable")
        header_hash = hash_header(header)
        isolated = experimental and "beta2-hive-experimental-" in str(chain.path())
        if isolated or wallet_hive_sync_enabled(network):
            cache = getattr(interface, "_lcc_bct_inclusion_cache", None)
            if cache is None:
                cache = interface._lcc_bct_inclusion_cache = _BCTInclusionCache()
            cached = cache.get(key, header_hash)
            if cached is not None:
                return cached

    bootstrap = os.environ.get("LCC_P2P_BOOTSTRAP")
    proof = None
    if isolated and bootstrap:
        from .lcc_p2p_blocks import LCCP2PError, request_block_from_peer
        from .lcc_p2p_bct import extract_bct_from_block

        try:
            host, port_text = bootstrap.rsplit(":", 1)
            raw_block = await request_block_from_peer(
                host=host, port=int(port_text), block_hash=header_hash, timeout=5
            )
        except (OSError, asyncio.TimeoutError, LCCP2PError) as exc:
            interface.logger.warning(
                "LCC LAB BCT P2P unavailable: %s; falling back to ElectrumX", exc
            )
        else:
            proof = extract_bct_from_block(
                raw_block=raw_block, candidate_header=header, expected_txid=txid
            )
            interface.logger.info(
                "LCC LAB BCT P2P: height=%d txid=%s transactions=%d",
                bct_height, txid, proof["transaction_count"],
            )

    if proof is None:
        proof = await _fetch_electrumx_proof(interface, txid, bct_height)

    async with _branch_lock(network):
        current = network.blockchain()
        current_header = current.read_header(bct_height)
        if current is not chain or current_header is None or hash_header(current_header) != header_hash:
            raise BCTProofError("Historical BCT branch changed")

        verify_bct_inclusion(
            raw_transaction=proof["raw_transaction"],
            expected_txid=txid,
            merkle_branch=proof["merkle_branch"],
            position=proof["position"],
            block_header=current_header,
            block_height=bct_height,
        )
        evidence = {
            "raw_transaction": proof["raw_transaction"],
            "txid": txid,
            "bct_height": bct_height,
            "header_hash": header_hash,
            "merkle_branch": proof["merkle_branch"],
            "position": proof["position"],
            "consensus_validated": False,
        }
        if cache is not None:
            cache.put(key, evidence)
        return evidence

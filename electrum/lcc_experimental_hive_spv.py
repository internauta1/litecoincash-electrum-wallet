
"""Experimental Hive SPV header acceptance.

Never enabled by default. Not full consensus validation.
"""

import os
import time

from . import constants
from .blockchain import hash_header
from .lcc_header_rules import FIRST_HIVE_BLOCK_HEIGHT, MINOTAURX_ACTIVATION_HEIGHT


def wallet_hive_sync_enabled(network):
    return not constants.net.TESTNET and getattr(
        getattr(network, "config", None), "LCC_EXPERIMENTAL_HIVE_SYNC", False
    )


def verify_wallet_hive_header_context(candidate):
    """Check the time and version bounds for mainnet's supported Hive eras."""
    version = candidate["version"]
    if candidate["block_height"] >= MINOTAURX_ACTIVATION_HEIGHT:
        max_future_seconds = 90 * 5 * 60 // 20
        if version >> 24 or ((version >> 16) & 0xff) not in (0, 1):
            raise ValueError("Invalid post-MinotaurX block version")
    else:
        max_future_seconds = 2 * 60 * 60
        if not 0x20000000 <= version < 0x80000000:
            raise ValueError("Obsolete pre-MinotaurX block version")
    if candidate["timestamp"] > time.time() + max_future_seconds:
        raise ValueError("Block timestamp exceeds the permitted future time")


async def accept_first_hive_spv(interface, result, *, wallet_preview=False):
    if wallet_preview:
        if not wallet_hive_sync_enabled(interface.network):
            return False
    elif os.environ.get(
        "ELECTRUM_LCC_EXPERIMENTAL_HIVE_SPV"
    ) != "1":
        return False

    if not isinstance(result, dict):
        raise ValueError("Invalid Hive coordinator result")

    candidate = result.get("candidate_header")
    evidence = result.get("evidence")

    if not isinstance(candidate, dict):
        raise ValueError("Missing Hive candidate")

    if not isinstance(evidence, dict):
        raise ValueError("Missing Hive evidence")

    if (
        evidence.get("hive_cryptography_verified") is not True
        or evidence.get("full_block_structure_verified") is not True
    ):
        raise ValueError(
            "Required Hive evidence was not verified"
        )

    # LCC_EXPERIMENTAL_SUBSEQUENT_HIVE_V1
    height = candidate.get('block_height')
    if type(height) is not int or height < FIRST_HIVE_BLOCK_HEIGHT:
        raise ValueError('Invalid Hive candidate height')

    if (
        candidate.get("block_height") != height
        or candidate.get("nonce") != 192
    ):
        raise ValueError("Unexpected Hive candidate")

    candidate_hash = hash_header(candidate)

    # The proof was collected asynchronously. Recheck
    # the selected branch while holding the network lock.
    async with interface.network.bhi_lock:
        chain = interface.blockchain

        if chain is None:
            raise ValueError("No selected blockchain")

        if chain is not interface.network.blockchain():
            raise ValueError(
                "Blockchain changed during Hive verification"
            )

        if wallet_preview and not interface.is_main_server():
            raise ValueError("Main interface changed during Hive verification")
        if not wallet_preview and "beta2-hive-experimental-" not in str(chain.path()):
            raise ValueError(
                "Experimental acceptance outside isolated directory"
            )

        if chain.height() != height - 1:
            raise ValueError(
                "Chain height changed during Hive verification"
            )

        parent_hash = chain.get_hash(height - 1)

        if candidate.get("prev_block_hash") != parent_hash:
            raise ValueError(
                "Hive candidate no longer extends selected chain"
            )

        if wallet_preview:
            from .lcc_hive_history import check_branch_anchor

            if evidence.get("candidate_header_hash") != candidate_hash:
                raise ValueError("Hive proof does not match the candidate header")
            check_branch_anchor(
                chain=chain,
                candidate_header=candidate,
                height=height,
                parent_hash=evidence["parent_hash"],
                bct_height=evidence["coinbase"]["bct_height"],
                bct_header_hash=evidence["bct_header_hash"],
            )

        receipt = (
            height,
            parent_hash,
            candidate_hash,
        )

        chain._lcc_experimental_hive_receipt = receipt

        try:
            if not chain.can_connect(candidate, lcc_wallet_hive_sync=wallet_preview):
                raise ValueError(
                    "Experimental Hive SPV gate rejected candidate"
                )

            chain.save_header(candidate)

        finally:
            # Never leave reusable acceptance authorization.
            chain._lcc_experimental_hive_receipt = None

        if (
            chain.height() != height
            or chain.get_hash(height) != candidate_hash
        ):
            raise ValueError(
                "Hive header was not stored correctly"
            )

    interface.logger.warning(
        "LCC EXPERIMENTAL SPV: Hive header "
        "stored at height %d, hash=%s; "
        "NOT full consensus validation",
        height,
        candidate_hash,
    )

    return True

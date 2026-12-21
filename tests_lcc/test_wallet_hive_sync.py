import asyncio
import logging
import os
from pathlib import Path
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from electrum.blockchain import Blockchain, hash_header
from electrum.interface import GracefulDisconnect, Interface
from electrum.lcc_experimental_hive_spv import (
    accept_first_hive_spv, verify_wallet_hive_header_context,
)
from electrum.lcc_header_rules import FIRST_HIVE_BLOCK_HEIGHT, MINOTAURX_ACTIVATION_HEIGHT
from electrum.lcc_hive_history import HiveHistoryError
from electrum.lcc_p2p_discovery import MAINNET_DNS_SEED, wallet_sync_peers


def make_header(height, **overrides):
    return {
        "version": 0x20000000, "prev_block_hash": "00" * 32,
        "merkle_root": "00" * 32, "timestamp": 1_600_000_000,
        "bits": 0x1F0FFFFF, "nonce": 192, "block_height": height,
        **overrides,
    }


class WalletHiveSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.previous = make_header(FIRST_HIVE_BLOCK_HEIGHT - 1, nonce=0)
        self.parent_hash = hash_header(self.previous)
        self.candidate = make_header(FIRST_HIVE_BLOCK_HEIGHT, prev_block_hash=self.parent_hash)
        self.saved = []
        self.chain = SimpleNamespace(
            height=lambda: FIRST_HIVE_BLOCK_HEIGHT - 1 + len(self.saved),
            path=lambda: Path("wallet-profile") / "blockchain_headers",
            parent=None,
            check_header=Mock(return_value=False),
            get_hash=lambda height: hash_header(self.saved[-1]) if self.saved else self.parent_hash,
            save_header=self.saved.append,
        )
        self.chain.can_connect = lambda *args, **kwargs: Blockchain.can_connect(self.chain, *args, **kwargs)
        self.config = SimpleNamespace(
            LCC_EXPERIMENTAL_HIVE_SYNC=True, LCC_HIVE_P2P_PEERS=None,
            NETWORK_PROXY_ENABLED=False,
        )
        self.network = SimpleNamespace(
            blockchain=lambda: self.chain, bhi_lock=asyncio.Lock(), config=self.config,
        )
        self.interface = SimpleNamespace(
            blockchain=self.chain, network=self.network,
            host="electrumx.example", is_main_server=lambda: True,
            logger=logging.getLogger("test-wallet-hive-sync"),
        )
        flags = patch.dict(os.environ, {}, clear=True)
        flags.start()
        self.addCleanup(flags.stop)

    def test_hive_needs_verified_receipt_and_cannot_open_a_fork(self):
        self.assertFalse(self.chain.can_connect(self.candidate, lcc_wallet_hive_sync=True))
        self.chain._lcc_experimental_hive_receipt = (
            FIRST_HIVE_BLOCK_HEIGHT, self.parent_hash, hash_header(self.candidate),
        )
        self.assertFalse(self.chain.can_connect(self.candidate))
        self.assertTrue(self.chain.can_connect(self.candidate, lcc_wallet_hive_sync=True))
        self.assertFalse(self.chain.can_connect(
            self.candidate, check_height=False, lcc_wallet_hive_sync=True,
        ))

    async def test_regular_profile_checks_historical_bct_again_before_commit(self):
        bct_height = FIRST_HIVE_BLOCK_HEIGHT - 1_200
        bct_header = make_header(bct_height, nonce=34)
        self.chain.read_header = lambda height: self.previous if height == FIRST_HIVE_BLOCK_HEIGHT - 1 else bct_header
        evidence = {
            "hive_cryptography_verified": True,
            "full_block_structure_verified": True,
            "candidate_header_hash": hash_header(self.candidate),
            "parent_hash": self.parent_hash,
            "coinbase": {"bct_height": bct_height},
            "bct_header_hash": "aa" * 32,
        }
        result = {"candidate_header": self.candidate, "evidence": evidence}
        with self.assertRaisesRegex(HiveHistoryError, "another branch"):
            await accept_first_hive_spv(self.interface, result, wallet_preview=True)
        self.assertEqual(self.saved, [])
        evidence["bct_header_hash"] = hash_header(bct_header)
        self.assertTrue(await accept_first_hive_spv(self.interface, result, wallet_preview=True))
        self.assertEqual(self.saved, [self.candidate])
        self.assertIsNone(self.chain._lcc_experimental_hive_receipt)

    async def test_progress_reaches_network_listeners_between_hive_batches(self):
        self.interface._blockchain_updated = asyncio.Event()
        start = self.chain.height()
        tip = start + 193
        self.chain.check_header.return_value = True
        reported = []

        async def catch_up(interface, *, start_height, max_headers, wallet_peers):
            self.saved.extend(make_header(h) for h in range(start_height, start_height + max_headers))

        def notify(event, *args):
            if event == "network_updated":
                reported.append(self.chain.height())

        with patch("electrum.lcc_p2p_discovery.wallet_sync_peers", return_value=(("127.0.0.1", 62458),)), \
                patch("electrum.lcc_experimental_catchup.run_experimental_catchup", catch_up), \
                patch("electrum.interface.util.trigger_callback", notify):
            self.assertTrue(await Interface._sync_wallet_hive_tip(self.interface, tip, make_header(tip)))
        # run_fetch_blocks sends the final notification after the tip has been checked.
        self.assertEqual(reported, [start + 96, start + 192])

    async def test_divergent_tip_leaves_local_chain_intact(self):
        self.chain.height = lambda: FIRST_HIVE_BLOCK_HEIGHT
        discover = AsyncMock()
        with patch("electrum.lcc_p2p_discovery.wallet_sync_peers", discover):
            with self.assertRaisesRegex(GracefulDisconnect, "conflicting Hive chain"):
                await Interface._sync_wallet_hive_tip(
                    self.interface, FIRST_HIVE_BLOCK_HEIGHT, self.candidate,
                )
        discover.assert_not_awaited()
        self.assertEqual(self.saved, [])

    async def test_proxy_setting_prevents_direct_p2p_discovery(self):
        self.config.NETWORK_PROXY_ENABLED = True
        discover = AsyncMock()
        with patch("electrum.lcc_p2p_discovery.wallet_sync_peers", discover):
            with self.assertRaisesRegex(GracefulDisconnect, "direct P2P"):
                await Interface._sync_wallet_hive_tip(
                    self.interface, FIRST_HIVE_BLOCK_HEIGHT, self.candidate,
                )
        discover.assert_not_awaited()

    async def test_default_profile_requires_explicit_opt_in(self):
        self.interface.tip = FIRST_HIVE_BLOCK_HEIGHT
        self.interface.tip_header = self.candidate
        self.interface._sync_wallet_hive_tip = AsyncMock(return_value=True)
        self.config.LCC_EXPERIMENTAL_HIVE_SYNC = False
        self.assertFalse(await Interface._process_header_at_tip(self.interface))
        self.interface._sync_wallet_hive_tip.assert_not_awaited()
        self.config.LCC_EXPERIMENTAL_HIVE_SYNC = True
        self.assertTrue(await Interface._process_header_at_tip(self.interface))
        self.interface._sync_wallet_hive_tip.assert_awaited_once_with(
            FIRST_HIVE_BLOCK_HEIGHT, self.candidate,
        )

    def test_context_rejects_future_timestamps_and_wrong_version_era(self):
        with patch("electrum.lcc_experimental_hive_spv.time.time", return_value=1_600_000_000):
            with self.assertRaisesRegex(ValueError, "future"):
                verify_wallet_hive_header_context(dict(self.candidate, timestamp=1_600_007_201))
            with self.assertRaisesRegex(ValueError, "Obsolete"):
                verify_wallet_hive_header_context(dict(self.candidate, version=4))
            with self.assertRaisesRegex(ValueError, "post-MinotaurX"):
                verify_wallet_hive_header_context(dict(self.candidate, block_height=MINOTAURX_ACTIVATION_HEIGHT))
            valid = make_header(MINOTAURX_ACTIVATION_HEIGHT, version=0x00010000)
            verify_wallet_hive_header_context(valid)
            with self.assertRaisesRegex(ValueError, "future"):
                verify_wallet_hive_header_context(dict(valid, timestamp=1_600_001_351))


class WalletHiveDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_electrum_host_when_the_dns_seed_is_unavailable(self):
        async def query(host, port, *, type):
            if host == MAINNET_DNS_SEED:
                raise socket.gaierror()
            return [
                (socket.AF_INET, type, 6, "", (ip, port))
                for ip in ("1.1.1.1", "127.0.0.1", "1.1.1.1")
            ]

        with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=query):
            peers = await wallet_sync_peers(server_host="electrumx.example", configured_peers=None)
        self.assertEqual(peers, (("1.1.1.1", 62458),))

    async def test_explicit_endpoints_allow_local_core_and_overrule_discovery(self):
        getaddrinfo = AsyncMock()
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo):
            peers = await wallet_sync_peers(
                server_host="electrumx.example", configured_peers=["127.0.0.1:62458", "[::1]:62458"],
            )
        getaddrinfo.assert_not_awaited()
        self.assertEqual(peers, (("127.0.0.1", 62458), ("::1", 62458)))

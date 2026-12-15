"""Short Hive fork recovery, using synthetic headers and a simulated SPV result."""
import asyncio
import logging
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from electrum import constants, lcc_wallet_reorg as recovery
from electrum.blockchain import Blockchain, hash_header, serialize_header
from electrum.interface import Interface
from electrum.lcc_chainwork import base_work
from electrum.verifier import SPV


def extend(headers, end, nonce, bits=0x1e0ffff0):
    while len(headers) <= end:
        headers.append(dict(block_height=len(headers), timestamp=1700000000 + len(headers),
                            bits=bits, nonce=nonce, version=0x20000000, merkle_root='01' * 32,
                            prev_block_hash=hash_header(headers[-1]) if headers else '00' * 32))
    return headers


def manager(*, headers_dir):
    mgr = SimpleNamespace(headers_dir=headers_dir, blockchains={}, blockchains_lock=threading.RLock())
    chain = Blockchain(bc_mgr=mgr, forkpoint=0, parent=None, forkpoint_hash=constants.net.GENESIS,
                       prev_hash=None)
    mgr.get_best_chain = lambda: chain
    return mgr


class WalletReorgTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.local = extend([], 60, 10)
        self.remote = extend(self.local[:60], 62, 11)
        self.original = b''.join(map(serialize_header, self.local))
        (self.folder / 'blockchain_headers').write_bytes(self.original)
        self.chain = manager(headers_dir=self.folder).get_best_chain()
        self.network = SimpleNamespace(blockchain=lambda: self.chain, bhi_lock=asyncio.Lock(),
                                       config=SimpleNamespace(LCC_EXPERIMENTAL_HIVE_SYNC=True,
                                                              NETWORK_PROXY_ENABLED=False))
        self.interface = SimpleNamespace(blockchain=self.chain, network=self.network,
                                         is_main_server=lambda: True, logger=logging.getLogger('reorg-test'),
                                         session=SimpleNamespace(send_request=self.rpc))
        for name, value in (('FIRST_HIVE_BLOCK_HEIGHT', 1), ('BlockchainManager', manager),
                            ('run_experimental_catchup', self.stage)):
            mock = patch.object(recovery, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    async def rpc(self, method, params, *, timeout):
        if method == 'blockchain.block.header':
            return serialize_header(self.remote[params[0]]).hex()
        self.assertEqual('blockchain.block.headers', method)
        start, count = params
        data = b''.join(map(serialize_header, self.remote[start:start+count]))
        return dict(count=count, hex=data.hex())

    async def stage(self, interface, *, start_height, max_headers, wallet_peers):
        self.assertIsNot(interface.blockchain, self.chain)
        self.assertEqual(self.original, self.chain.path().read_bytes())
        self.assertEqual(start_height, interface.blockchain.height() + 1)
        for header in self.remote[start_height:start_height + max_headers]:
            interface.blockchain.save_header(header)

    async def recover(self):
        await recovery.recover_wallet_tip(self.interface, self.remote[-1], [('peer', 62458)])

    async def reject(self, error):
        with self.assertRaisesRegex(RuntimeError, error):
            await self.recover()
        self.assertIsNone(self.chain.lcc_reorg)
        self.assertEqual(self.original, self.chain.path().read_bytes())
        self.assertEqual([self.chain.path()], list(self.folder.iterdir()))

    async def test_replace_heavier_suffix_and_recheck_proofs_once(self):
        self.assertEqual(base_work(self.local[-1]['bits']), self.chain.get_chainwork(after_height=59))
        await self.recover()
        self.assertEqual(self.chain.lcc_reorg, (1, 59))
        self.assertEqual(self.chain.height(), 62)
        self.assertEqual(self.chain.path().read_bytes(), b''.join(map(serialize_header, self.remote)))
        verifier = SimpleNamespace(wallet=Mock(), blockchain=self.chain, network=self.network,
                                   logger=self.interface.logger, remove_spv_proof_for_tx=Mock())
        verifier.wallet.undo_verifications.return_value = {'orphan'}
        await SPV._maybe_undo_verifications(verifier)
        await SPV._maybe_undo_verifications(verifier)
        verifier.wallet.undo_verifications.assert_called_once_with(self.chain, 59)
        verifier.remove_spv_proof_for_tx.assert_called_once_with('orphan')

    async def test_longer_but_weaker_branch_is_rejected(self):
        self.remote = extend(self.local[:60], 62, 11, bits=0x1f0ffff0)
        await self.reject('greater cumulative work')

    async def test_wallet_catchup_routes_a_parent_mismatch_to_recovery(self):
        self.interface.host = 'example.invalid'
        self.interface._blockchain_updated = asyncio.Event()
        self.network.config.LCC_HIVE_P2P_PEERS = ['192.0.2.1:62458']
        with patch('electrum.lcc_header_rules.FIRST_HIVE_BLOCK_HEIGHT', 1), \
                patch('electrum.interface.util.trigger_callback') as notify:
            changed = await Interface._sync_wallet_hive_tip(self.interface, 62, self.remote[-1])
        self.assertTrue(changed)
        self.assertEqual(self.chain.lcc_reorg, (1, 59))
        notify.assert_any_call('blockchain_tip_updated', 62)

    async def test_interrupted_recovery_never_promotes_partial_file(self):
        async def cancel(*args, **kwargs):
            await self.stage(*args, **kwargs)
            raise asyncio.CancelledError
        with patch.object(recovery, 'run_experimental_catchup', cancel):
            with self.assertRaises(asyncio.CancelledError):
                await self.recover()
        self.assertEqual(self.original, self.chain.path().read_bytes())
        self.assertEqual([self.chain.path()], list(self.folder.iterdir()))

    async def test_deep_fork_and_unlinked_history_are_rejected(self):
        self.remote = extend(self.local[:10], 62, 11)
        await self.reject('exceeds')
        self.remote[-3]['prev_block_hash'] = '00' * 32
        await self.reject('Unlinked')

    async def test_failure_after_writing_staged_headers(self):
        async def fail(*args, **kwargs):
            await self.stage(*args, **kwargs)
            raise RuntimeError('Invalid Hive proof')
        with patch.object(recovery, 'run_experimental_catchup', fail):
            await self.reject('Invalid Hive proof')

    async def test_changed_server_or_tip_does_not_replace_original(self):
        async def change(*args, **kwargs):
            await self.stage(*args, **kwargs)
            self.remote[-1] = dict(self.remote[-1], nonce=88)
        with patch.object(recovery, 'run_experimental_catchup', change):
            await self.reject('changed branches')
        self.interface.is_main_server = lambda: False
        await self.reject('connection changed')

    async def test_behind_or_equal_tip_is_rejected(self):
        self.remote = self.remote[:61]
        await self.reject('higher server tip')
        self.remote.pop()
        await self.reject('higher server tip')

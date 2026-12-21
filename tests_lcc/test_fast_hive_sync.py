import asyncio
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from electrum.blockchain import deserialize_header, hash_header, serialize_header
from electrum.lcc_bct_proof import BCTProofError, fetch_bct_inclusion_evidence, _fetch_electrumx_proof
from electrum.lcc_experimental_catchup import _LCCExperimentalHiveP2PPrefetch
from electrum.lcc_experimental_reorg import reconcile_reorg_v9
from electrum.lcc_hive import HiveProofError
from electrum.lcc_hive_block import HiveBlockError, verify_hive_full_block_structure
from electrum.lcc_hive_consensus import fetch_hive_coinbase_evidence
from electrum.lcc_hive_difficulty import hive10_next_bits, hive_sma_next_bits
from electrum.lcc_p2p_blocks import (
    HiveBlockPeerPool, LCCP2PError, make_version, pack_message, read_message, sha256d,
)


LAB_PATH = Path("beta2-hive-experimental-test") / "blockchain_headers"
FLAGS = {
    "ELECTRUM_LCC_EXPERIMENTAL_HIVE_SPV": "1",
    "ELECTRUM_LCC_EXPERIMENTAL_HIVE_PREFETCH": "1",
    "ELECTRUM_LCC_EXPERIMENTAL_HIVE_PREFETCH_PEERS": "127.0.0.1:62458",
    "LCC_P2P_BOOTSTRAP": "",
}


def make_block(index):
    proof = bytes.fromhex("6abe04") + bytes(11) + b"0" * 64 + bytes(66)
    coinbase = (
        b"\x01\0\0\0\x01" + bytes(32) + b"\xff" * 4
        + bytes((1, index)) + b"\xff" * 4 + b"\x02"
        + bytes(8) + bytes((len(proof),)) + proof
        + bytes(8) + b"\x19\x76\xa9\x14" + bytes(20) + b"\x88\xac" + bytes(4)
    )
    header = (
        b"\0\0\0\x20" + bytes(32) + sha256d(coinbase)
        + index.to_bytes(4, "little") + b"\xff\xff\x00\x1d\xc0\0\0\0"
    )
    return header + b"\x01" + coinbase


class BlockPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.blocks = [make_block(i) for i in range(1, 9)]
        self.by_hash = {sha256d(block[:80]): block for block in self.blocks}

    async def peer(self, respond):
        stats = SimpleNamespace(tcp=0, requests=[], pongs=0)
        handlers = set()

        async def send(writer, command, payload=b""):
            writer.write(pack_message(command, payload))
            await writer.drain()

        async def handle(reader, writer):
            task = asyncio.current_task()
            handlers.add(task)
            stats.tcp += 1
            try:
                self.assertEqual((await read_message(reader, 2))[0], "version")
                await send(writer, "version", make_version())
                self.assertEqual(await read_message(reader, 2), ("verack", b""))
                await send(writer, "verack")
                while True:
                    command, inventory = await read_message(reader, 2)
                    self.assertEqual(command, "getdata")
                    self.assertEqual(len(inventory), 37)
                    stats.requests.append(inventory[5:])
                    await send(writer, "ping", b"12345678")
                    self.assertEqual(await read_message(reader, 2), ("pong", b"12345678"))
                    stats.pongs += 1
                    response = await respond(inventory, stats)
                    if response is None:
                        return
                    await send(writer, *response)
            except (EOFError, OSError):
                pass
            finally:
                writer.close()
                await writer.wait_closed()
                handlers.remove(task)

        server = await asyncio.start_server(handle, "127.0.0.1", 0)

        async def cleanup():
            server.close()
            await server.wait_closed()
            tasks = tuple(handlers)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        return server.sockets[0].getsockname(), stats

    async def good_block(self, inventory, stats):
        return "block", self.by_hash[inventory[5:]]

    async def test_reuses_handshakes_with_bounded_concurrency(self):
        peer, wire = await self.peer(self.good_block)
        pool = HiveBlockPeerPool([peer], concurrency=2)
        self.addAsyncCleanup(pool.close)
        candidates = [deserialize_header(block[:80], 1565612) for block in self.blocks]
        results = await asyncio.gather(*(pool.fetch(header) for header in candidates))
        self.assertEqual([result["raw_block"] for result in results], self.blocks)
        self.assertEqual((wire.tcp, wire.pongs), (2, len(self.blocks)))
        self.assertEqual(pool.stats.handshakes, 2)
        self.assertEqual(pool.stats.requests, len(self.blocks))

    async def test_wrong_block_invalid_structure_and_notfound_rotate(self):
        candidate = deserialize_header(self.blocks[0][:80], 1565612)
        responses = [
            ("block", self.blocks[1]),
            ("block", self.blocks[0] + b"\0"),
            ("notfound", None),
        ]
        for response in responses:
            with self.subTest(command=response[0], payload_length=len(response[1] or b"")):
                async def bad_block(inventory, stats, response=response):
                    return response[0], response[1] if response[1] is not None else inventory

                bad, bad_wire = await self.peer(bad_block)
                good, good_wire = await self.peer(self.good_block)
                pool = HiveBlockPeerPool([bad, good], concurrency=1)
                self.addAsyncCleanup(pool.close)
                self.assertEqual((await pool.fetch(candidate))["raw_block"], self.blocks[0])
                await pool.fetch(candidate)
                self.assertEqual((bad_wire.tcp, len(bad_wire.requests)), (1, 1))
                self.assertEqual((good_wire.tcp, len(good_wire.requests)), (1, 2))
                await pool.close()

    async def test_timeout_and_disconnect_reconnect(self):
        async def wait_without_reply(inventory, stats):
            if len(stats.requests) == 1:
                await asyncio.sleep(2)
            if len(stats.requests) == 3:
                return None
            return await self.good_block(inventory, stats)

        peer, wire = await self.peer(wait_without_reply)
        pool = HiveBlockPeerPool([peer], concurrency=1)
        self.addAsyncCleanup(pool.close)
        candidate = deserialize_header(self.blocks[0][:80], 1565612)
        with self.assertRaisesRegex(LCCP2PError, "TimeoutError"):
            await pool.fetch(candidate, timeout=0.5)
        self.assertEqual((await pool.fetch(candidate))["raw_block"], self.blocks[0])
        with self.assertRaisesRegex(LCCP2PError, "IncompleteReadError"):
            await pool.fetch(candidate)
        self.assertEqual((await pool.fetch(candidate))["raw_block"], self.blocks[0])
        self.assertEqual(wire.tcp, 3)

    async def test_prefetch_consumes_in_order_and_retries_only_the_failed_block(self):
        raw_headers = tuple(make_block(index)[:80] for index in range(1, 21))
        seen = []

        async def fetch(header):
            height = header["block_height"]
            seen.append(height)
            if seen.count(height) == 1 and height == 1565613:
                raise LCCP2PError("temporary failure")
            return height

        with patch.dict(os.environ, FLAGS):
            prefetch = _LCCExperimentalHiveP2PPrefetch(raw_headers, 1565612, LAB_PATH)
        prefetch.pool.fetch = fetch
        try:
            prefetch.start()
            for height in range(1565612, 1565632):
                self.assertLessEqual(len(prefetch.tasks), 6)
                self.assertEqual(await prefetch.get(height), height)
                self.assertNotIn(height, prefetch.tasks)
            self.assertEqual(prefetch.retries, 1)
            self.assertCountEqual(seen, [*range(1565612, 1565632), 1565613])
        finally:
            await prefetch.close()

    async def test_cancellation_releases_pool_slot_and_drops_stream(self):
        requested = asyncio.Event()

        async def respond(inventory, stats):
            if len(stats.requests) == 1:
                requested.set()
                await asyncio.sleep(2)
            return await self.good_block(inventory, stats)

        peer, wire = await self.peer(respond)
        pool = HiveBlockPeerPool([peer], concurrency=1)
        self.addAsyncCleanup(pool.close)
        candidate = deserialize_header(self.blocks[0][:80], 1565612)
        pending = asyncio.create_task(pool.fetch(candidate))
        await asyncio.wait_for(requested.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual((await pool.fetch(candidate))["raw_block"], self.blocks[0])
        self.assertEqual(wire.tcp, 2)


class HistoricalProofCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        block = make_block(1)
        self.tx = block[81:]
        self.txid = sha256d(self.tx)[::-1].hex()
        self.header = deserialize_header(block[:80], 1000)
        self.rpc = AsyncMock(side_effect=self.reply)
        self.interface = SimpleNamespace(session=SimpleNamespace(send_request=self.rpc))
        self.chain = SimpleNamespace(path=lambda: LAB_PATH, read_header=lambda height: self.header)
        self.network = SimpleNamespace(blockchain=lambda: self.chain, bhi_lock=asyncio.Lock())
        flags = patch.dict(os.environ, FLAGS)
        flags.start()
        self.addCleanup(flags.stop)

    async def reply(self, method, args):
        if method == "blockchain.transaction.get":
            return self.tx.hex()
        return {"block_height": 1000, "merkle": [], "pos": 0}

    async def fetch(self):
        return await fetch_bct_inclusion_evidence(
            interface=self.interface, network=self.network, txid=self.txid, bct_height=1000
        )

    async def test_reuses_verified_inclusion_and_invalidates_after_reorg(self):
        first = await self.fetch()
        first["merkle_branch"].append("untrusted mutation of returned proof")
        second = await self.fetch()
        self.assertEqual(self.rpc.await_count, 2)
        self.assertEqual(second["merkle_branch"], [])
        self.header = dict(self.header, timestamp=10)
        third = await self.fetch()
        self.assertNotEqual(second["header_hash"], third["header_hash"])
        self.assertEqual(self.rpc.await_count, 4)

    async def test_invalid_proof_is_never_cached(self):
        self.header = dict(self.header, merkle_root="af" * 32)
        for _ in range(2):
            with self.assertRaisesRegex(BCTProofError, "inclusion proof failed"):
                await self.fetch()
        self.assertEqual(self.rpc.await_count, 4)

    async def test_reorg_during_rpc_discards_proof(self):
        async def change_branch(method, args):
            self.header = dict(self.header, timestamp=10)
            return await self.reply(method, args)

        self.rpc.side_effect = change_branch
        with self.assertRaisesRegex(BCTProofError, "branch changed"):
            await self.fetch()
        self.rpc.side_effect = self.reply
        await self.fetch()
        self.assertEqual(self.rpc.await_count, 4)


class CoinbaseProofTests(unittest.IsolatedAsyncioTestCase):
    async def test_odd_transaction_count_merkle_branch_and_no_rpc(self):
        block = make_block(1)
        coinbase = block[81:]

        def spend(index):
            return (
                b"\x01\0\0\0\x01" + bytes([index]) * 32 + bytes(4)
                + b"\x00" + b"\xff" * 4 + b"\x01" + bytes(8) + b"\x01\x51" + bytes(4)
            )

        second, third = spend(2), spend(3)
        first_hash, second_hash, third_hash = map(sha256d, (coinbase, second, third))
        right = sha256d(third_hash + third_hash)
        root = sha256d(sha256d(first_hash + second_hash) + right)
        header = block[:36] + root + block[68:80]
        candidate = deserialize_header(header, 1565612)
        full_block = header + b"\x03" + coinbase + second + third
        structure = verify_hive_full_block_structure(
            raw_block=full_block, candidate_header=candidate
        )
        self.assertEqual(structure["bct_reference"], ("0" * 64, 0))
        self.assertEqual(
            structure["coinbase_merkle_branch"],
            (second_hash[::-1].hex(), right[::-1].hex()),
        )
        rpc = AsyncMock()
        kwargs = {
            "interface": SimpleNamespace(session=SimpleNamespace(send_request=rpc)),
            "candidate_header": candidate,
            "height": 1565612,
            "full_block": {"structure": structure, "block_hash": hash_header(candidate)},
        }
        evidence = await fetch_hive_coinbase_evidence(**kwargs)
        self.assertTrue(evidence["coinbase_commitment_verified"])
        self.assertEqual(evidence["coinbase_txid"], first_hash[::-1].hex())
        structure["coinbase_merkle_branch"] = ("ab" * 32, right[::-1].hex())
        with self.assertRaises(HiveProofError):
            await fetch_hive_coinbase_evidence(**kwargs)
        rpc.assert_not_awaited()
        with self.assertRaisesRegex(HiveBlockError, "Mutated Merkle tree"):
            verify_hive_full_block_structure(
                raw_block=header + b"\x04" + coinbase + second + third + third,
                candidate_header=candidate,
            )


class BCTPrefetchTests(unittest.IsolatedAsyncioTestCase):
    HEIGHT = 1_565_612
    PARENT = "ab" * 32

    def make_prefetch(self, references, rpc, *, break_link=False):
        stored = {}
        self.raw_transactions = {}
        for index in set(references):
            height = self.HEIGHT - 1_200 - index
            block = make_block(index)
            tx = block[81:]
            txid = sha256d(tx)[::-1].hex()
            stored[height] = deserialize_header(block[:80], height)
            self.raw_transactions[index] = (txid, height, tx)

        chain = SimpleNamespace(
            get_hash=lambda height: self.PARENT,
            read_header=stored.get,
            path=lambda: Path("wallet-preview") / "blockchain_headers",
        )
        config = SimpleNamespace(LCC_EXPERIMENTAL_HIVE_SYNC=True)
        network = SimpleNamespace(
            blockchain=lambda: chain, config=config, bhi_lock=asyncio.Lock(),
        )
        self.interface = SimpleNamespace(
            blockchain=chain, network=network, is_main_server=lambda: True,
            logger=logging.getLogger("bct-prefetch"), session=SimpleNamespace(send_request=rpc),
        )
        raw_headers = []
        expected = self.PARENT
        by_height = {}
        for offset, index in enumerate(references):
            height = self.HEIGHT + offset
            candidate = deserialize_header(make_block(offset + 1)[:80], height)
            candidate["prev_block_hash"] = "ee" * 32 if break_link and offset == 1 else expected
            expected = hash_header(candidate)
            raw_headers.append(serialize_header(candidate))
            txid, bct_height, _ = self.raw_transactions[index]
            by_height[height] = {"structure": {"bct_reference": (txid, bct_height)}}
        prefetch = _LCCExperimentalHiveP2PPrefetch(
            raw_headers, self.HEIGHT, chain.path(),
            wallet_peers=(("127.0.0.1", 62458),), wallet_interface=self.interface,
        )
        prefetch.pool.fetch = AsyncMock(side_effect=lambda header: by_height[header["block_height"]])
        self.addAsyncCleanup(prefetch.close)
        return prefetch

    async def lookup(self, index):
        txid, height, _ = self.raw_transactions[index]
        return await fetch_bct_inclusion_evidence(
            interface=self.interface, network=self.interface.network, txid=txid, bct_height=height,
        )

    async def test_parallel_proof_requests_are_bounded_and_repeated_bct_is_reused(self):
        started = asyncio.Event()
        release = asyncio.Event()
        active = 0
        peak = 0

        async def rpc(method, args):
            nonlocal active, peak
            if method == "blockchain.transaction.get_merkle":
                return {"block_height": args[1], "merkle": [], "pos": 0}
            tx = next(tx for txid, _, tx in self.raw_transactions.values() if txid == args[0])
            active += 1
            peak = max(active, peak)
            if peak == 3:
                started.set()
            try:
                await release.wait()
                return tx.hex()
            finally:
                active -= 1

        requests = AsyncMock(side_effect=rpc)
        prefetch = self.make_prefetch([1, 1, 2, 3, 4, 5], requests)
        prefetch.start()
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual(active, 3)
        release.set()
        for height in range(self.HEIGHT, self.HEIGHT + 6):
            await prefetch.get(height)
        self.assertEqual(peak, 3)
        self.assertEqual(prefetch.bct_ready, 6)
        self.assertEqual(requests.await_count, 10)
        # The normal ordered path can obtain the proof through the anchored cache.
        self.assertEqual((await self.lookup(1))["raw_transaction"], self.raw_transactions[1][2])
        self.assertEqual(requests.await_count, 10)

    async def test_disconnected_candidate_does_not_trigger_speculative_bct_requests(self):
        async def rpc(method, args):
            if method == "blockchain.transaction.get_merkle":
                return {"block_height": args[1], "merkle": [], "pos": 0}
            return self.raw_transactions[1][2].hex()

        requests = AsyncMock(side_effect=rpc)
        prefetch = self.make_prefetch([1, 2, 3], requests, break_link=True)
        for height in range(self.HEIGHT, self.HEIGHT + 3):
            await prefetch.get(height)
        self.assertEqual(prefetch.bct_ready, 1)
        self.assertEqual(requests.await_count, 2)

    async def test_invalid_prefetched_proof_can_be_retried_by_ordered_verification(self):
        invalid = True

        async def rpc(method, args):
            if method == "blockchain.transaction.get":
                return self.raw_transactions[1][2].hex()
            return {"block_height": args[1], "merkle": ["ff" * 32] if invalid else [], "pos": 0}

        requests = AsyncMock(side_effect=rpc)
        prefetch = self.make_prefetch([1], requests)
        await prefetch.get(self.HEIGHT)
        self.assertEqual(prefetch.bct_failures, 1)
        invalid = False
        self.assertEqual((await self.lookup(1))["txid"], self.raw_transactions[1][0])
        self.assertEqual(requests.await_count, 4)

    async def test_rpc_failure_cancels_the_sibling_request(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def rpc(method, args):
            if method == "blockchain.transaction.get":
                await started.wait()
                raise OSError("transaction RPC failed")
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        interface = SimpleNamespace(session=SimpleNamespace(send_request=rpc))
        with self.assertRaisesRegex(OSError, "transaction RPC failed"):
            await _fetch_electrumx_proof(interface, "ff" * 32, 1)
        self.assertTrue(cancelled.is_set())


class HiveDifficultyHistoryTests(unittest.TestCase):
    def test_hive10_and_hive11_reuse_the_header_already_read(self):
        start = 1766100

        def is_hive(header):
            return header["nonce"] == 192

        def header_at(height):
            return {
                "nonce": 192 if height % 2 else 190,
                "bits": 0x1F0F0000,
            }

        get_header = unittest.mock.Mock(side_effect=header_at)
        self.assertEqual(hive10_next_bits(start, get_header, is_hive), 0x1F0E1000)
        self.assertEqual([call.args[0] for call in get_header.call_args_list], [start, start - 1])
        get_header.reset_mock()
        self.assertEqual(hive_sma_next_bits(start, get_header, is_hive), 0x1F0F0000)
        self.assertEqual(
            [call.args[0] for call in get_header.call_args_list],
            list(range(start, start - 72, -1)),
        )


class LabReorgTests(unittest.IsolatedAsyncioTestCase):
    async def test_v9_backs_up_then_rolls_back_to_the_common_header(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            profile = home / "electrum-lcc-development" / LAB_PATH.parent
            profile.mkdir(parents=True)
            path = profile / LAB_PATH.name
            genesis = make_block(1)[:80]
            ancestor = make_block(2)[:4] + sha256d(genesis) + make_block(2)[36:80]
            local_tip = make_block(3)[:4] + sha256d(ancestor) + make_block(3)[36:80]
            remote_tip = make_block(4)[:4] + sha256d(ancestor) + make_block(4)[36:80]
            original = genesis + ancestor + local_tip
            path.write_bytes(original)

            def get_hash(height):
                with path.open("rb") as headers:
                    headers.seek(80 * height)
                    return sha256d(headers.read(80))[::-1].hex()

            def truncate(data, offset, *, truncate):
                self.assertTrue(truncate)
                self.assertEqual(data, b"")
                with path.open("r+b") as headers:
                    headers.truncate(offset)

            chain = SimpleNamespace(
                parent=None, path=lambda: path,
                height=lambda: path.stat().st_size // 80 - 1,
                get_hash=get_hash, write=truncate,
            )
            (profile / "checkpoint-core.json").write_text(
                json.dumps({"height": 0, "hash": get_hash(0)}), encoding="utf-8"
            )
            remote = [genesis, ancestor, remote_tip]

            async def send_request(method, args, *, timeout):
                self.assertEqual(method, "blockchain.block.header")
                return remote[args[0]].hex()

            interface = SimpleNamespace(
                blockchain=chain,
                network=SimpleNamespace(blockchain=lambda: chain, bhi_lock=asyncio.Lock()),
                session=SimpleNamespace(send_request=send_request),
                logger=logging.getLogger("test-lcc-reorg"),
            )
            with patch("pathlib.Path.home", return_value=home):
                self.assertTrue(await reconcile_reorg_v9(interface, server_tip=2))
            self.assertEqual(path.read_bytes(), genesis + ancestor)
            backup, = profile.glob("blockchain_headers.before-reorg-v9-*.bak")
            self.assertEqual(backup.read_bytes(), original)

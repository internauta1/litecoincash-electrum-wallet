"""Exercise the LCC wallet with synthetic blocks on a loopback Electrum server."""

from electrum import bitcoin, blockchain, constants
from electrum.simple_config import SimpleConfig
from electrum.transaction import TxOutput

from . import ElectrumTestCase, restore_wallet_from_text__for_unittest
from .toyserver.toynetwork import ToyNetwork
from .toyserver.toyserver import ToyServer


class LitecoinCashRegtest(ElectrumTestCase):
    REGTEST = True

    async def test_three_address_formats_from_mempool_to_confirmation(self):
        config = SimpleConfig({'electrum_path': self.electrum_path})
        # The test server mines synthetic blocks without Merkle proofs.
        config.NETWORK_SKIPMERKLECHECK = True
        server = ToyServer()
        await server.start()
        self.addAsyncCleanup(server.stop)
        network = ToyNetwork(config=config)
        self.addAsyncCleanup(network.stop)
        for _ in range(10):
            await server.mine_block()
        await server.set_up_faucet(config=config)
        interface = await network.connect(server, client_name='lcc')
        self.assertEqual(network.get_local_height(), server.cur_height)
        self.assertEqual(blockchain.hash_header(network.blockchain().read_header(0)), constants.net.GENESIS)

        payload = bytes(range(20))
        addresses = [
            bitcoin.hash_to_segwit_addr(payload, 0),
            bitcoin.hash160_to_p2sh(payload),
            bitcoin.hash160_to_p2pkh(payload),
        ]
        self.assertTrue(addresses[0].startswith('rlcc1'))
        self.assertEqual(len(set(addresses)), 3)
        for address in addresses:
            self.assertTrue(bitcoin.is_address(address))
            self.assertFalse(bitcoin.is_address(address, net=constants.BitcoinMainnet))
        wallet = restore_wallet_from_text__for_unittest(' '.join(addresses), path=None, config=config)['wallet']
        self.assertTrue(wallet.is_watching_only())
        wallet.start_network(network)
        self.addAsyncCleanup(wallet.stop)
        await self.wait_until(wallet.is_up_to_date)

        tx = await server.ask_faucet([
            TxOutput.from_address_and_value(address, n * bitcoin.COIN)
            for n, address in enumerate(addresses, 1)
        ])

        def received_at(height):
            return all(wallet.adb.get_address_history(addr) == {tx.txid(): height} for addr in addresses)

        await self.wait_until(lambda: received_at(0) and wallet.is_up_to_date())
        self.assertEqual(wallet.get_balance(), (0, 6 * bitcoin.COIN, 0))
        await server.mine_block()
        await self.wait_until(lambda: received_at(server.cur_height) and wallet.is_up_to_date())
        self.assertEqual(network.get_local_height(), server.cur_height)
        self.assertEqual(wallet.get_balance(), (6 * bitcoin.COIN, 0, 0))
        self.assertFalse(interface.got_disconnected.is_set())

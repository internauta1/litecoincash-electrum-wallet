"""Offline LCC receive, recovery and signing checks using only public test vectors."""
import os
from unittest.mock import Mock, patch

from electrum import bitcoin, constants, SimpleConfig
from electrum.bip21 import InvalidBitcoinURI, parse_bip21_URI
from electrum.gui.common_qt.receive_formats import old_p2sh_copy
from electrum.invoices import PR_EXPIRED, PR_PAID
from electrum.address_synchronizer import TX_HEIGHT_UNCONFIRMED
from electrum.fee_policy import FixedFeePolicy
from electrum.storage import WalletStorage
from electrum.transaction import PartialTransaction, PartialTxOutput, Transaction
from electrum.util import UserFacingException
from electrum.wallet import InternalAddressCorruption, Standard_Wallet, Wallet, restore_wallet_from_text
from electrum.wallet_db import WalletDB
from tests import ElectrumTestCase


SEED = 'bitter grass shiver impose acquire brush forget axis eager alone wine silver'
FORMATS = {'p2wpkh': 'lcc1', 'p2wpkh-p2sh': 'M', 'p2pkh': 'C'}


class TestReceiveFormats(ElectrumTestCase):
    def setUp(self):
        super().setUp()
        self.config = SimpleConfig({'electrum_path': self.electrum_path, 'offline': True})

    def restore(self, text=SEED, *, path=None, gap=4):
        return restore_wallet_from_text(text, path=path, config=self.config,
                                        gap_limit=gap, gap_limit_for_change=2)['wallet']

    def requests(self, wallet):
        addresses = []
        for i, (script, prefix) in enumerate(FORMATS.items()):
            addr = wallet.get_unused_address(script_type=script)
            self.assertTrue(addr.startswith(prefix))
            self.assertTrue(wallet.adb.is_mine(addr))
            self.assertTrue(wallet.is_mine(addr))
            self.assertFalse(wallet.is_change(addr))
            self.assertEqual((0, i), wallet.get_address_index(addr))
            self.assertEqual(script, wallet.get_txin_type(addr))
            self.assertEqual(bitcoin.address_from_private_key(wallet.export_private_key(addr, None)), addr)
            key = wallet.create_request(100000, 'test', 3600, addr)
            request = wallet.get_request(key)
            self.assertEqual(request.get_address(), addr)
            self.assertIn(addr, wallet.get_request_URI(request))
            addresses.append(addr)
        self.assertEqual(3, len({wallet.get_public_key(a) for a in addresses}))
        return addresses

    async def test_requests_reopen_and_recover(self):
        path = os.path.join(self.electrum_path, 'multi-format')
        w = self.restore(path=path)
        self.assertEqual(w.get_receive_formats(), tuple(FORMATS))
        primary = w.get_receiving_addresses()
        change = w.get_change_addresses()
        addresses = self.requests(w)
        self.assertEqual(w.get_unused_address(), primary[3])
        self.assertEqual(w.get_receiving_addresses_for_display(), addresses + primary[3:])
        w.save_db()
        storage = WalletStorage(path)
        reopened = Wallet(WalletDB(storage.read(), storage=storage, upgrade=True), config=self.config)
        self.assertEqual(reopened.get_receiving_addresses(), primary)
        self.assertEqual(reopened.get_change_addresses(), change)
        self.assertEqual(reopened.get_unused_address(), primary[3])
        self.assertEqual(len(reopened.get_addresses()), 14)
        for a in addresses:
            self.assertEqual(a, reopened.get_request_by_addr(a).get_address())
        for recovered in (self.restore(), self.restore(w.get_master_public_key())):
            for a in addresses:
                self.assertTrue(recovered.is_mine(a))
                self.assertTrue(recovered.adb.is_mine(a))
                recovered.check_address_for_corruption(a)
                self.assertEqual(recovered.get_address_index(a), w.get_address_index(a))
                self.assertEqual(recovered.get_txin_type(a), w.get_txin_type(a))

    async def test_upgrade_preserves_existing_request_and_change(self):
        path = os.path.join(self.electrum_path, 'pre-beta5')
        with patch.object(Standard_Wallet, '_scan_receive_formats', return_value=False):
            old = self.restore(path=path)
            original = old.get_addresses()
            primary = old.get_unused_address()
            key = old.create_request(10000, 'existing', 3600, primary)
            old.save_db()
        storage = WalletStorage(path)
        new = Wallet(WalletDB(storage.read(), storage=storage, upgrade=True), config=self.config)
        self.assertEqual(new.get_addresses_for_display(), original)
        self.assertEqual(new.get_request(key).get_address(), primary)
        for script in FORMATS:
            candidate = new.get_unused_address(script_type=script)
            self.assertEqual(new.get_address_index(candidate), (0, 1))
            self.assertTrue(new.adb.is_mine(candidate))
        self.assertEqual(new.get_change_addresses(), old.get_change_addresses())
        self.assertEqual(new.get_change_addresses()[0], new.derive_address(1, 0))

    async def test_mixed_payments_and_signed_spend_after_restore(self):
        addresses = self.requests(self.restore())
        w = self.restore()
        # A synthetic funding transaction with one output per format.
        outputs = ''.join('a086010000000000' + bitcoin.var_int(len(script)).hex() + script.hex()
                          for script in map(bitcoin.address_to_script, addresses))
        funding = Transaction('0200000001' + 'ab' * 32 + '000000000151ffffffff03' + outputs + '00000000')
        w.adb.receive_tx_callback(funding, tx_height=TX_HEIGHT_UNCONFIRMED)
        self.assertEqual(sum(w.get_balance()), 300000)
        self.assertEqual(w.get_unused_address(), w.get_receiving_addresses()[3])
        self.assertEqual({coin.address for coin in w.get_utxos()}, set(addresses))
        dest = bitcoin.public_key_to_p2pkh(w.keystore.derive_pubkey(0, 100))
        tx = w.make_unsigned_transaction(
            outputs=[PartialTxOutput.from_address_and_value(dest, '!')],
            fee_policy=FixedFeePolicy(1000), locktime=4600000, rbf=True)
        self.assertEqual(3, len(tx.inputs()))
        # A separately restored signing wallet must recognize the PSBT.
        signer = self.restore(gap=1)
        original_domain = signer.get_addresses()
        self.assertFalse(signer.is_mine(addresses[1]))
        psbt = PartialTransaction.from_raw_psbt(tx.serialize())
        self.assertTrue(signer.can_sign(psbt))
        signer.sign_transaction(psbt, password=None)
        self.assertTrue(psbt.is_complete())
        self.assertEqual(original_domain, signer.get_addresses())
        self.assertTrue(w._verify_txin_signatures(psbt, {i: funding for i in range(3)}))

    async def test_increase_fee_keeps_lcc_payment_and_returns_change(self):
        w = self.restore()
        script = bitcoin.address_to_script(w.get_receiving_address())
        funding = Transaction('0200000001' + 'ab' * 32 + '000000000151ffffffff01'
                              + 'a086010000000000' + bitcoin.var_int(len(script)).hex()
                              + script.hex() + '00000000')
        w.adb.receive_tx_callback(funding, tx_height=TX_HEIGHT_UNCONFIRMED)
        dest = bitcoin.public_key_to_p2pkh(w.keystore.derive_pubkey(0, 100))
        self.assertFalse(w.is_mine(dest))
        original = w.make_unsigned_transaction(
            outputs=[PartialTxOutput.from_address_and_value(dest, 40000)],
            fee_policy=FixedFeePolicy(1000), locktime=4600000, rbf=True)
        w.sign_transaction(original, password=None)
        self.assertTrue(original.is_complete())
        replacement = w.bump_fee(tx=Transaction(original.serialize()), new_fee_rate=20)
        self.assertGreater(replacement.get_fee(), original.get_fee())
        self.assertEqual([o.value for o in replacement.outputs() if o.address == dest], [40000])
        self.assertEqual([o.value for o in replacement.outputs() if w.is_change(o.address)],
                         [60000 - replacement.get_fee()])
        w.sign_transaction(replacement, password=None)
        self.assertTrue(replacement.is_complete())
        self.assertTrue(w._verify_txin_signatures(replacement, {0: funding}))

    async def test_gap_counts_keys_not_scripts(self):
        w = self.restore(gap=2)
        first, second = w.get_receiving_addresses()
        paid = w.format_receiving_address(second, 'p2pkh')
        w.db.set_addr_history(paid, [('ab' * 32, 1)])
        with patch.object(w.adb, 'address_is_old', side_effect=lambda a: a == paid):
            self.assertEqual(w.synchronize(), 2)
            self.assertEqual(w.synchronize(), 0)
        self.assertEqual(len(w.get_receiving_addresses()), 4)
        self.assertEqual(w.num_unused_trailing_addresses(w.get_receiving_addresses()), 2)
        self.assertFalse(w.get_all_known_addresses_beyond_gap_limit())
        extra = w.create_new_address()
        self.assertEqual(set(w._receive_variants(extra)), w.get_all_known_addresses_beyond_gap_limit())
        self.assertEqual(w.get_receiving_addresses()[0], first)
        for script in FORMATS:
            self.assertTrue(w.adb.is_mine(w.format_receiving_address(extra, script)))

    async def test_ineligible_wallets_and_invalid_format(self):
        w = self.restore()
        with self.assertRaises(UserFacingException):
            w.get_unused_address(script_type='mweb')
        for other in (self.restore(w.get_receiving_address()), self.restore(w.get_master_public_key())):
            self.assertFalse(other.get_receive_formats())
            self.assertEqual(other.get_unused_address(), w.get_receiving_address())
            with self.assertRaises(UserFacingException):
                other.get_unused_address(script_type='p2pkh')

    async def test_lcc_uri_round_trip(self):
        wallet = self.restore()
        for address in self.requests(wallet):
            req = wallet.get_request_by_addr(address)
            uri = wallet.get_request_URI(req)
            self.assertTrue(uri.startswith('litecoincash:' + address + '?'))
            parsed = parse_bip21_URI(uri)
            self.assertEqual(address, parsed['address'])
            self.assertEqual(100000, parsed['amount'])
            self.assertEqual('test', parsed['message'])
            for other in ('bitcoin', 'litecoin'):
                with self.assertRaises(InvalidBitcoinURI):
                    parse_bip21_URI(uri.replace('litecoincash:', other + ':'))

    async def test_old_p2sh_is_display_only(self):
        wallet = self.restore()
        native, address, legacy = self.requests(wallet)
        req = wallet.get_request_by_addr(address)
        before = wallet.get_addresses(), wallet.get_unused_address(), wallet.get_request_URI(req)
        offer = old_p2sh_copy(wallet, req)
        alias = offer['address']
        self.assertTrue(alias.startswith('3'))
        self.assertIn('LCC', offer['warning'])
        self.assertIn('Bitcoin', offer['warning'])
        self.assertIn(address, offer['warning'])
        self.assertIn(alias, offer['warning'])
        # Core strips version 5 or 50 and uses the same HASH160 in OP_HASH160 <20> OP_EQUAL.
        version, h160 = bitcoin.b58_address_to_hash160(alias)
        self.assertEqual(5, version)
        self.assertEqual(b'\xa9\x14' + h160 + b'\x87', bitcoin.address_to_script(address))
        self.assertFalse(bitcoin.is_address(alias))
        self.assertFalse(wallet.is_mine(alias))
        self.assertEqual(before, (wallet.get_addresses(), wallet.get_unused_address(), wallet.get_request_URI(req)))
        for other in (native, legacy):
            self.assertFalse(old_p2sh_copy(wallet, wallet.get_request_by_addr(other)))
        restored = self.restore()
        self.assertTrue(restored.is_mine(bitcoin.hash160_to_p2sh(h160)))

    async def test_old_p2sh_only_for_active_verified_request(self):
        wallet = self.restore()
        address = wallet.get_unused_address(script_type='p2wpkh-p2sh')
        key = wallet.create_request(100000, 'test', 3600, address)
        req = wallet.get_request(key)
        self.assertTrue(old_p2sh_copy(wallet, req))
        for status in (PR_PAID, PR_EXPIRED):
            with patch.object(wallet, 'get_invoice_status', return_value=status):
                self.assertFalse(old_p2sh_copy(wallet, req))
        with patch.object(constants, 'net', constants.BitcoinTestnet):
            self.assertFalse(old_p2sh_copy(wallet, req))
        with patch.object(wallet, 'check_address_for_corruption', side_effect=InternalAddressCorruption):
            self.assertFalse(old_p2sh_copy(wallet, req))
        with patch.object(wallet, 'is_watching_only', return_value=True):
            self.assertFalse(old_p2sh_copy(wallet, req))
        wallet.delete_request(key)
        self.assertFalse(old_p2sh_copy(wallet, req))

    async def test_desktop_selector(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        try:
            from PyQt6.QtWidgets import QApplication
        except ImportError:
            self.skipTest('Qt is optional')
        from electrum.gui.qt.receive_tab import ReceiveFormatCombo, ReceiveTab
        from types import SimpleNamespace
        app = QApplication.instance() or QApplication([])
        w = self.restore()
        combo = ReceiveFormatCombo(w)
        tab = SimpleNamespace(wallet=w, receive_format=combo)
        self.assertEqual(combo.count(), 3)
        self.assertEqual(combo.currentIndex(), 0)
        for i, (script, prefix) in enumerate(FORMATS.items()):
            combo.setCurrentIndex(i)
            self.assertEqual(combo.currentData(), script)
            self.assertFalse(combo.itemIcon(i).isNull())
            addr = ReceiveTab.get_bitcoin_address_for_request(tab, None)
            self.assertTrue(addr.startswith(prefix))
            key = w.create_request(0, '', 3600, addr)
            if prefix == 'M':
                tab.previous_request = w.get_request(key)
                tab.addr = addr
                tab.window = Mock()
                tab.question = Mock(return_value=False)
                ReceiveTab._copy_old_p2sh(tab)
                tab.window.do_copy.assert_not_called()
                tab.question.return_value = True
                ReceiveTab._copy_old_p2sh(tab)
                self.assertTrue(tab.window.do_copy.call_args.args[0].startswith('3'))
                tab.window.do_copy.reset_mock()
                tab.question.side_effect = lambda *a, key=key, **kw: (w.delete_request(key) or True)
                ReceiveTab._copy_old_p2sh(tab)
                tab.window.do_copy.assert_not_called()

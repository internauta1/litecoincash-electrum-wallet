"""Offline LCC receive, recovery and signing checks using only public test vectors."""
import os
from unittest.mock import patch

from electrum import bitcoin, SimpleConfig
from electrum.address_synchronizer import TX_HEIGHT_UNCONFIRMED
from electrum.fee_policy import FixedFeePolicy
from electrum.storage import WalletStorage
from electrum.transaction import PartialTransaction, PartialTxOutput, Transaction
from electrum.util import UserFacingException
from electrum.wallet import Standard_Wallet, Wallet, restore_wallet_from_text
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
            w.create_request(0, '', 3600, addr)

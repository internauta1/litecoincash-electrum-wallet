import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from electrum import bitcoin, constants, keystore, mnemonic
from electrum.bip32 import BIP32Node
from electrum.storage import WalletStorage
from electrum.util import UserFacingException
from electrum.wallet_db import WalletDB
from electrum.wizard import NewWalletWizard


class WalletSetupTest(unittest.TestCase):
    def setUp(self):
        self.wizard = NewWalletWizard(None, Mock())

    def test_seed_round_trip(self):
        seed = mnemonic.Mnemonic('en').make_seed(seed_type='segwit')
        self.assertTrue(self.wizard.validate_seed(seed, 'electrum', 'standard')[0])
        keys = []
        with tempfile.TemporaryDirectory() as tmp:
            for kind in ('createseed', 'haveseed'):
                path = os.path.join(tmp, kind)
                self.wizard.create_storage(path, dict(
                    wallet_type='standard', keystore_type=kind,
                    seed=seed, seed_type='segwit', seed_extend=False,
                    password=None, encrypt=False))
                storage = WalletStorage(path)
                db = WalletDB(storage.read(), storage=storage, upgrade=True)
                keys.append(db.get('keystore')['xpub'])
        self.assertTrue(keys[0])
        self.assertEqual(*keys)

    def test_master_key_types(self):
        for xtype in ('standard', 'p2wpkh-p2sh', 'p2wpkh', 'p2wsh', 'mweb'):
            key = BIP32Node.from_rootseed(bytes(range(32)), xtype=xtype).to_xpub()
            with self.subTest(xtype=xtype):
                self.assertEqual(self.wizard.validate_master_key(key, 'standard')[0],
                                 xtype in ('standard', 'p2wpkh-p2sh', 'p2wpkh'))
                self.assertEqual(self.wizard.validate_master_key(key, 'multisig')[0],
                                 xtype in ('standard', 'p2wsh'))

    def test_no_mweb_setup(self):
        for kind in ('mwebseed', 'masterkeymweb'):
            self.assertIsNone(self.wizard.on_keystore_type({'keystore_type': kind}))
        with patch.object(mnemonic, 'calc_seed_type', return_value='mweb'):
            valid, _, message, _ = self.wizard.validate_seed('test', 'electrum', 'standard')
            self.assertFalse(valid)
            self.assertIn('MWEB', message)

    def test_bad_import_does_not_create_empty_wallet(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'invalid')
            for values in ({'private_key_list': 'invalid'}, {'address_list': ''},
                           {'address_list': '14gcRovpkCoGkCNBivQBvw7eso7eiNAbxG'}):
                with self.assertRaises(UserFacingException):
                    self.wizard.create_storage(path, dict(wallet_type='imported', **values))
                self.assertFalse(os.path.exists(path))

    def test_core_and_legacy_wif(self):
        # Public test scalar only. Previous LCC builds used 0xb0 + 48.
        secret = bytes(range(32))
        payload = secret + b'\x01'
        core = bitcoin.EncodeBase58Check(b'\xb0' + payload)
        legacy = bitcoin.EncodeBase58Check(b'\xe0' + payload)
        for wif in (core, legacy):
            self.assertEqual(bitcoin.deserialize_privkey(wif), ('p2pkh', secret, True))
        for kind in bitcoin.PUBKEYHASH_SCRIPT_TYPES:
            self.assertEqual(bitcoin.serialize_privkey(secret, True, kind), kind + ':' + core)
            internal = bitcoin.serialize_privkey(secret, True, kind, internal_use=True)
            for key in (kind + ':' + core, kind + ':' + legacy, internal):
                self.assertEqual(bitcoin.deserialize_privkey(key), (kind, secret, True))
        self.assertFalse(bitcoin.is_private_key(bitcoin.EncodeBase58Check(b'\x80' + payload)))


class WalletSetupGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        try:
            from PyQt6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest('Qt is optional')
        cls.app = QApplication.instance() or QApplication([])

    def test_desktop_choices(self):
        from electrum.gui.qt.wizard.wallet import WCWalletType, WCKeystoreType, WCCosignerKeystore
        wizard = NewWalletWizard(None, Mock())
        for page, expected in (
            (WCWalletType, ['standard', 'multisig', 'imported']),
            (WCKeystoreType, ['createseed', 'haveseed', 'masterkey']),
            (WCCosignerKeystore, ['masterkey', 'haveseed']),
        ):
            widget = page(None, wizard)
            self.assertEqual([item.key for item in widget.choice_w.choices], expected)
            for button in widget.choice_w.group.buttons():
                self.assertNotRegex(button.text(), 'MWEB|Cupcake')

    def test_mobile_units(self):
        from electrum.gui.qml.qeconfig import QEConfig
        view = Mock()
        for unit, precision in [('LCC', 7), ('mLCC', 4), ('uLCC', 1), ('sat', 0)]:
            view.config.get_base_unit.return_value = unit
            regex = QEConfig._btcAmountRegex(view)
            self.assertTrue(regex.match('1' if not precision else '0.' + '1' * precision).hasMatch())
            self.assertFalse(regex.match('0.' + '1' * (precision + 1)).hasMatch())

    def test_mobile_derivation(self):
        from electrum.gui.qml.qebitcoin import QEBitcoin
        mobile = QEBitcoin(None)
        for net in (constants.BitcoinMainnet, constants.BitcoinTestnet):
            with patch.object(constants, 'net', net):
                for script, expected in (
                    ('p2pkh', keystore.bip44_derivation(0)),
                    ('p2wpkh-p2sh', keystore.bip44_derivation(0, 49)),
                    ('p2wpkh', keystore.bip44_derivation(0, 84)),
                    ('p2sh', "m/45'/0"),
                    ('p2wsh', keystore.purpose48_derivation(0, 'p2wsh')),
                    ('p2wsh-p2sh', keystore.purpose48_derivation(0, 'p2wsh-p2sh')),
                ):
                    self.assertEqual(mobile.defaultDerivationPath(script), expected)

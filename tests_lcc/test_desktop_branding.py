import os
import threading
import unittest
from unittest.mock import Mock, patch

from electrum import SimpleConfig, i18n
from electrum.exchange_rate import FxThread
from electrum.gui import messages
from electrum.wallet import restore_wallet_from_text
from tests import ElectrumTestCase
from tests_lcc.test_receive_formats import SEED


class DesktopBrandingTest(ElectrumTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PyQt6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("Qt is optional")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.config = SimpleConfig({"electrum_path": self.electrum_path, "offline": True})

    def test_translation_keeps_lcc_name(self):
        with patch.object(i18n, "_language", i18n._get_null_translations()):
            for name in ("Electrum", "Electrum-LTC", "Electrum-LCC"):
                self.assertEqual(i18n._(name + " Terms of Use"), "Electrum-LCC Terms of Use")
            self.assertEqual(i18n._("ElectrumX"), "ElectrumX")
        with patch.object(i18n, "_language") as catalogue:
            catalogue.pgettext.return_value = "Termos do Electrum-LTC"
            self.assertEqual(i18n._("Electrum Terms", context="wallet"), "Termos do Electrum-LCC")

    def test_lcc_currency_in_translated_labels(self):
        with patch.object(i18n, "_language", i18n._get_null_translations()):
            self.assertEqual(i18n._("BTC balance"), "LCC balance")
            self.assertEqual(i18n._("Invalid Litecoin Address"), "Invalid Litecoin Cash Address")
            self.assertEqual(i18n._("Your bitcoins"), "Your LCC")
            self.assertEqual(i18n._("Litecoin Cash URI"), "Litecoin Cash URI")
            self.assertEqual(i18n._("https://litecoin.org/{bitcoin}"), "https://litecoin.org/{bitcoin}")
        with patch.object(i18n, "_language") as catalogue:
            catalogue.pgettext.return_value = "Saldo em BTC"
            self.assertEqual(i18n._("LTC balance", context="wallet"), "Saldo em LCC")
            catalogue.pgettext.assert_called_once_with("wallet", "BTC balance")
            catalogue.gettext.return_value = "Endere\u00e7o Bitcoin"
            self.assertEqual(i18n._("Bitcoin address"), "Endere\u00e7o Litecoin Cash")

    def test_cancel_does_not_accept_terms(self):
        from electrum.gui.qt.wizard.terms_of_use import QETermsOfUseWizard

        dialog = QETermsOfUseWizard(self.config, self.app)
        self.addCleanup(dialog.close)
        self.app.processEvents()
        dialog.back_button.click()
        self.assertEqual(self.config.TERMS_OF_USE_ACCEPTED, 0)

    def test_terms_screen(self):
        from electrum.gui.qt.wizard.terms_of_use import QETermsOfUseWizard

        self.assertGreater(messages.TERMS_OF_USE_LATEST_VERSION, 1)
        self.config.TERMS_OF_USE_ACCEPTED = 1
        dialog = QETermsOfUseWizard(self.config, self.app)
        self.addCleanup(dialog.close)
        self.app.processEvents()
        self.assertEqual(dialog.windowTitle(), "Electrum-LCC Terms of Use")
        page = dialog.main_widget.currentWidget()
        self.assertIn("Litecoin Cash (LCC)", page.tos_label.text())
        self.assertNotIn("Electrum Technologies", page.tos_label.text())
        image = page.img_label2.pixmap().toImage()
        pixels = [image.pixelColor(x, y) for y in range(image.height()) for x in range(image.width())]
        visible = [c for c in pixels if c.alpha() > 128]
        self.assertTrue(visible)
        self.assertTrue(all(c.green() > max(c.red(), c.blue()) for c in visible))
        self.assertEqual(self.config.TERMS_OF_USE_ACCEPTED, 1)
        dialog.next_button.click()
        self.assertEqual(self.config.TERMS_OF_USE_ACCEPTED, messages.TERMS_OF_USE_LATEST_VERSION)

    async def test_first_start(self):
        self.check_window()

    async def test_previous_update_preference(self):
        self.config.set_key("check_updates", True)
        self.check_window()

    def check_window(self):
        from electrum.gui.qt.main_window import ElectrumWindow
        from electrum.gui.qt.util import read_QIcon

        wallet = restore_wallet_from_text(
            SEED, path=os.path.join(self.electrum_path, "sample"), config=self.config,
            gap_limit=4, gap_limit_for_change=2,
        )["wallet"]
        wallet.create_request(100000, "Test", 3600, wallet.get_receiving_addresses()[0])
        gui = Mock(config=self.config, gui_thread=threading.current_thread())
        gui.daemon.network = None
        gui.daemon.fx = FxThread(config=self.config)
        self.addCleanup(gui.daemon.fx.unregister_callbacks)
        gui.app.primaryScreen.return_value = self.app.primaryScreen()
        with patch.object(ElectrumWindow, "question", return_value=False) as prompt, \
                patch("electrum.gui.qt.main_window.webopen") as webopen:
            window = ElectrumWindow(gui, wallet)
            self.addCleanup(window.close)
            self.app.processEvents()
            prompt.assert_not_called()
            webopen.assert_not_called()
            self.assertFalse(hasattr(window, "_update_check_thread"))
            self.assertFalse(hasattr(window, "update_check_button"))
            tab = window.receive_tab
            requests = tab.request_list
            self.assertEqual(requests.std_model.rowCount(), 1)
            row_icon = requests.std_model.item(0, requests.Columns.DATE).icon()
            expected = read_QIcon("lcc_request.png")
            self.assertFalse(expected.isNull())
            self.assertEqual(row_icon.cacheKey(), expected.cacheKey())
            self.assertEqual(tab.create_onchain_invoice_button.icon().cacheKey(), expected.cacheKey())
            actions = [a for a in window.help_menu.actions() if "GitHub" in a.text()]
            self.assertEqual(len(actions), 1)
            actions[0].trigger()
            webopen.assert_called_once_with("https://github.com/internauta1/litecoincash-electrum-wallet/releases")

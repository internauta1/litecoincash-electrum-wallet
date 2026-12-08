import unittest

from electrum.lcc_hive12 import Hive12Error, hive12_bee_hash, verify_hive12_bee_hash


# Mainnet block 4,586,156 commits to the BCT TXID in mixed case.
DETERMINISTIC_STRING = (
    "0fe3f70ea8e24d8c28892d05477f89f6e1649ae8e9a45e1312dea60dc621deff"
    "113360825bedec50912d80fa1afbd88e70de74dd4d11750523c4ff869fb48305"
    "9260a402921f8153d2afc17b53ea2a0bf0a7907a5106a8b70ddf1cbc5f60b2de"
    "69847d96cb8ec192357bcc9b5dc259592005d80484d96007cd757bed0c0bee85"
    "765abd5ea5f857748bd52377d1453ed336f83dc30e96a4e9556ec519dfbf9a3a"
    "95967321f6ced895ba3ba2a0c474de2200c2eceb2f0c62d859e3d337506c5e80"
)
BCT_TXID = "fc27707DEE82A6675Cd4c6Ae660E4775AeD62434d6b15F30CcCC583068d29879"
BEE_NONCE = 1
BITS = 0x1E00CC94


class Hive12BeeHashTests(unittest.TestCase):
    def test_hashes_the_historical_identifier_verbatim(self):
        digest = hive12_bee_hash(DETERMINISTIC_STRING, BCT_TXID, BEE_NONCE)
        self.assertEqual(
            digest.hex(),
            "64a439d0432dc82602e650a14850ee8e2d1a5de7dd4261a3526097a19d000000",
        )
        self.assertTrue(verify_hive12_bee_hash(
            deterministic_string=DETERMINISTIC_STRING,
            bct_txid=BCT_TXID,
            bee_nonce=BEE_NONCE,
            expected_bits=BITS,
        ))

    def test_lowercasing_the_identifier_changes_the_proof(self):
        with self.assertRaisesRegex(Hive12Error, "does not satisfy difficulty"):
            verify_hive12_bee_hash(
                deterministic_string=DETERMINISTIC_STRING,
                bct_txid=BCT_TXID.lower(),
                bee_nonce=BEE_NONCE,
                expected_bits=BITS,
            )

    def test_rejects_non_hexadecimal_input(self):
        with self.assertRaisesRegex(Hive12Error, "must be hexadecimal"):
            hive12_bee_hash(DETERMINISTIC_STRING, "g" + BCT_TXID[1:], BEE_NONCE)

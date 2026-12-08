import unittest

from electrum.lcc_hive import HiveProofError, verify_signature


# Public coinbase proof and deterministic history for mainnet block 1,838,663.
SIGNATURE = bytes.fromhex(
    "1b1ed67ffd6d2eef603c274ba11adde4e0e46e7a61aabd6c0f67944b4d251ac2223"
    "350bd62f05a68693016e7a275e626ad20ca66fb1bb9e70a94ab9357fd8d3d41"
)
PREVIOUS_HASHES = (
    "d90cc1295a6284f6d87f895aeef42aa19defb0159d23eb68cbb605b1a075a5ca",
    "000000000000000a74a37edbf05de0367ff7bee19c0d80c4021a9716eaf9278d",
    "000000000000001457f8f7e4f8efc20e2658153a3226cf4efa45722bf4049d98",
    "3666703beed3e157b8cfe7c8882a62af845f2b37a3c677da023dd8b0a66adf3b",
    "0000000000000001196724f1b1a861a538708bb59121b37728a743bee65c30da",
    "7cd30e5c349acfa3deff87bd111b79635b2622ec095b0e9be7b6bc969f18c010",
)
REWARD_HASH160 = bytes.fromhex("63fde17d8aed24fc2ba40272e5d46d22b3762cd6")


class HiveSignatureTests(unittest.TestCase):
    def test_historical_uncompressed_reward_key(self):
        self.assertTrue(verify_signature(SIGNATURE, PREVIOUS_HASHES, REWARD_HASH160))

    def test_changing_key_encoding_changes_reward_hash(self):
        compressed_signature = bytes([SIGNATURE[0] + 4]) + SIGNATURE[1:]
        with self.assertRaisesRegex(HiveProofError, "reward address mismatch"):
            verify_signature(compressed_signature, PREVIOUS_HASHES, REWARD_HASH160)

    def test_rejects_invalid_signature(self):
        invalid_signature = SIGNATURE[:1] + bytes(64)
        with self.assertRaises(HiveProofError):
            verify_signature(invalid_signature, PREVIOUS_HASHES, REWARD_HASH160)

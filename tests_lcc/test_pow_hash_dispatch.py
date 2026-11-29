from unittest.mock import patch

from electrum.blockchain import (
    deserialize_header,
    hash_header,
    pow_hash_header,
    serialize_header,
)

RAW = bytes.fromhex(
    "00000020759a2e5043c5328973d56125ea0dcfe3"
    "6a70d23bc52b68a22a9b7c3cd007fae157788a1"
    "db01e5e7854080c3ee9a35680320d44fae6216b3"
    "e9ef44cc5ca1772390be0895affff001d095c8db7"
)

EXPECTED = (
    "00000000de1e4e93317241177b5f1d72"
    "fc151c6e76815e9b0be4961dfd309d60"
)

assert len(RAW) == 80

header = deserialize_header(RAW, 1371112)

assert hash_header(header) == EXPECTED
assert pow_hash_header(header) == EXPECTED

print("OK: bloco 1371112 SHA256d")

hive = dict(header, block_height=1766016, version=536870912, nonce=192)
try:
    pow_hash_header(hive)
except NotImplementedError:
    print("OK: Hive exige o verificador dedicado")
else:
    raise AssertionError("Hive aceite como prova de trabalho")

minotaurx = dict(header, block_height=2540194, version=65536, nonce=3993042944)
native_digest = bytes(range(32))
with patch("electrum.lcc_minotaurx.minotaurx_hash", return_value=native_digest) as native:
    assert pow_hash_header(minotaurx) == native_digest[::-1].hex()
    native.assert_called_once_with(serialize_header(minotaurx))
print("OK: MinotaurX usa a prova de trabalho nativa")

print("LCC POW DISPATCH TEST OK")

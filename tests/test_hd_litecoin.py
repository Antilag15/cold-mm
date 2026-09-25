"""Key derivation and Litecoin transaction vectors (ported from the old
tools/selftest.py, plus SLIP-10). Published test vectors only - a locally
self-consistent signer can still be wrong, which is what these catch."""
from __future__ import annotations

import pytest
from coincurve import PublicKey

from app.chains import hd
from app.chains.litecoin import keys, tx
from app.chains.litecoin.keys import MAINNET

XPRV = bytes.fromhex("0488ADE4")
XPUB = bytes.fromhex("0488B21E")
ABANDON = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"


def btc_address(node) -> str:
    return hd.b58check_encode(b"\x00" + hd.hash160(node.public_key))


def bech32_encode(hrp: str, witver: int, program: bytes) -> str:
    data = [witver] + keys._convertbits(list(program), 8, 5)
    polymod = keys._bech32_polymod(keys._bech32_hrp_expand(hrp) + data + [0] * 6) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(keys.BECH32_CHARSET[d] for d in data + checksum)


# ------------------------------------------------------------------ BIP32 --
def test_bip32_vector_1():
    master = hd.ExtendedKey.from_seed(bytes.fromhex("000102030405060708090a0b0c0d0e0f"))
    assert master.serialize(XPRV, True) == (
        "xprv9s21ZrQH143K3QTDL4LXw2F7HEK3wJUD2nW2nRk4stbPy6cq3jPPqjiChkVvvNKmPGJxWUtg6LnF5kejMRNNU3TGtRBeJgk33yuGBxrMPHi")
    assert master.serialize(XPUB, False) == (
        "xpub661MyMwAqRbcFtXgS5sYJABqqG9YLmC4Q1Rdap9gSE8NqtwybGhePY2gZ29ESFjqJoCu1Rupje8YtGqsefD265TMg7usUDFdp6W1EGMcet8")
    assert master.derive_path("m/0'").serialize(XPRV, True) == (
        "xprv9uHRZZhk6KAJC1avXpDAp4MDc3sQKNxDiPvvkX8Br5ngLNv1TxvUxt4cV1rGL5hj6KCesnDYUhd7oWgT11eZG7XnxHrnYeSvkzY7d2bhkJ7")
    assert master.derive_path("m/0'/1").serialize(XPUB, False) == (
        "xpub6ASuArnXKPbfEwhqN6e3mwBcDTgzisQN1wXN9BJcM47sSikHjJf3UFHKkNAWbWMiGj7Wf5uMash7SyYq527Hqck2AxYysAA7xmALppuCkwQ")
    assert master.derive_path("m/0'/1/2'/2/1000000000").serialize(XPRV, True) == (
        "xprvA41z7zogVVwxVSgdKUHDy1SKmdb533PjDz7J6N6mV6uS3ze1ai8FHa8kmHScGpWmj4WggLyQjgPie1rFSruoUihUZREPSL39UNdE3BBDu76")


def test_bip32_vector_3_leading_zero():
    master = hd.ExtendedKey.from_seed(bytes.fromhex(
        "4b381541583be4423346c643850da4b320e46a87ae3d2a4e6da11eba819cd4acba45d239319ac14f863b8d5ab5a0d0c64d2e8a1e7d1457df2e5a3c51c73235be"))
    assert master.serialize(XPRV, True) == (
        "xprv9s21ZrQH143K25QhxbucbDDuQ4naNntJRi4KUfWT7xo4EKsHt2QJDu7KXp1A3u7Bi1j8ph3EGsZ9Xvz9dGuVrtHHs7pXeTzjuxBrCmmhgC6")


def test_bip39_trezor_vector_and_bip44():
    seed = hd.mnemonic_to_seed(ABANDON)
    assert seed.hex() == ("5eb00bbddcf069084889a8ab9155568165f5c453ccb85e70811aaed6f6da5fc1"
                          "9a5ac40b389cd370d086206dec8aa6c43daea6690f20ad3d8d48b2d2ce9e38e4")
    master = hd.ExtendedKey.from_seed(seed)
    assert btc_address(master.derive_path("m/44'/0'/0'/0/0")) == "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA"


def test_mnemonic_problems():
    assert hd.mnemonic_problem(ABANDON) is None
    assert "12, 15" in hd.mnemonic_problem("abandon abandon")
    assert hd.mnemonic_problem(ABANDON.replace("about", "abandon")) is not None


# ---------------------------------------------------------------- SLIP-10 --
@pytest.mark.parametrize("path,key", [
    ("m", "2b4be7f19ee27bbf30c667b642d5f4aa69fd169872f8fc3059c08ebae2eb19e7"),
    ("m/0'", "68e0fe46dfb67e368c75379acec591dad19df3cde26e63b93a8e704f1dade7a3"),
    ("m/0'/1'", "b1d0bad404bf35da785a64ca1ac54b2617211d2777696fbffaf208f746ae84f2"),
])
def test_slip10_ed25519_vector_1(path, key):
    seed = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    assert hd.slip10_ed25519(seed, path).hex() == key


def test_slip10_refuses_unhardened():
    with pytest.raises(ValueError):
        hd.slip10_ed25519(bytes(16), "m/44'/501'/0")


# ------------------------------------------------------- Litecoin addresses --
REFERENCE = "LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT"


def test_litecoin_address_round_trip():
    payload = hd.b58check_decode(REFERENCE)
    assert payload[0] == MAINNET.p2pkh
    assert keys.p2pkh_address(payload[1:], MAINNET) == REFERENCE
    assert tx.validate_address(REFERENCE, MAINNET)["type"] == "Legacy P2PKH"
    assert tx.address_to_script(REFERENCE, MAINNET).hex() == "76a914" + payload[1:].hex() + "88ac"


@pytest.mark.parametrize("bad", ["", "not-an-address", "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA",
                                 "LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvX",
                                 "0x52908400098527886E0F7030069857D2E4169EE7"])
def test_litecoin_rejects_bad_addresses(bad):
    with pytest.raises(tx.TxError):
        tx.validate_address(bad, MAINNET)


def test_litecoin_accepts_p2sh_and_segwit():
    program = hd.b58check_decode(REFERENCE)[1:]
    p2sh = hd.b58check_encode(bytes([MAINNET.p2sh]) + program)
    assert tx.validate_address(p2sh, MAINNET)["type"] == "P2SH"
    assert tx.validate_address(bech32_encode("ltc", 0, program), MAINNET)["type"] == "SegWit P2WPKH"


def test_bip173_vectors():
    btc = keys.Network(name="bitcoin", p2pkh=0, p2sh=5, p2sh_legacy=5, wif=0x80, bech32_hrp="bc",
                       xprv=XPRV, xpub=XPUB, coin_type=0)
    assert tx.address_to_script("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", btc).hex() == \
        "0014751e76e8199196d454941c45d1b3a323f1433bd6"
    assert tx.address_to_script(
        "bc1qrp33g0q5c5txsp9arysrx4k6zdkfs4nce4xj0gdcccefvpysxf3qccfmv3", btc).hex() == \
        "00201863143c14c5166804bd19203356da136c985678cd4d27a1b8c6329604903262"
    for bad in ("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5", "bc1rw5uspcuh",
                "tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx"):
        assert keys.bech32_decode(bad, "bc") is None


# ------------------------------------------------------------ transactions --
def _read_varint(buf, pos):
    first = buf[pos]
    if first < 0xFD:
        return first, pos + 1
    width = {0xFD: 2, 0xFE: 4, 0xFF: 8}[first]
    return int.from_bytes(buf[pos + 1:pos + 1 + width], "little"), pos + 1 + width


def _parse(raw: bytes) -> dict:
    """A deliberately separate deserialiser, so the test does not reuse the
    code that produced the bytes."""
    pos = 4
    n_in, pos = _read_varint(raw, pos)
    inputs = []
    for _ in range(n_in):
        txid = raw[pos:pos + 32][::-1].hex()
        vout = int.from_bytes(raw[pos + 32:pos + 36], "little")
        pos += 36
        length, pos = _read_varint(raw, pos)
        inputs.append({"txid": txid, "vout": vout, "script": raw[pos:pos + length]})
        pos += length + 4
    n_out, pos = _read_varint(raw, pos)
    outputs = []
    for _ in range(n_out):
        value = int.from_bytes(raw[pos:pos + 8], "little")
        pos += 8
        length, pos = _read_varint(raw, pos)
        outputs.append({"value": value, "script": raw[pos:pos + length].hex()})
        pos += length
    return {"inputs": inputs, "outputs": outputs, "trailing": len(raw) - pos - 4}


def test_sweep_transaction_signatures_verify():
    master = hd.ExtendedKey.from_seed(hd.mnemonic_to_seed(ABANDON))
    node = master.derive_path("m/44'/2'/0'/0/0")
    own = keys.node_address(node, MAINNET)
    p2sh = hd.b58check_encode(bytes([MAINNET.p2sh]) + hd.b58check_decode(REFERENCE)[1:])
    utxos = [tx.Utxo(txid="a" * 64, vout=0, value=5_000_000, address=own, confirmations=6),
             tx.Utxo(txid="b" * 64, vout=1, value=3_000_000, address=own, confirmations=6)]
    signed = tx.create_sweep_transaction(utxos=utxos, privkey_hex=node.key.hex(),
                                         destination=REFERENCE, network=MAINNET, fee_rate=15,
                                         extra_outputs=[(p2sh, 80_000)])
    raw = bytes.fromhex(signed["raw_hex"])
    assert signed["sent"] + signed["platform_fee"] + signed["fee"] == 8_000_000
    parsed = _parse(raw)
    assert parsed["trailing"] == 0
    assert [i["txid"] for i in parsed["inputs"]] == ["a" * 64, "b" * 64]
    assert parsed["outputs"][0]["value"] == 80_000
    assert parsed["outputs"][1]["value"] == signed["sent"]
    assert tx.parse_outpoints(signed["raw_hex"]) == [("a" * 64, 0), ("b" * 64, 1)]

    script_code = tx.address_to_script(own, MAINNET)
    outputs = [(tx.address_to_script(p2sh, MAINNET), 80_000),
               (tx.address_to_script(REFERENCE, MAINNET), signed["sent"])]
    pub = PublicKey(node.public_key)
    for index, vin in enumerate(parsed["inputs"]):
        script = vin["script"]
        sig = script[1:1 + script[0]]
        rest = script[1 + script[0]:]
        assert rest[1:1 + rest[0]] == node.public_key
        assert sig[-1] == 0x01
        assert pub.verify(sig[:-1], tx._sighash(utxos, outputs, index, script_code), hasher=None)


def test_sweep_refuses_dust_remainder():
    master = hd.ExtendedKey.from_seed(hd.mnemonic_to_seed(ABANDON))
    node = master.derive_path("m/44'/2'/0'/0/0")
    utxos = [tx.Utxo(txid="c" * 64, vout=0, value=12_000, address="", confirmations=6)]
    with pytest.raises(tx.TxError):
        tx.create_sweep_transaction(utxos=utxos, privkey_hex=node.key.hex(), destination=REFERENCE,
                                    network=MAINNET, fee_rate=15)

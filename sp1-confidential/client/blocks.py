"""Two pinned Cancun-era Ethereum mainnet blocks and RSP output encoding."""
from pathlib import Path
import json

BLOCKS = (21740136, 21000000)
FIELDS = ("parentHash sha3Uncles miner stateRoot transactionsRoot receiptsRoot logsBloom "
          "difficulty number gasLimit gasUsed timestamp extraData mixHash nonce baseFeePerGas "
          "withdrawalsRoot blobGasUsed excessBlobGas parentBeaconBlockRoot").split()
NUMBERS = set("difficulty number gasLimit gasUsed timestamp baseFeePerGas blobGasUsed excessBlobGas".split())


def unsigned(value):
    return value.to_bytes((value.bit_length() + 7) // 8, "big")


def rlp(payload, offset=128):
    if offset == 128 and len(payload) == 1 and payload[0] < 128:
        return payload
    if len(payload) < 56:
        return bytes([offset + len(payload)]) + payload
    length = unsigned(len(payload))
    return bytes([offset + 55 + len(length)]) + length + payload


def validate_hash(block):
    from Crypto.Hash import keccak

    def raw(field):
        return bytes.fromhex(block[field][2:])

    def number(field):
        return int(block[field], 16)

    names = FIELDS + [f for f in ("requestsHash", "blockAccessListHash", "slotNumber") if block.get(f) is not None]
    fields = [unsigned(number(f)) if f in NUMBERS or f == "slotNumber" else raw(f) for f in names]
    encoded = rlp(b"".join(rlp(x) for x in fields), 192)
    if "0x" + keccak.new(digest_bits=256, data=encoded).hexdigest() != block["hash"]:
        raise ValueError("Ethereum header hash mismatch")


def header(block):
    validate_hash(block)

    def raw(field):
        return bytes.fromhex(block[field][2:])

    def number(field):
        return int(block[field], 16)

    # RSP commits the whole header using bincode. These blocks precede requestsHash.
    def u64(value):
        return value.to_bytes(8, "little")

    def buf(data):
        return u64(len(data)) + data

    return (b"".join(buf(raw(f)) for f in FIELDS[:6])
            + b"\x01" + buf(raw("withdrawalsRoot")) + buf(raw("logsBloom"))
            + buf(number("difficulty").to_bytes(32, "big"))
            + b"".join(u64(number(f)) for f in ("number", "gasLimit", "gasUsed", "timestamp"))
            + buf(raw("mixHash")) + buf(raw("nonce"))
            + b"".join(b"\x01" + u64(number(f)) for f in ("baseFeePerGas", "blobGasUsed", "excessBlobGas"))
            + b"\x01" + buf(raw("parentBeaconBlockRoot")) + b"\x00" + buf(raw("extraData")))


def load(height):
    if height not in BLOCKS:
        raise ValueError("unknown block")
    block = json.loads(Path(__file__).with_name(f"{height}.json").read_text())
    if int(block["number"], 16) != height:
        raise ValueError("unexpected block height")
    return block


if __name__ == "__main__":
    for height in BLOCKS:
        Path(f".runtime/{height}.header").write_bytes(header(load(height)))

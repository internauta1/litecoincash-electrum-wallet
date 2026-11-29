"""Litecoin Cash mainnet P2P block retrieval.

Uses Bitcoin-compatible P2P messages.
Downloaded data is untrusted until verified locally.

No Litecoin Cash Core RPC dependency.
"""

import asyncio
import hashlib
import secrets
import struct
import time
from dataclasses import dataclass

from .blockchain import hash_header
from .lcc_hive import HiveProofError
from .lcc_hive_block import HiveBlockError, verify_hive_full_block_structure


MAGIC = bytes.fromhex("c7e4baf8")
DEFAULT_PORT = 62458
PROTOCOL_VERSION = 70015

MAX_MESSAGE_SIZE = 8_000_000
NODE_WITNESS = 1 << 3
MSG_WITNESS_BLOCK = 0x40000002


class LCCP2PError(Exception):
    pass


@dataclass
class P2PBlockStats:
    tcp_attempts: int = 0
    connections: int = 0
    handshakes: int = 0
    requests: int = 0
    block_bytes: int = 0
    connect_seconds: float = 0
    handshake_seconds: float = 0
    request_seconds: float = 0
    structure_seconds: float = 0


def sha256d(data):
    return hashlib.sha256(
        hashlib.sha256(data).digest()
    ).digest()


def pack_message(command, payload=b""):
    if not command.isascii() or len(command) > 12:
        raise LCCP2PError("Invalid P2P command")

    if len(payload) > MAX_MESSAGE_SIZE:
        raise LCCP2PError("P2P payload too large")

    return (
        MAGIC
        + command.encode("ascii").ljust(12, b"\x00")
        + struct.pack("<I", len(payload))
        + sha256d(payload)[:4]
        + payload
    )


def make_version():
    """Construct protocol 70015 version handshake."""
    addr = (
        struct.pack("<Q", 0)
        + bytes(16)
        + struct.pack(">H", DEFAULT_PORT)
    )

    agent = b"/Electrum-LCC:0.9.0/"

    return (
        struct.pack(
            "<iQq",
            PROTOCOL_VERSION,
            NODE_WITNESS,
            int(time.time()),
        )
        + addr
        + addr
        + secrets.token_bytes(8)
        + bytes([len(agent)])
        + agent
        + struct.pack("<i", 0)
        + b"\x00"
    )


async def read_message(reader, timeout):
    header = await asyncio.wait_for(
        reader.readexactly(24),
        timeout=timeout,
    )

    if header[:4] != MAGIC:
        raise LCCP2PError("Incorrect network magic")

    raw_command = header[4:16]
    command = raw_command.split(b"\x00", 1)[0]

    if not command or any(
        c < 32 or c > 126 for c in command
    ):
        raise LCCP2PError("Invalid message command")

    length = struct.unpack("<I", header[16:20])[0]

    if length > MAX_MESSAGE_SIZE:
        raise LCCP2PError("Oversized P2P message")

    payload = await asyncio.wait_for(
        reader.readexactly(length),
        timeout=timeout,
    )

    if sha256d(payload)[:4] != header[20:24]:
        raise LCCP2PError("Incorrect P2P checksum")

    return command.decode("ascii"), payload


class _BlockConnection:
    """One sequential request stream, reusable after a verified response."""

    def __init__(self, stats):
        self.stats = stats
        self.peer = None
        self.reader = None
        self.writer = None

    async def close(self):
        writer = self.writer
        self.peer = self.reader = self.writer = None
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1)
            except (OSError, asyncio.TimeoutError):
                pass

    async def _send(self, command, payload=b""):
        self.writer.write(pack_message(command, payload))
        await self.writer.drain()

    async def _handshake(self, timeout):
        await self._send("version", make_version())
        received_version = False

        while True:
            command, payload = await read_message(self.reader, timeout)

            if command == "version":
                if received_version or len(payload) < 20:
                    raise LCCP2PError("Invalid version handshake")
                peer_version, peer_services = struct.unpack_from("<iQ", payload)
                if peer_version < 70002:
                    raise LCCP2PError("Peer protocol too old")
                if not (peer_services & NODE_WITNESS):
                    raise LCCP2PError("Peer does not advertise witness support")
                received_version = True
                await self._send("verack")
            elif command == "verack":
                if not received_version:
                    raise LCCP2PError("Unexpected verack")
                return
            elif command == "ping":
                await self._send("pong", payload)

    async def _connect(self, peer, timeout):
        started = time.monotonic()
        self.stats.tcp_attempts += 1
        try:
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(*peer), timeout=timeout
            )
            self.stats.connections += 1
        finally:
            self.stats.connect_seconds += time.monotonic() - started

        started = time.monotonic()
        try:
            await asyncio.wait_for(self._handshake(timeout), timeout)
            self.stats.handshakes += 1
            self.peer = peer
        finally:
            self.stats.handshake_seconds += time.monotonic() - started

    async def _download(self, requested_hash, timeout):
        inventory = b"\x01" + struct.pack("<I", MSG_WITNESS_BLOCK) + requested_hash
        self.stats.requests += 1
        await self._send("getdata", inventory)

        while True:
            command, payload = await read_message(self.reader, timeout)
            if command == "block":
                self.stats.block_bytes += len(payload)
                if len(payload) < 81:
                    raise LCCP2PError("Incomplete block")
                if sha256d(payload[:80]) != requested_hash:
                    raise LCCP2PError("Peer returned an unexpected block")
                return payload
            if command == "notfound":
                if payload != inventory:
                    raise LCCP2PError("Unexpected notfound inventory")
                raise LCCP2PError("Historical block not available from peer")
            if command == "ping":
                await self._send("pong", payload)

    async def request(self, *, host, port, block_hash, timeout):
        if not isinstance(block_hash, str) or len(block_hash) != 64:
            raise LCCP2PError("Invalid block hash")
        try:
            requested_hash = bytes.fromhex(block_hash)[::-1]
        except ValueError as exc:
            raise LCCP2PError("Invalid block hash") from exc
        if len(requested_hash) != 32:
            raise LCCP2PError("Invalid block hash")

        peer = (host, port)
        try:
            if (
                self.peer != peer or self.reader.at_eof()
                or self.writer.is_closing()
            ):
                await self.close()
                await self._connect(peer, timeout)
            started = time.monotonic()
            try:
                return await asyncio.wait_for(
                    self._download(requested_hash, timeout), timeout
                )
            finally:
                self.stats.request_seconds += time.monotonic() - started
        except (Exception, asyncio.CancelledError):
            # Partial reads and late replies cannot safely be reused.
            await self.close()
            raise


async def request_block_from_peer(
    *,
    host,
    block_hash,
    port=DEFAULT_PORT,
    timeout=20,
):
    """Request a complete witness block from an independent peer."""
    connection = _BlockConnection(P2PBlockStats())
    try:
        return await connection.request(
            host=host, port=port, block_hash=block_hash, timeout=timeout
        )
    finally:
        await connection.close()


class HiveBlockPeerPool:
    """Bounded connections for one experimental catchup batch."""

    def __init__(self, peers, *, concurrency=3):
        self._peers = tuple(peers)
        self.stats = P2PBlockStats()
        self._connections = [_BlockConnection(self.stats) for _ in range(concurrency)]
        self._available = asyncio.Queue()
        for index, connection in enumerate(self._connections):
            self._available.put_nowait((index % len(self._peers), connection))

    async def fetch(self, candidate_header, *, timeout=20):
        index, connection = await self._available.get()
        peers = self._peers[index:] + self._peers[:index]
        next_index = (index + 1) % len(self._peers)
        try:
            result = await asyncio.wait_for(
                fetch_verified_hive_block(
                    candidate_header=candidate_header,
                    peers=peers,
                    timeout=timeout,
                    _connection=connection,
                ),
                timeout=45,
            )
            next_index = self._peers.index(connection.peer)
            return result
        finally:
            self._available.put_nowait((next_index, connection))

    async def close(self):
        # The caller joins or cancels all requests before closing the pool.
        await asyncio.gather(*(connection.close() for connection in self._connections))


async def fetch_verified_hive_block(
    *,
    candidate_header,
    peers=None,
    timeout=20,
    _connection=None,
):
    """Download Hive block and verify structural commitments.

    A successful result is NOT full consensus validation.
    """
    if not isinstance(candidate_header, dict):
        raise LCCP2PError("Invalid candidate header")

    height = candidate_header.get("block_height")

    if type(height) is not int or height <= 0:
        raise LCCP2PError("Invalid candidate height")

    expected_hash = hash_header(candidate_header)
    if peers is None:
        from .lcc_p2p_discovery import discover_mainnet_peers
        peers = await discover_mainnet_peers()
        timeout = min(timeout, 10)

    errors = []
    request = (
        request_block_from_peer if _connection is None else _connection.request
    )

    for peer in peers:
        if isinstance(peer, str):
            host, port = peer, DEFAULT_PORT
        else:
            host, port = peer

        try:
            raw = await request(
                host=host,
                port=port,
                block_hash=expected_hash,
                timeout=timeout,
            )

            started = time.monotonic()
            try:
                structure = verify_hive_full_block_structure(
                    raw_block=raw,
                    candidate_header=candidate_header,
                )
            finally:
                if _connection is not None:
                    _connection.stats.structure_seconds += time.monotonic() - started

            if structure["candidate_header_hash"] != expected_hash:
                raise LCCP2PError("Block identity mismatch")

            return {
                "raw_block": raw,
                "peer": host,
                "structure": structure,
                "block_hash": expected_hash,
                "consensus_validated": False,
            }

        except (OSError, asyncio.TimeoutError, LCCP2PError,
                ValueError, EOFError, HiveBlockError, HiveProofError) as exc:
            if _connection is not None:
                await _connection.close()
            # DEBUG2: TimeoutError often has an empty str(exc).
            # Keep the failure type and port for actionable logs.
            detail = str(exc) or type(exc).__name__
            errors.append(f"{host}:{port}: {type(exc).__name__}: {detail}")

    raise LCCP2PError(
        "No peer supplied a valid requested block: "
        + "; ".join(errors)
    )

#!/usr/bin/env python3
"""Profile the experimental catchup against a copied historical header prefix."""

import argparse
import asyncio
from collections import Counter
from functools import wraps
import json
import logging
from pathlib import Path
import ssl
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, process_time
from types import MethodType, SimpleNamespace
from weakref import WeakKeyDictionary

from aiorpcx import connect_rs
import certifi
import psutil


def prepare_profile(source, destination, start, end, header_size):
    """Copy only the prefix and read the expected result for comparison."""
    with source.open("rb") as headers, destination.open("xb") as profile:
        remaining = header_size * start
        while remaining:
            chunk = headers.read(min(remaining, 4 * 1024 * 1024))
            if not chunk:
                raise ValueError("Source header history ends before the start height")
            profile.write(chunk)
            remaining -= len(chunk)
        expected = headers.read(header_size * (end - start + 1))
        if len(expected) != header_size * (end - start + 1):
            raise ValueError("Source header history ends before the target height")
        return expected


class Timings:
    def __init__(self):
        self.calls = Counter()
        self.seconds = Counter()

    def wrap(self, function, key):
        if asyncio.iscoroutinefunction(function):
            @wraps(function)
            async def measured(*args, **kwargs):
                started = perf_counter()
                try:
                    return await function(*args, **kwargs)
                finally:
                    self.calls[key] += 1
                    self.seconds[key] += perf_counter() - started
        else:
            @wraps(function)
            def measured(*args, **kwargs):
                started = perf_counter()
                try:
                    return function(*args, **kwargs)
                finally:
                    self.calls[key] += 1
                    self.seconds[key] += perf_counter() - started
        return measured

    def instrument(self, obj, name, key):
        setattr(obj, name, self.wrap(getattr(obj, name), key))


def instrument_p2p(p2p, peer, timings):
    original_open = asyncio.open_connection
    original_read = p2p.read_message
    original_pack = p2p.pack_message
    handshake_started = WeakKeyDictionary()

    async def open_connection(host, port, *args, **kwargs):
        if (host, port) != peer:
            return await original_open(host, port, *args, **kwargs)
        reader, writer = await timings.wrap(original_open, "p2p_tcp")(
            host, port, *args, **kwargs
        )
        timings.calls["p2p_connected"] += 1
        handshake_started[reader] = perf_counter()
        return reader, writer

    async def read_message(reader, timeout):
        command, payload = await original_read(reader, timeout)
        if command == "verack" and reader in handshake_started:
            timings.calls["p2p_handshake"] += 1
            timings.seconds["p2p_handshake"] += perf_counter() - handshake_started.pop(reader)
        return command, payload

    def pack_message(command, payload=b""):
        if command == "getdata":
            timings.calls["p2p_getdata"] += 1
        return original_pack(command, payload)

    asyncio.open_connection = open_connection
    p2p.read_message = read_message
    p2p.pack_message = pack_message


async def run(args):
    import os

    sys.path.insert(0, str(args.checkout.resolve()))
    from electrum import blockchain, lcc_bct_proof, lcc_hive_consensus, lcc_hive_history
    from electrum import lcc_p2p_blocks
    from electrum.interface import Interface
    from electrum.lcc_experimental_catchup import run_experimental_catchup

    flags = ("WALLET_SYNC", "HIVE_SPV", "HIVE_PREFETCH",
             "HIVE11_CONTINUATION", "MINOTAURX_CONTINUATION")
    for flag in flags:
        key = f"ELECTRUM_LCC_EXPERIMENTAL_{flag}"
        if args.wallet_preview:
            os.environ.pop(key, None)
        else:
            os.environ[key] = "1"
    if not args.wallet_preview:
        os.environ["ELECTRUM_LCC_EXPERIMENTAL_HIVE_PREFETCH_PEERS"] = args.peer
    os.environ.pop("LCC_P2P_BOOTSTRAP", None)
    host, port = args.peer.rsplit(":", 1)
    peer = (host, int(port))
    timings = Timings()
    instrument_p2p(lcc_p2p_blocks, peer, timings)
    for obj, name, key in (
        (blockchain.Blockchain, "read_header", "header_read"),
        (blockchain.Blockchain, "save_header", "header_save"),
        (blockchain.Blockchain, "can_connect", "can_connect"),
        (lcc_hive_history, "fetch_bct_inclusion_evidence", "bct_evidence"),
        (lcc_hive_history, "validate_mainnet_bct", "bct_eligibility"),
        (lcc_bct_proof, "verify_bct_inclusion", "bct_merkle"),
        (lcc_hive_consensus, "verify_hive_crypto_components", "hive_crypto"),
        (lcc_hive_history, "verify_mainnet_hive_activation_and_difficulty", "hive_difficulty"),
        (lcc_p2p_blocks, "verify_hive_full_block_structure", "p2p_structure"),
    ):
        timings.instrument(obj, name, key)
    if hasattr(lcc_bct_proof, "_fetch_electrumx_proof"):
        timings.instrument(lcc_bct_proof, "_fetch_electrumx_proof", "bct_rpc_pairs")

    prefix = "wallet-hive-benchmark-" if args.wallet_preview else "beta2-hive-experimental-"
    with TemporaryDirectory(prefix=prefix, dir=args.work_dir) as directory:
        profile = Path(directory)
        path = profile / "blockchain_headers"
        expected = prepare_profile(args.headers, path, args.start, args.end, blockchain.HEADER_SIZE)
        manager = blockchain.BlockchainManager(headers_dir=profile)
        chain = manager.get_best_chain()
        if chain.height() != args.start - 1:
            raise RuntimeError("The copied header prefix failed the startup checks")
        network = SimpleNamespace(
            blockchain=lambda: chain, bhi_lock=asyncio.Lock(),
            config=SimpleNamespace(
                LCC_EXPERIMENTAL_HIVE_SYNC=args.wallet_preview,
                NETWORK_PROXY_ENABLED=False,
            ),
        )
        interface = SimpleNamespace(
            blockchain=chain, network=network, logger=logging.getLogger("catchup"),
            is_main_server=lambda: True,
        )
        interface.lcc_collect_hive_candidate = MethodType(Interface.lcc_collect_hive_candidate, interface)

        host, port = args.electrumx.rsplit(":", 1)
        ssl_context = ssl.create_default_context(cafile=args.ca_file or certifi.where())
        async with connect_rs(host, int(port), ssl=ssl_context) as session:
            await session.send_request("server.version", ["Electrum-LCC catchup benchmark", "1.4"])

            async def send_request(method, params, *, timeout=30):
                return await asyncio.wait_for(session.send_request(method, params), timeout)

            interface.session = SimpleNamespace(
                send_request=timings.wrap(send_request, "electrumx")
            )
            process = psutil.Process()
            cpu_start, start = process_time(), perf_counter()
            rss_start = rss_peak = process.memory_info().rss
            accepted = Counter()
            catchup_options = {"wallet_peers": (peer,)} if args.wallet_preview else {}
            while chain.height() < args.end:
                old_height = chain.height()
                result = await run_experimental_catchup(
                    interface, start_height=old_height + 1,
                    max_headers=min(96, args.end - old_height),
                    **catchup_options,
                )
                if chain.height() == old_height:
                    raise RuntimeError(f"Catchup stopped at {old_height}")
                accepted.update({kind: result[kind] for kind in ("pow", "hive")})
                rss_peak = max(rss_peak, process.memory_info().rss)
            elapsed, cpu = perf_counter() - start, process_time() - cpu_start

        with path.open("rb") as saved:
            saved.seek(blockchain.HEADER_SIZE * args.start)
            if saved.read() != expected:
                raise RuntimeError("Accepted headers differ from the historical source")
        reopened = blockchain.BlockchainManager(headers_dir=profile).get_best_chain()
        if reopened.height() != args.end or reopened.get_hash(args.end) != chain.get_hash(args.end):
            raise RuntimeError("Reopened header file has a different tip")

        cache = getattr(interface, "_lcc_bct_inclusion_cache", None)
        print(json.dumps({
            "start": args.start, "end": args.end, "accepted": dict(accepted),
            "wallet_preview": args.wallet_preview,
            "seconds": elapsed, "cpu_seconds": cpu,
            "rss_start_bytes": rss_start, "rss_sampled_peak_bytes": rss_peak,
            "headers_per_second": accepted.total() / elapsed,
            "hive_per_second": accepted["hive"] / elapsed,
            "getdata_per_second": timings.calls["p2p_getdata"] / elapsed,
            "bct_cache_hits": cache.hits if cache else 0,
            "calls": timings.calls, "phase_seconds": timings.seconds,
        }, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--headers", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--start", type=int, required=True)
    parser.add_argument("--end", type=int, required=True)
    parser.add_argument("--electrumx", required=True, help="TLS host:port")
    parser.add_argument("--peer", required=True, help="Litecoin Cash P2P IPv4:port")
    parser.add_argument("--wallet-preview", action="store_true", help="Benchmark the regular-profile Hive route")
    parser.add_argument("--ca-file", help="CA bundle for the ElectrumX TLS certificate")
    args = parser.parse_args()
    if not 0 < args.start <= args.end:
        parser.error("require 0 < start <= end")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()

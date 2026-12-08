"""Authenticated mainnet header history for the fast-sync preview."""

import asyncio
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import aiohttp

from . import util
from .blockchain import HEADER_SIZE, hash_raw_header


HEIGHT = 4_595_000
TIP = "cce510bb7a3e01098b566776b27e436d04807aef64d4ebc6c8ec9106a53730dc"
HEADERS_SHA256 = "d7d63d7f023bfa4a7382dbbc40588d25532b4a20109980eee2fb9800c9690d8b"
ZIP_SIZE = 336_380_437
ZIP_SHA256 = "f5e6253541a4a7e5dd4667211ddb794766315ae32bda93505b952ec89714cc90"
URL = ("https://github.com/internauta1/litecoincash-electrum-wallet/releases/download/"
       "v4.8.3-beta.3-hive-preview.3/electrum-lcc-mainnet-headers-4595000.zip")
CHUNK = 1024 * 1024


async def install(network):
    chain = network.bc_mgr.get_best_chain()
    destination = chain.path()
    if chain.height() >= 0 or destination.stat().st_size:
        return

    def progress(percent):
        if percent != network.lcc_snapshot_progress:
            network.lcc_snapshot_progress = percent
            util.trigger_callback('network_updated')

    progress(0)
    try:
        with TemporaryDirectory(prefix="lcc-headers-", dir=destination.parent) as tmp:
            archive = Path(tmp) / "snapshot.zip"
            staged = Path(tmp) / "blockchain_headers"
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)
            async with util.make_aiohttp_session(network.proxy, timeout=timeout) as session:
                async with session.get(URL, auto_decompress=False) as response:
                    response.raise_for_status()
                    digest = hashlib.sha256()
                    received = 0
                    with archive.open('xb') as f:
                        async for chunk in response.content.iter_chunked(CHUNK):
                            received += len(chunk)
                            if received > ZIP_SIZE:
                                raise ValueError("Oversized LCC snapshot")
                            digest.update(chunk)
                            f.write(chunk)
                            progress(100 * received // ZIP_SIZE)
                    if received != ZIP_SIZE or digest.hexdigest() != ZIP_SHA256:
                        raise ValueError("Invalid LCC snapshot archive")

            expected_size = (HEIGHT + 1) * HEADER_SIZE
            with ZipFile(archive) as z:
                if z.namelist() != ['blockchain_headers'] or z.infolist()[0].file_size != expected_size:
                    raise ValueError("Unexpected LCC snapshot contents")
                digest = hashlib.sha256()
                with z.open('blockchain_headers') as src, staged.open('xb') as dst:
                    while chunk := src.read(CHUNK):
                        digest.update(chunk)
                        dst.write(chunk)
                        await asyncio.sleep(0)
                    dst.flush()
                    os.fsync(dst.fileno())
            if staged.stat().st_size != expected_size or digest.hexdigest() != HEADERS_SHA256:
                raise ValueError("Invalid LCC header history")
            with staged.open('rb') as f:
                f.seek(-HEADER_SIZE, os.SEEK_END)
                if hash_raw_header(f.read(HEADER_SIZE)) != TIP:
                    raise ValueError("Incorrect LCC snapshot tip")
            with chain.lock:
                if chain.height() == -1 and destination.stat().st_size == 0:
                    os.replace(staged, destination)
                    chain.update_size()
                    network.logger.info("Installed LCC mainnet snapshot at height %d", HEIGHT)
    finally:
        progress(None)

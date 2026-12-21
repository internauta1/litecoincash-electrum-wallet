import asyncio
import hashlib
import io
import logging
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from aiohttp import web
from aiohttp.test_utils import TestServer

from electrum import lcc_header_snapshot as snapshot
from electrum.blockchain import BlockchainManager, hash_raw_header


class HeaderSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.network = SimpleNamespace(bc_mgr=BlockchainManager(headers_dir=self.root), proxy=None,
                                       logger=logging.getLogger(__name__), lcc_snapshot_progress=None)
        self.chain = self.network.bc_mgr.get_best_chain()
        self.raw = bytes(range(80))
        with io.BytesIO() as data:
            with ZipFile(data, 'w') as archive:
                archive.writestr('blockchain_headers', self.raw)
            self.body = data.getvalue()
        self.calls = 0

        async def serve(request):
            self.calls += 1
            return web.Response(body=self.body)

        app = web.Application()
        app.router.add_get('/headers', serve)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        stack.enter_context(patch.multiple(snapshot, HEIGHT=0, TIP=hash_raw_header(self.raw),
            ZIP_SIZE=len(self.body), ZIP_SHA256=hashlib.sha256(self.body).hexdigest(),
            HEADERS_SHA256=hashlib.sha256(self.raw).hexdigest(), URL=str(server.make_url('/headers'))))
        stack.enter_context(patch.object(snapshot.util, 'trigger_callback'))

    async def test_install_and_reopen(self):
        await snapshot.install(self.network)
        self.assertEqual(self.chain.height(), 0)
        self.assertEqual(self.chain.path().read_bytes(), self.raw)
        await snapshot.install(self.network)
        self.assertEqual(self.calls, 1)

    async def test_corruption_and_retry(self):
        original = self.body
        self.body = b'?' + original[1:]
        with self.assertRaises(ValueError):
            await snapshot.install(self.network)
        self.assertEqual(self.chain.path().stat().st_size, 0)
        self.body = original
        await snapshot.install(self.network)
        self.assertEqual(self.chain.path().read_bytes(), self.raw)

    async def test_wrong_tip_or_digest(self):
        for field in ('TIP', 'HEADERS_SHA256'):
            with self.subTest(field=field), patch.object(snapshot, field, '00' * 32):
                with self.assertRaises(ValueError):
                    await snapshot.install(self.network)
                self.assertEqual(self.chain.path().stat().st_size, 0)

    async def test_interruption_preserves_empty_profile(self):
        with patch.object(snapshot.asyncio, 'sleep', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await snapshot.install(self.network)
        self.assertFalse(list(self.root.glob('lcc-headers-*')))
        self.assertEqual(self.chain.path().stat().st_size, 0)

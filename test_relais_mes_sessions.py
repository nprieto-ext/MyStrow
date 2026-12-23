"""Relais MyStrow Light : un compte ne lit que SES sessions."""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import pathlib
import tempfile
import time
import unittest

try:
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:                       # aiohttp : côté serveur seulement
    TestClient = None

SECRET = "secret-de-test"


def ticket(uid, exp=3600, secret=SECRET):
    corps = base64.urlsafe_b64encode(json.dumps(
        {"uid": uid, "cap": 50, "exp": time.time() + exp}).encode()).decode()
    return corps + "." + hmac.new(secret.encode(), corps.encode(), hashlib.sha256).hexdigest()


@unittest.skipIf(TestClient is None, "aiohttp absent")
class MesSessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        f = pathlib.Path(self.tmp.name) / "s.jsonl"
        f.write_text("\n".join(json.dumps(x) for x in (
            {"uid": "a", "debut": 1000, "pic": 12}, {"uid": "a", "debut": 1100, "pic": 47},
            {"uid": "a", "debut": 1200, "pic": 0}, {"uid": "a", "debut": 9000, "pic": 99},
            {"uid": "b", "debut": 1000, "pic": 300})), encoding="utf-8")
        p = pathlib.Path(__file__).with_name("crowd") / "relay_server.py"
        spec = importlib.util.spec_from_file_location("relais_test", p)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.m.TICKET_SECRET, self.m.FICHIER_STATS = SECRET, f
        self.c = TestClient(TestServer(self.m.make_app()))
        await self.c.start_server()

    async def asyncTearDown(self):
        await self.c.close()
        self.tmp.cleanup()

    async def lit(self, t):
        return await self.c.get("/mes-sessions?debut=900&fin=2000", headers={"X-Ticket": t})

    async def test_seulement_les_siennes(self):
        r = await self.lit(ticket("a"))
        self.assertEqual(await r.json(), {"sessions": 2, "pic": 47})

    async def test_refus(self):
        for t in ("", "n.importe", ticket("a", exp=-5), ticket("a", secret="autre")):
            self.assertEqual((await self.lit(t)).status, 403)


if __name__ == "__main__":
    unittest.main()

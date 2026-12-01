import ast
import io
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# Load only the two handlers; never initialize the bot or database.
tree = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8"))
nodes = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
         and n.name in {"luban_balance", "luban_status"}]
ns = {"os": os}
exec(compile(ast.Module(body=nodes, type_ignores=[]), "main.py", "exec"), ns)

class LubanTests(unittest.IsolatedAsyncioTestCase):
    async def check(self, payload=b'{"code":0,"balance":"12.400"}', user=1,
                    chat="private", key="dummy", command="luban_status", error=None):
        msg = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=user),
                                 effective_chat=SimpleNamespace(type=chat),
                                 effective_message=msg)
        with patch.dict(os.environ, {"ADMIN_TELEGRAM_ID":"1","LUBAN_API_KEY":key}), \
             patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(payload)
            opener.return_value.open.side_effect = error
            await ns[command](update, None)
            return msg.reply_text, opener

    async def test_status(self):
        reply, opener = await self.check()
        value = reply.call_args.args[0]
        self.assertIn("Xác thực: OK", value)
        self.assertEqual(len(value.splitlines()), 4)
        self.assertNotIn("dummy", value)
        opener.assert_called_once()

    async def test_balance(self):
        reply, _ = await self.check(command="luban_balance")
        self.assertIn("12.400", reply.call_args.args[0])

    async def test_denied(self):
        reply, opener = await self.check(user=2)
        self.assertIn("không có quyền", reply.call_args.args[0])
        opener.assert_not_called()

    async def test_group(self):
        reply, opener = await self.check(chat="group")
        reply.assert_not_called()
        opener.assert_not_called()

    async def test_missing_key(self):
        reply, opener = await self.check(key="")
        self.assertIn("Chưa cấu hình", reply.call_args.args[0])
        opener.assert_not_called()

    async def test_rejected(self):
        reply, _ = await self.check(payload=b'{"code":400}')
        self.assertIn("từ chối", reply.call_args.args[0])

    async def test_bad_json(self):
        reply, _ = await self.check(payload=b'not json')
        self.assertIn("Không thể", reply.call_args.args[0])

    async def test_timeout(self):
        reply, _ = await self.check(error=TimeoutError("dummy"))
        self.assertIn("Không thể", reply.call_args.args[0])
        self.assertNotIn("dummy", reply.call_args.args[0])

    async def test_nonfinite(self):
        reply, _ = await self.check(payload=b'{"code":0,"balance":"NaN"}')
        self.assertIn("Không thể", reply.call_args.args[0])

if __name__ == "__main__":
    unittest.main()

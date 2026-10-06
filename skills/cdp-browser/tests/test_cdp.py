"""cdp.py 단위 테스트. 브라우저 없이 돈다: python -m unittest discover -s <skill>/tests -q"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import cdp  # noqa: E402


class ArgParsing(unittest.TestCase):
    def test_port_and_unquoted_profile(self):
        cmd = r'"C:\B\brave.exe" --remote-debugging-port=9223 --user-data-dir=C:\Users\x\cdp\p1 --new-window about:blank'
        self.assertEqual(cdp.PORT_ARG_RE.search(cmd).group(1), "9223")
        m = cdp.UDD_ARG_RE.search(cmd)
        self.assertEqual(m.group(1) or m.group(2), r"C:\Users\x\cdp\p1")

    def test_quoted_profile_with_space(self):
        cmd = '"/opt/chrome" --user-data-dir="/home/a b/prof" --remote-debugging-port=0'
        m = cdp.UDD_ARG_RE.search(cmd)
        self.assertEqual(m.group(1) or m.group(2), "/home/a b/prof")

    def test_profile_name_rule(self):
        for ok in ("shop-admin", "p9222", "erp.test_2"):
            self.assertTrue(cdp.PROFILE_RE.match(ok), ok)
        for bad in ("", "-x", "한글", "a b", "../x", "a" * 65):
            self.assertIsNone(cdp.PROFILE_RE.match(bad), bad)


class Paths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"CDP_BROWSER_HOME": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_profile_label(self):
        inside = cdp.profiles_root() / "shop"
        self.assertEqual(cdp.profile_label(str(inside)), "shop")
        outside = str(Path(self.tmp.name) / "elsewhere")
        self.assertEqual(cdp.profile_label(outside), outside)
        self.assertEqual(cdp.profile_label(None), "(알 수 없음)")

    def test_active_port_file(self):
        prof = Path(self.tmp.name) / "p0"
        prof.mkdir()
        self.assertIsNone(cdp._active_port(str(prof)))
        (prof / "DevToolsActivePort").write_text("51234\n/devtools/browser/abc\n", encoding="utf-8")
        self.assertEqual(cdp._active_port(str(prof)), 51234)

    def test_find_browser_explicit_path(self):
        exe = Path(self.tmp.name) / "mybrowser.exe"
        exe.write_bytes(b"")
        self.assertEqual(cdp.find_browser(str(exe)), ("mybrowser", str(exe)))
        with self.assertRaises(cdp.Refused):
            cdp.find_browser(str(Path(self.tmp.name) / "none.exe"))

    def test_launch_rejects_bad_profile_name(self):
        with mock.patch.object(cdp, "discover", return_value=[]), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cdp.main(["launch", "--profile", "한글 이름"]), cdp.EXIT_REFUSED)

    def test_launch_refuses_busy_port(self):
        owner = {"port": 9222, "profile": "other", "alive": True, "user_data_dir": "x", "pid": 1}
        err = io.StringIO()
        with mock.patch.object(cdp, "discover", return_value=[owner]), contextlib.redirect_stderr(err):
            self.assertEqual(cdp.main(["launch", "--port", "9222", "--profile", "mine"]), cdp.EXIT_REFUSED)
        self.assertIn("other", err.getvalue())

    def test_launch_reuses_running_profile(self):
        udd = str(cdp.profiles_root() / "shop")
        same = {"port": 9230, "profile": "shop", "alive": True, "user_data_dir": udd, "pid": 7,
                "browser": "Chrome/1", "tabs": 1, "ws": "ws://x"}
        out = io.StringIO()
        with mock.patch.object(cdp, "discover", return_value=[same]), \
                mock.patch.object(cdp, "_spawn_detached") as spawn, contextlib.redirect_stdout(out):
            self.assertEqual(cdp.main(["launch", "--profile", "shop", "--json"]), cdp.EXIT_OK)
        spawn.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())["status"], "already-running")


class PortCheck(unittest.TestCase):
    def test_listening_port_is_in_use(self):
        with socket.socket() as s:
            s.bind((cdp.HOST, 0))
            s.listen()
            self.assertTrue(cdp.port_in_use(s.getsockname()[1]))

    def test_free_port_is_not_in_use(self):
        with socket.socket() as s:
            s.bind((cdp.HOST, 0))
            port = s.getsockname()[1]
        self.assertFalse(cdp.port_in_use(port))


def _fake_ws_server(reply_for):
    """연결 하나를 받아 핸드셰이크 → 마스크된 요청 프레임 하나 읽기 → reply_for(msg) 프레임들을 보낸다."""
    srv = socket.socket()
    srv.bind((cdp.HOST, 0))
    srv.listen(1)
    received = {}

    def run():
        conn, _ = srv.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Accept: x\r\n\r\n")
            b1, b2 = conn.recv(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", conn.recv(2))[0]
            mask = conn.recv(4)
            body = b""
            while len(body) < n:
                body += conn.recv(n - len(body))
            msg = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(body)))
            received["msg"], received["masked"] = msg, bool(b2 & 0x80)
            for frame in reply_for(msg):
                conn.sendall(frame)
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return f"ws://{cdp.HOST}:{srv.getsockname()[1]}/devtools/browser/test", received


def _frame(payload: bytes, opcode: int = 0x1, fin: bool = True) -> bytes:
    head = bytes([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        return head + bytes([n]) + payload
    return head + bytes([126]) + struct.pack(">H", n) + payload


class WebSocketClient(unittest.TestCase):
    def test_call_returns_matching_result(self):
        def reply(msg):
            yield _frame(json.dumps({"method": "Some.event", "params": {}}).encode())
            yield _frame(json.dumps({"id": msg["id"], "result": {"product": "X" * 300}}).encode())
        url, got = _fake_ws_server(reply)
        result = cdp.ws_call(url, "Browser.getVersion", {"a": 1})
        self.assertEqual(result["product"], "X" * 300)
        self.assertEqual(got["msg"], {"id": 1, "method": "Browser.getVersion", "params": {"a": 1}})
        self.assertTrue(got["masked"])

    def test_fragmented_message(self):
        def reply(msg):
            body = json.dumps({"id": 1, "result": {"ok": True}}).encode()
            yield _frame(body[:10], opcode=0x1, fin=False)
            yield _frame(body[10:], opcode=0x0, fin=True)
        url, _ = _fake_ws_server(reply)
        self.assertEqual(cdp.ws_call(url, "X.y"), {"ok": True})

    def test_close_before_reply_returns_none(self):
        url, _ = _fake_ws_server(lambda msg: iter([_frame(b"", opcode=0x8)]))
        self.assertIsNone(cdp.ws_call(url, "Browser.close"))

    def test_error_reply_raises(self):
        def reply(msg):
            yield _frame(json.dumps({"id": 1, "error": {"code": -32601, "message": "not found"}}).encode())
        url, _ = _fake_ws_server(reply)
        with self.assertRaises(RuntimeError):
            cdp.ws_call(url, "No.such")


if __name__ == "__main__":
    unittest.main()

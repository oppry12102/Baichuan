#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP 客户端中途断开不得刷服务端 traceback（司衡 a94c 20270101 低噪声修复）。

背景：2027-01-01 16:27/16:30/16:47 多次 /status 客户端（研究容器短超时）先断开，
socketserver 默认 handle_error 每次打一整段 traceback 进 journal，污染日志且遮蔽真错误。

验证（全部隔离、零 state/账本读写）：
  1. 正常 GET 仍 200 且响应体完整（QuietThreadingHTTPServer + Handler）；
  2. QuietThreadingHTTPServer.handle_error 对 ConnectionReset/BrokenPipe/ConnectionAborted/Timeout 静默；
  3. 正控制：普通 ThreadingHTTPServer.handle_error 对同一异常仍打印 traceback（证明噪声真实存在）；
  4. 正控制：真实服务端异常（RuntimeError 等）Quiet 仍打印 traceback（不吞真问题）；
  5. Handler._json/_write_bytes 在 wfile 抛 BrokenPipe/ConnectionReset 时不抛异常、不打印。
"""
import contextlib
import io
import json
import socket
import sys
import threading
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + '/src')
import server as S  # noqa: E402


class PlainHandler(S.Handler):
    def do_GET(self):
        self._json({"ok": True, "path": self.path})


class FakeSock:
    def __init__(self, exc):
        self.exc = exc
        self.sent = 0

    def sendall(self, b):
        if self.sent:
            raise self.exc("boom")
        self.sent += len(b)

    def close(self):
        pass


def handle_error_stderr(srv, exc):
    err = io.StringIO()
    req = FakeSock(exc)
    with contextlib.redirect_stderr(err):
        orig = sys.exc_info
        try:
            raise exc("simulated client gone")
        except exc:
            srv.handle_error(req, ("127.0.0.1", 1))
    return err.getvalue()


def run():
    out = {}
    # 1. 正常请求可用
    srv = S.QuietThreadingHTTPServer(("127.0.0.1", 0), PlainHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    port = srv.server_address[1]
    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    c.sendall(b"GET /ping HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
    data = b""
    while True:
        b = c.recv(65536)
        if not b:
            break
        data += b
    c.close()
    srv.shutdown(); srv.server_close()
    head, _, body = data.partition(b"\r\n\r\n")
    out["normal_ok"] = (b" 200 " in head.split(b"\r\n")[0]
                        and json.loads(body.decode()) == {"ok": True, "path": "/ping"})

    # 2. Quiet server 对客户端断开类异常静默
    q = S.QuietThreadingHTTPServer(("127.0.0.1", 0), PlainHandler)
    quiet = {}
    for exc in (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError):
        quiet[exc.__name__] = len(handle_error_stderr(q, exc))
    q.server_close()
    out["client_gone_stderr_lens"] = quiet
    out["client_gone_silent"] = all(v == 0 for v in quiet.values())

    # 3. 旧 ThreadingHTTPServer 同异常会打 traceback（噪声真实）
    p = S.ThreadingHTTPServer(("127.0.0.1", 0), PlainHandler)
    old_noise = handle_error_stderr(p, ConnectionResetError)
    p.server_close()
    out["old_noise_reproduced"] = ("Traceback" in old_noise and "ConnectionResetError" in old_noise)
    out["old_stderr_len"] = len(old_noise)

    # 4. 正控制：真实服务端异常仍打印
    real_noise = handle_error_stderr(S.QuietThreadingHTTPServer(("127.0.0.1", 0), PlainHandler),
                                     RuntimeError)
    out["real_error_reported"] = ("Traceback" in real_noise and "RuntimeError" in real_noise)

    # 5. Handler 写路径对断开不抛异常
    class WFile:
        def __init__(self, exc):
            self.exc = exc
            self.n = 0

        def write(self, b):
            self.n += 1
            raise self.exc("gone")

    h = S.Handler.__new__(S.Handler)
    write_ok = True
    for exc in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        h.wfile = WFile(exc)
        try:
            h._write_bytes(b"abc")
        except Exception:
            write_ok = False
    out["handler_write_suppressed"] = write_ok

    ok = (out["normal_ok"] and out["client_gone_silent"] and out["old_noise_reproduced"]
          and out["real_error_reported"] and out["handler_write_suppressed"])
    return {"ok": bool(ok), "case": "http_conn_reset", "result": out}


if __name__ == "__main__":
    r = run()
    print(json.dumps(r, ensure_ascii=False, indent=1))
    sys.exit(0 if r["ok"] else 1)

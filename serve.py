#!/usr/bin/env python3
"""docs/ のページを手元で見るための小さなサーバー。

使い方:  python3 serve.py
         → 表示されたアドレスを開く(スマホは同じWi-Fiにつないで「スマホ用」のアドレス)

python3 -m http.server と違い、ブラウザに「保存せず毎回読み直して」と伝えるので、
collect.py を実行し直したあと、ページを開き直すだけで最新の内容が出ます。
"""
import functools
import http.server
import socket
from pathlib import Path

PORT = 8080  # 8000 番は、前の python3 -m http.server のページがスマホ側に残っているので別の番号にした
DOCS = Path(__file__).resolve().parent / "docs"


class NoCache(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Expires", "0")
        super().end_headers()


def lan_ip():
    """同じWi-Fiのスマホから開くときの、このMacのアドレス。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 80))  # 実際には送信しない。どの回線を使うかを調べるだけ
            return s.getsockname()[0]
    except OSError:
        return "localhost"


if __name__ == "__main__":
    handler = functools.partial(NoCache, directory=str(DOCS))
    with http.server.ThreadingHTTPServer(("", PORT), handler) as httpd:
        print(f"このMacで見る:  http://localhost:{PORT}")
        print(f"スマホで見る:   http://{lan_ip()}:{PORT}  (同じWi-Fiにつないで開く)")
        print("止めるときは Ctrl+C")
        httpd.serve_forever()

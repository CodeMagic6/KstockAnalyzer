"""启动看盘服务：python -m kstock.web [--port 8848] [--open]"""

from __future__ import annotations

import argparse
import threading
import webbrowser

import uvicorn

from .app import VERSION, create_app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kstock.web", description="KStock 看盘服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8848)
    parser.add_argument("--config", help="自定义 YAML 配置路径")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument("--log-level", default="info", help="uvicorn 日志级别")
    args = parser.parse_args(argv)

    url = f"http://{args.host}:{args.port}/"
    print(f"KStock 看盘服务 v{VERSION} -> {url}")
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    uvicorn.run(create_app(args.config), host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

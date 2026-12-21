"""看盘 Web 层：FastAPI 接口 + 静态前端。"""

from .app import VERSION, create_app

__all__ = ["VERSION", "create_app"]

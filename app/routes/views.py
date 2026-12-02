"""
页面路由

前端为 frontend/ 下的 Vite + React + TypeScript 工程，构建产物输出到 app/web/
（已被 .gitignore 忽略，由开发者在源码运行前或 CI/发版流程中通过 `npm run build` 生成），
由 Flask 直接托管。
"""
from pathlib import Path

from flask import Blueprint, Response, current_app, send_from_directory

bp = Blueprint("views", __name__)


@bp.route("/")
def index():
    """主面板页面（app/web/index.html）"""
    web_dir = Path(current_app.static_folder or "")
    if not (web_dir / "index.html").is_file():
        return Response(
            "前端静态产物尚未构建（缺少 app/web/index.html）。\n"
            "请先在项目根目录执行：cd frontend && npm ci && npm run build\n"
            "或在开发模式下启动前端：cd frontend && npm run dev\n",
            status=503,
            mimetype="text/plain; charset=utf-8",
        )
    return send_from_directory(current_app.static_folder, "index.html")

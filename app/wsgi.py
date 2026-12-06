"""本地开发 / 容器启动入口：python -m app.wsgi 或 gunicorn app.wsgi:app。"""

from app import app

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)

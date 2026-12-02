"""本地开发入口：python run.py （容器内由 gunicorn 使用 app.wsgi:app）。"""
from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=__import__("os").environ.get("PORT", "8000"), debug=False)

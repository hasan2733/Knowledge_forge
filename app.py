"""ASGI entry point: ``gunicorn -c gunicorn.conf.py app:app`` in production, ``python app.py`` locally."""
from knowledge_forge.config import get_settings
from knowledge_forge.web import create_app

app = create_app()

if __name__ == "__main__":
    import uvicorn

    settings = get_settings()
    uvicorn.run("app:app", host=settings.host, port=settings.port, reload=settings.debug)

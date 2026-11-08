"""Web service layer: FastAPI surface over the SviorApp facade."""
from .server import create_server, serve

__all__ = ["create_server", "serve"]

"""Servidor de producción (waitress): UN proceso con varios hilos (el programador
y el estado del ciclo viven en memoria)."""

import logging
import os

from waitress import serve

from app import create_app

if __name__ == "__main__":
    app = create_app()
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8051"))
    logging.getLogger("ae").info("Sirviendo en http://%s:%s", host, port)
    serve(app, host=host, port=port, threads=int(os.getenv("HILOS_WEB", "16")),
          ident="act-estados-agendamiento", clear_untrusted_proxy_headers=True)

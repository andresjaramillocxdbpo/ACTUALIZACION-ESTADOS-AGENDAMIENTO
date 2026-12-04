import os

from app import create_app

if __name__ == "__main__":
    # Sin recarga automática por defecto: recargar reinicia el proceso y MATA el ciclo en curso.
    recargar = os.getenv("RELOAD") == "1"
    if recargar:
        os.environ["APP_RELOADER"] = "1"
    create_app().run(debug=recargar, use_reloader=recargar, host=os.getenv("HOST", "127.0.0.1"),
                     port=int(os.getenv("PORT", "8051")), threaded=True)
else:
    app = create_app()

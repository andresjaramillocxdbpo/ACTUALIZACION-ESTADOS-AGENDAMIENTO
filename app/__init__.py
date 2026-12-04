import logging
import os
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv
from flask import Flask, redirect, url_for

load_dotenv()

from .config import Config  # noqa: E402  (después de cargar .env)


def _configurar_logs(log_dir):
    raiz = logging.getLogger()
    if getattr(raiz, "_crm_configurado", False):
        return
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    raiz.setLevel(logging.INFO)
    consola = logging.StreamHandler()
    consola.setFormatter(fmt)
    raiz.addHandler(consola)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        archivo = RotatingFileHandler(log_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        archivo.setFormatter(fmt)
        raiz.addHandler(archivo)
    except OSError as e:
        raiz.warning("No se pudo abrir el archivo de log: %s", e)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    raiz._crm_configurado = True


def create_app(config_class=Config, iniciar_programador: bool | None = None):
    app = Flask(__name__)
    app.config.from_object(config_class)
    app.config["INSTANCE_DIR"].mkdir(parents=True, exist_ok=True)
    _configurar_logs(app.config["LOG_DIR"])

    from . import auth, crypto, db, schema, services
    db.init(config_class.conexiones())
    crypto.init(config_class.llave_cifrado())
    schema.crear_tablas()

    if iniciar_programador is None:
        en_reloader = os.getenv("APP_RELOADER") == "1"
        iniciar_programador = app.config["SCHEDULER_ENABLED"] and (
            not en_reloader or os.getenv("WERKZEUG_RUN_MAIN") == "true")
    services.init(app, iniciar_programador=iniciar_programador)

    auth.init_app(app)
    from .views import consultas, correos, panel, programacion, reglas, reporte, resultados, usuarios, ventas
    for bp in (panel.bp, programacion.bp, consultas.bp, reglas.bp, resultados.bp, ventas.bp, reporte.bp,
               usuarios.bp, correos.bp):
        app.register_blueprint(bp)

    @app.context_processor
    def _estado_global():
        return {"ciclo_corriendo": services.runner.corriendo, "servicio": services.runner.servicio,
                "base_crm": db.nombre_base("crm")}

    @app.route("/")
    def index():
        return redirect(url_for("panel.index"))

    @app.get("/salud")
    def salud():
        try:
            db.one("SELECT 1 x")
            base = "ok"
        except Exception as e:  # noqa: BLE001
            base = f"error: {e}"
        return {"app": "ok", "base": base, "programador": services.programador.is_alive(),
                "ciclo_corriendo": services.runner.corriendo,
                "moduloagenda": services.runner.servicio.get("estado") or "desconocido"}, (200 if base == "ok" else 503)

    return app

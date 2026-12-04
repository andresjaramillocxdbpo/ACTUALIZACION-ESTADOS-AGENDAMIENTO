import json
import os
from datetime import timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
INSTANCE_DIR = BASE_DIR / "instance"


def _config_file() -> Path:
    """config.json con las conexiones: CONFIG_FILE (env) o instance/config.json."""
    return Path(os.getenv("CONFIG_FILE") or INSTANCE_DIR / "config.json")


def _leer_conexiones() -> dict:
    path = _config_file()
    if not path.exists():
        raise RuntimeError(f"No existe el archivo de configuración: {path}")
    con = json.loads(path.read_text(encoding="utf-8")).get("conexiones", {})
    for nombre in ("base_agendam", "crm"):
        if nombre not in con:
            raise RuntimeError(f"Falta la conexión '{nombre}' en {path}")
    return con


def _llave_cifrado() -> str:
    """Llave Fernet para las claves de crm_usuarios y los cachés de crm_sesiones_correo.
    Se genera una vez en instance/secret.key. Si se pierde, hay que volver a cargar
    claves y sesiones. (Si es la misma de aut_agendamiento, se pueden copiar filas
    cifradas entre las dos apps.)"""
    if os.getenv("ENCRYPTION_KEY"):
        return os.getenv("ENCRYPTION_KEY")
    path = Path(os.getenv("ENCRYPTION_KEY_FILE") or INSTANCE_DIR / "secret.key")
    if not path.exists():
        from cryptography.fernet import Fernet
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(Fernet.generate_key().decode(), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def _secreto_flask() -> str:
    """Llave de las cookies de sesión (propia de esta app)."""
    if os.getenv("SECRET_KEY"):
        return os.getenv("SECRET_KEY")
    import secrets
    path = INSTANCE_DIR / "flask_secret.key"
    if not path.exists():
        INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


class Config:
    SECRET_KEY = _secreto_flask()
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.getenv("SESION_HORAS", "12")))
    SESSION_COOKIE_NAME = "crm_session"  # distinta a la de aut_agendamiento si comparten dominio
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.getenv("COOKIE_SEGURA") == "1"
    LOG_DIR = INSTANCE_DIR / "logs"
    INSTANCE_DIR = INSTANCE_DIR

    # Microsoft / MSAL: client ID público de "Microsoft Office" (Outlook/Graph sin registrar app en Azure)
    MSAL_CLIENT_ID = os.getenv("MSAL_CLIENT_ID", "d3590ed6-52b3-4102-aeff-aad2292ab01c")
    MSAL_AUTHORITY = os.getenv("MSAL_AUTHORITY", "https://login.microsoftonline.com/organizations")
    MSAL_SCOPES = ["https://graph.microsoft.com/.default"]

    AGENDA_URL = os.getenv("AGENDA_URL", "https://moduloagenda.cable.net.co")
    SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "1") == "1"

    @staticmethod
    def conexiones() -> dict:
        return _leer_conexiones()

    @staticmethod
    def llave_cifrado() -> str:
        return _llave_cifrado()

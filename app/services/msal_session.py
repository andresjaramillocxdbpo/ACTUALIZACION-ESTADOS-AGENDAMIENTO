"""Sesiones MSAL (Outlook / Microsoft Graph) guardadas en la tabla crm_sesiones_correo.

- SessionStore: CRUD de sesiones con nombre; el caché MSAL va cifrado.
- DeviceLoginManager: device code flow en un hilo; el frontend consulta el estado.
- get_access_token: token válido a partir de una sesión guardada (refresh silencioso).
"""

import json
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import msal

from .. import crypto, db

REFRESH_TOKEN_DAYS = 90


class MsalConfig:
    def __init__(self, client_id: str, authority: str, scopes: list[str]):
        self.client_id = client_id
        self.authority = authority
        self.scopes = scopes

    def app(self, cache):
        return msal.PublicClientApplication(self.client_id, authority=self.authority,
                                            token_cache=cache)


# ── Almacenamiento ─────────────────────────────────────────────────────────────

class SessionStore:
    SQL_LIST = """SELECT s.*, (SELECT COUNT(*) FROM crm_usuarios u WHERE u.sesion_correo_id = s.id)
                  AS usuarios FROM crm_sesiones_correo s ORDER BY s.nombre"""

    def list(self, rows: list[dict] | None = None) -> list[dict]:
        """rows: filas ya leídas con SQL_LIST (para agruparla con otras consultas)."""
        rows = db.query(self.SQL_LIST) if rows is None else rows
        return [self._info(r) for r in rows]

    def get(self, sesion_id: int) -> dict | None:
        r = db.one("SELECT * FROM crm_sesiones_correo WHERE id = %s", (sesion_id,))
        return self._info(r) if r else None

    def get_raw(self, sesion_id: int) -> dict | None:
        return db.one("SELECT * FROM crm_sesiones_correo WHERE id = %s", (sesion_id,))

    def save(self, sesion_id: int | None, d: dict) -> int:
        """Crea o actualiza. d: nombre, tipo, carpeta, remitente y, para 'mail',
        correo (usuario IMAP), imap_host, imap_puerto, imap_clave (vacía = no cambiar)."""
        campos = {k: d.get(k) for k in ("nombre", "tipo", "carpeta", "remitente")}
        if d.get("tipo") == "mail":
            campos.update(correo=d.get("correo"), imap_host=d.get("imap_host"),
                          imap_puerto=int(d.get("imap_puerto") or 993))
            if d.get("imap_clave"):
                campos["imap_clave"] = crypto.cifrar(d["imap_clave"])
        if sesion_id:
            sets = ", ".join(f"{k}=%s" for k in campos)
            db.execute(f"UPDATE crm_sesiones_correo SET {sets} WHERE id=%s", (*campos.values(), sesion_id))
            return sesion_id
        cols = ", ".join(campos)
        return db.execute(f"INSERT INTO crm_sesiones_correo ({cols}) VALUES ({', '.join(['%s'] * len(campos))})",
                          tuple(campos.values()))

    def delete(self, sesion_id: int):
        db.execute("DELETE FROM crm_sesiones_correo WHERE id = %s", (sesion_id,))

    def clear_cache(self, sesion_id: int):
        db.execute("UPDATE crm_sesiones_correo SET cache=NULL, correo=NULL, ultimo_login=NULL WHERE id=%s",
                   (sesion_id,))

    def load_cache(self, sesion_id: int) -> msal.SerializableTokenCache:
        cache = msal.SerializableTokenCache()
        r = db.one("SELECT cache FROM crm_sesiones_correo WHERE id = %s", (sesion_id,))
        if r and r["cache"]:
            cache.deserialize(crypto.descifrar(r["cache"]))
        return cache

    def save_cache(self, sesion_id: int, cache: msal.SerializableTokenCache,
                   correo: str | None = None, nuevo_login: bool = False):
        sql = "UPDATE crm_sesiones_correo SET cache=%s"
        params = [crypto.cifrar(cache.serialize())]
        if correo:
            sql += ", correo=%s"
            params.append(correo)
        if nuevo_login:
            sql += ", ultimo_login=NOW()"
        db.execute(sql + " WHERE id=%s", (*params, sesion_id))

    @staticmethod
    def _info(r: dict) -> dict:
        data = dict(r)
        cache_cifrado = data.pop("cache", None)
        tiene_clave = bool(data.pop("imap_clave", None))
        data.update(status="sin_sesion", badge="secondary")
        if data.get("tipo") == "mail":
            if data.get("imap_host") and data.get("correo") and tiene_clave:
                data.update(status="configurada", badge="success")
            else:
                data.update(status="incompleta", badge="warning")
            return data
        if not cache_cifrado:
            return data
        try:
            cache = json.loads(crypto.descifrar(cache_cifrado))
            rts = cache.get("RefreshToken", {})
            if not rts:
                return data
            rt = next(iter(rts.values()))
            last_mod = int(rt.get("last_modification_time") or 0)
            last = datetime.fromtimestamp(last_mod) if last_mod else (data.get("ultimo_login") or datetime.now())
            expires = last + timedelta(days=REFRESH_TOKEN_DAYS)
            days_left = (expires - datetime.now()).days
            data.update(
                status="activa" if days_left > 0 else "expirada",
                badge="success" if days_left > 7 else ("warning" if days_left > 0 else "danger"),
                last_refresh=last.strftime("%Y-%m-%d %H:%M"),
                expires=expires.strftime("%Y-%m-%d"),
                days_left=max(0, days_left),
            )
        except Exception as e:
            data.update(status="error", badge="danger", detail=str(e))
        return data

    def migrar_bin(self, directorio: Path):
        """Importa los .bin de la versión anterior (uno por archivo, nombre = archivo)."""
        if not directorio.exists():
            return
        for path in directorio.glob("*.bin"):
            nombre = path.stem
            if db.one("SELECT id FROM crm_sesiones_correo WHERE nombre=%s", (nombre,)):
                continue
            contenido = path.read_text(encoding="utf-8")
            cache = json.loads(contenido)
            correo = next(iter(cache.get("Account", {}).values()), {}).get("username")
            db.execute("INSERT INTO crm_sesiones_correo (nombre, correo, cache, ultimo_login) "
                       "VALUES (%s, %s, %s, NOW())", (nombre, correo, crypto.cifrar(contenido)))
            path.rename(path.with_suffix(".bin.migrado"))


# ── Login con device code flow ─────────────────────────────────────────────────

class DeviceLoginManager:
    """Estado en memoria de los logins en curso (usar 1 proceso con hilos)."""

    STATE_TTL = 30 * 60

    def __init__(self, store: SessionStore, msal_cfg: MsalConfig):
        self.store = store
        self.cfg = msal_cfg
        self._logins: dict[str, dict] = {}
        self._lock = threading.Lock()

    def start(self, sesion_id: int, wait: float = 8.0) -> dict:
        login_id = uuid.uuid4().hex
        state = {"id": login_id, "sesion_id": sesion_id, "status": "iniciando", "code": None,
                 "url": None, "error": None, "username": None, "created": time.time()}
        with self._lock:
            self._purge()
            self._logins[login_id] = state
        threading.Thread(target=self._run, args=(login_id, sesion_id), daemon=True).start()

        deadline = time.time() + wait
        while time.time() < deadline and state["status"] == "iniciando":
            time.sleep(0.1)
        return self.get(login_id)

    def get(self, login_id: str) -> dict | None:
        with self._lock:
            s = self._logins.get(login_id)
            return dict(s) if s else None

    def _update(self, login_id, **kw):
        with self._lock:
            if login_id in self._logins:
                self._logins[login_id].update(kw)

    def _purge(self):
        limit = time.time() - self.STATE_TTL
        for k in [k for k, v in self._logins.items() if v["created"] < limit]:
            del self._logins[k]

    def _run(self, login_id: str, sesion_id: int):
        try:
            cache = msal.SerializableTokenCache()  # sesión nueva y limpia
            app = self.cfg.app(cache)
            flow = app.initiate_device_flow(scopes=self.cfg.scopes)
            if "user_code" not in flow:
                self._update(login_id, status="error",
                             error=flow.get("error_description", "No se pudo iniciar el login"))
                return
            self._update(login_id, status="esperando", code=flow["user_code"],
                         url=flow["verification_uri"])
            result = app.acquire_token_by_device_flow(flow)  # bloquea hasta terminar
            if "access_token" not in result:
                self._update(login_id, status="error",
                             error=result.get("error_description", result.get("error", "Error desconocido")))
                return
            accounts = app.get_accounts()
            username = accounts[0].get("username", "?") if accounts else "?"
            self.store.save_cache(sesion_id, cache, correo=username, nuevo_login=True)
            self._update(login_id, status="listo", username=username)
        except Exception as e:
            self._update(login_id, status="error", error=str(e))


# ── Token para otros módulos ───────────────────────────────────────────────────

_token_lock = threading.Lock()


def get_access_token(store: SessionStore, msal_cfg: MsalConfig, sesion_id: int) -> str:
    with _token_lock:  # evita que dos hilos refresquen y guarden el mismo caché a la vez
        cache = store.load_cache(sesion_id)
        app = msal_cfg.app(cache)
        accounts = app.get_accounts()
        if accounts:
            result = app.acquire_token_silent(msal_cfg.scopes, account=accounts[0])
            if result and "access_token" in result:
                if cache.has_state_changed:
                    store.save_cache(sesion_id, cache)
                return result["access_token"]
    raise RuntimeError("La sesión de correo no es renovable; inicia sesión de nuevo en 'Correos'.")

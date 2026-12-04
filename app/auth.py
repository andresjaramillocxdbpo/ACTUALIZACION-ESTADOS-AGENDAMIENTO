"""Acceso a la aplicación: login, roles, CSRF y auditoría.

Los usuarios son los MISMOS de aut_agendamiento (tabla compartida app_usuarios):
se entra con el mismo usuario y clave, y se administran desde aquella app.

Roles:
  admin              todo (configurar, ejecutar, editar reglas).
  operador/consulta  solo lectura de Panel y Resultados (incluye exportar).

La auditoría de esta app va a crm_auditoria (no a la de aut_agendamiento).
"""

import secrets
import threading
import time
from functools import wraps
from urllib.parse import urlparse

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from . import db

bp = Blueprint("auth", __name__)

ROLES = {"admin": "Administrador", "operador": "Operador", "consulta": "Consulta"}
PUBLICOS = {"auth.login", "auth.setup", "static", "salud"}
LECTURA = {"panel", "resultados", "ventas"}  # blueprints visibles (solo GET) para quien no es admin
ENDPOINTS_TODOS = {"auth.logout", "auth.mi_cuenta", "auth.cambiar_clave"}
REVALIDAR_S = 300
SIN_AUDITAR = {"auth.login"}

_hay_usuarios = False
_fallos: dict[str, list[float]] = {}
_fallos_lock = threading.Lock()
MAX_FALLOS, VENTANA_FALLOS_S = 5, 300


def hay_usuarios() -> bool:
    global _hay_usuarios
    if not _hay_usuarios:
        _hay_usuarios = bool(db.one("SELECT 1 x FROM app_usuarios LIMIT 1"))
    return _hay_usuarios


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def es_ajax() -> bool:
    return (request.headers.get("X-Requested-With") == "fetch"
            or request.accept_mimetypes.best == "application/json" or request.is_json)


def ip() -> str:
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "")[:45]


def auditar(accion: str, detalle: str | None = None, resultado: int | None = None, usuario: str | None = None):
    try:
        db.execute("INSERT INTO crm_auditoria (usuario, ip, accion, detalle, resultado) VALUES (%s,%s,%s,%s,%s)",
                   (usuario or (g.user["usuario"] if getattr(g, "user", None) else None), ip(),
                    accion[:80], (detalle or "")[:500] or None, resultado))
    except Exception:
        pass


def _bloqueado(clave: str) -> bool:
    ahora = time.time()
    with _fallos_lock:
        lista = [t for t in _fallos.get(clave, []) if ahora - t < VENTANA_FALLOS_S]
        _fallos[clave] = lista
        return len(lista) >= MAX_FALLOS


def _registrar_fallo(clave: str):
    with _fallos_lock:
        _fallos.setdefault(clave, []).append(time.time())


def _destino_seguro(nxt: str | None) -> str:
    if nxt and urlparse(nxt).netloc == "" and nxt.startswith("/") and not nxt.startswith("//"):
        return nxt
    return url_for("panel.index")


def _iniciar_sesion(u: dict):
    session.clear()
    session.permanent = True
    session.update(uid=u["id"], usuario=u["usuario"], nombre=u["nombre"] or u["usuario"], rol=u["rol"],
                   validado=time.time())
    csrf_token()


def solo_admin(fn):
    @wraps(fn)
    def envoltura(*a, **kw):
        if not g.user or g.user["rol"] != "admin":
            abort(403)
        return fn(*a, **kw)
    return envoltura


def init_app(app):
    app.register_blueprint(bp)

    @app.context_processor
    def _ctx():
        return {"usuario_actual": getattr(g, "user", None), "csrf_token": csrf_token, "ROLES": ROLES}

    @app.before_request
    def _control():
        g.user = None
        ep = request.endpoint
        if ep in PUBLICOS or ep is None:
            return None
        if not hay_usuarios():
            return redirect(url_for("auth.setup"))

        uid = session.get("uid")
        if uid:
            if time.time() - session.get("validado", 0) > REVALIDAR_S:
                u = db.one("SELECT id, usuario, nombre, rol, activo FROM app_usuarios WHERE id=%s", (uid,))
                if not u or not u["activo"]:
                    session.clear()
                    uid = None
                else:
                    session.update(usuario=u["usuario"], nombre=u["nombre"] or u["usuario"], rol=u["rol"],
                                   validado=time.time())
            if uid:
                g.user = {"id": uid, "usuario": session["usuario"], "nombre": session["nombre"], "rol": session["rol"]}

        if not g.user:
            if es_ajax():
                return jsonify({"ok": False, "error": "La sesión expiró. Vuelve a iniciar sesión."}), 401
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))

        if request.method == "POST":
            enviado = request.headers.get("X-CSRF-Token") or request.form.get("_csrf")
            if not enviado or not secrets.compare_digest(enviado, session.get("csrf", "")):
                if es_ajax():
                    return jsonify({"ok": False, "error": "Token de seguridad inválido. Recarga la página."}), 400
                flash("La página estaba desactualizada; intenta de nuevo.", "warning")
                return redirect(request.referrer or url_for("panel.index"))

        if g.user["rol"] != "admin" and ep not in ENDPOINTS_TODOS:
            if not (request.blueprint in LECTURA and request.method == "GET"):
                if es_ajax():
                    return jsonify({"ok": False, "error": "No tienes permiso para esta acción."}), 403
                abort(403)
        return None

    @app.after_request
    def _auditar(resp):
        if request.method == "POST" and getattr(g, "user", None) and request.endpoint not in SIN_AUDITAR:
            campos = [k for k in request.form.keys() if "clave" not in k and k not in ("_csrf", "contenido")]
            detalle = request.path + (f" campos: {', '.join(campos)}" if campos else "")
            if request.is_json:
                cuerpo = request.get_json(silent=True) or {}
                if isinstance(cuerpo, dict):
                    detalle += " " + ", ".join(f"{k}={str(v)[:60]}" for k, v in cuerpo.items() if "clave" not in k)
            auditar(request.endpoint or request.path, detalle, resp.status_code)
        return resp

    @app.errorhandler(403)
    def _prohibido(_e):
        return render_template("auth/403.html"), 403


@bp.route("/login", methods=["GET", "POST"])
def login():
    if not hay_usuarios():
        return redirect(url_for("auth.setup"))
    if request.method == "POST":
        usuario = (request.form.get("usuario") or "").strip()
        clave = request.form.get("clave") or ""
        clave_bloqueo = f"{ip()}|{usuario.lower()}"
        if _bloqueado(clave_bloqueo):
            flash("Demasiados intentos fallidos. Espera 5 minutos.", "danger")
            return render_template("auth/login.html", usuario=usuario), 429
        u = db.one("SELECT * FROM app_usuarios WHERE usuario=%s", (usuario,))
        if u and u["activo"] and check_password_hash(u["clave_hash"], clave):
            _iniciar_sesion(u)
            auditar("auth.login", "inicio de sesión", 200, usuario=u["usuario"])
            return redirect(_destino_seguro(request.args.get("next")))
        _registrar_fallo(clave_bloqueo)
        auditar("auth.login", "intento fallido", 401, usuario=usuario or None)
        flash("Usuario o clave incorrectos.", "danger")
        return render_template("auth/login.html", usuario=usuario), 401
    return render_template("auth/login.html", usuario="")


@bp.post("/logout")
def logout():
    auditar("auth.logout", "cierre de sesión", 200)
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """Solo si app_usuarios está vacía (normalmente ya tiene los usuarios de aut_agendamiento)."""
    global _hay_usuarios
    if hay_usuarios():
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        usuario = (request.form.get("usuario") or "").strip()
        nombre = (request.form.get("nombre") or "").strip() or None
        clave = request.form.get("clave") or ""
        error = validar_clave(clave, request.form.get("clave2"))
        if not usuario:
            error = "El usuario es obligatorio."
        if error:
            flash(error, "danger")
            return render_template("auth/setup.html", usuario=usuario, nombre=nombre or "")
        db.execute("INSERT INTO app_usuarios (usuario, nombre, clave_hash, rol) VALUES (%s,%s,%s,'admin')",
                   (usuario, nombre, generate_password_hash(clave)))
        _hay_usuarios = True
        _iniciar_sesion(db.one("SELECT * FROM app_usuarios WHERE usuario=%s", (usuario,)))
        auditar("auth.setup", "primer administrador creado", 200, usuario=usuario)
        return redirect(url_for("panel.index"))
    return render_template("auth/setup.html", usuario="", nombre="")


@bp.get("/mi-cuenta")
def mi_cuenta():
    return render_template("auth/mi_cuenta.html")


@bp.post("/mi-cuenta/clave")
def cambiar_clave():
    """Cambia la clave en app_usuarios: aplica también a aut_agendamiento (misma tabla)."""
    u = db.one("SELECT * FROM app_usuarios WHERE id=%s", (g.user["id"],))
    if not check_password_hash(u["clave_hash"], request.form.get("actual") or ""):
        flash("La clave actual no es correcta.", "danger")
        return redirect(url_for("auth.mi_cuenta"))
    error = validar_clave(request.form.get("nueva") or "", request.form.get("nueva2"))
    if error:
        flash(error, "danger")
        return redirect(url_for("auth.mi_cuenta"))
    db.execute("UPDATE app_usuarios SET clave_hash=%s WHERE id=%s",
               (generate_password_hash(request.form["nueva"]), g.user["id"]))
    flash("Clave actualizada (también para Aut. Agendamiento).", "success")
    return redirect(url_for("auth.mi_cuenta"))


def validar_clave(clave: str, repetida: str | None) -> str | None:
    if len(clave) < 8:
        return "La clave debe tener al menos 8 caracteres."
    if repetida is not None and clave != repetida:
        return "Las claves no coinciden."
    return None

import re

import pymysql
from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from .. import services
from ..services import correo

bp = Blueprint("correos", __name__, url_prefix="/correos")


@bp.get("/")
def index():
    return render_template("correos/index.html", sesiones=services.store.list())


@bp.post("/guardar")
def guardar():
    f = request.form
    sid = f.get("id", type=int)
    d = {k: (f.get(k) or "").strip() for k in
         ("nombre", "tipo", "carpeta", "remitente", "correo", "imap_host", "imap_puerto")}
    d["imap_clave"] = f.get("imap_clave") or ""
    d["nombre"] = re.sub(r"[^A-Za-z0-9_.@ -]+", "_", d["nombre"])[:60]
    if d["tipo"] not in ("outlook", "mail"):
        d["tipo"] = "outlook"
    d["carpeta"] = d["carpeta"] or ("TOKENS_AGENDAMIENTO" if d["tipo"] == "outlook" else "INBOX")
    d["remitente"] = d["remitente"] or "no-reply@gpin.com.co"
    if not d["nombre"]:
        flash("El nombre es obligatorio.", "danger")
        return redirect(url_for(".index"))
    if d["tipo"] == "mail" and not (d["imap_host"] and d["correo"] and (sid or d["imap_clave"])):
        flash("Para tipo mail se requieren servidor, usuario y clave.", "danger")
        return redirect(url_for(".index"))
    try:
        services.store.save(sid, d)
        flash(f"Sesión '{d['nombre']}' guardada.", "success")
    except pymysql.err.IntegrityError:
        flash(f"Ya existe una sesión llamada '{d['nombre']}'.", "danger")
    return redirect(url_for(".index"))


@bp.post("/<int:sid>/eliminar")
def eliminar(sid):
    services.store.delete(sid)
    flash("Sesión eliminada. Los usuarios que la usaban quedaron sin sesión.", "warning")
    return redirect(url_for(".index"))


@bp.post("/<int:sid>/cerrar")
def cerrar(sid):
    services.store.clear_cache(sid)
    return jsonify({"ok": True})


@bp.post("/<int:sid>/login")
def login(sid):
    s = services.store.get(sid)
    if not s or s["tipo"] != "outlook":
        return jsonify({"status": "error", "error": "Solo las sesiones Outlook usan inicio de sesión."}), 400
    return jsonify(services.login_manager.start(sid))


@bp.get("/login/<login_id>")
def poll_login(login_id):
    state = services.login_manager.get(login_id)
    if state is None:
        return jsonify({"status": "error", "error": "Login no encontrado o expirado."}), 404
    return jsonify(state)


@bp.get("/<int:sid>/pin")
def ultimo_pin(sid):
    """Prueba de lectura: último PIN en la carpeta configurada."""
    try:
        r = correo.ultimo_pin(services.store, services.msal_cfg, sid)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    if not r:
        return jsonify({"ok": False, "error": "No hay correos con PIN del remitente en esa carpeta."}), 404
    r.pop("message_id", None)
    return jsonify({"ok": True, **r})

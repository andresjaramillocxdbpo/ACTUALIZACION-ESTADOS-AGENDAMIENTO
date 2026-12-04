"""Reglas de conversión: edición del JSON, ids resueltos en el CRM y simulador de un caso."""

import json

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from .. import db
from ..services import crm, reglas

bp = Blueprint("reglas", __name__, url_prefix="/reglas")


@bp.get("/")
def index():
    fila = db.one("SELECT * FROM crm_reglas WHERE id=1")
    contenido = fila["contenido"]
    cfg, error, ids, faltan, error_crm = None, None, {}, [], None
    try:
        cfg = reglas.Config.desde_dict(json.loads(contenido))
    except Exception as e:
        error = str(e)
    if cfg:
        try:
            ids = crm.ids_estados(cfg.segmento)
            faltan = crm.validar_destinos(cfg.destinos, ids, cfg.segmento)
        except Exception as e:
            error_crm = str(e)
    return render_template("reglas/index.html", fila=fila, contenido=contenido, cfg=cfg, error=error, ids=ids,
                           faltan=faltan, error_crm=error_crm, especiales=reglas.ESPECIALES_DEFECTO)


@bp.post("/guardar")
def guardar():
    texto = request.form.get("contenido") or ""
    try:
        datos = json.loads(texto)
        reglas.Config.desde_dict(datos)
    except Exception as e:
        flash(f"No se guardó: {e}", "danger")
        return render_template("reglas/index.html", fila=db.one("SELECT * FROM crm_reglas WHERE id=1"),
                               contenido=texto, cfg=None, error=str(e), ids={}, faltan=[], error_crm=None,
                               especiales=reglas.ESPECIALES_DEFECTO), 400
    db.execute("UPDATE crm_reglas SET contenido=%s, actualizado_at=NOW(), actualizado_por=%s WHERE id=1",
               (json.dumps(datos, ensure_ascii=False, indent=2), g.user["usuario"]))
    flash("Reglas guardadas. Aplican desde el próximo ciclo.", "success")
    return redirect(url_for(".index"))


@bp.post("/probar")
def probar():
    """Simula la decisión para un caso escrito a mano, con las reglas guardadas."""
    d = request.get_json(silent=True) or {}
    try:
        cfg = reglas.Config.desde_dict(json.loads(db.one("SELECT contenido FROM crm_reglas WHERE id=1")["contenido"]))
    except Exception as e:
        return jsonify({"ok": False, "error": f"Reglas inválidas: {e}"}), 400
    agenda = None if d.get("no_encontrado") else {"estado": d.get("estado_agenda"), "cuenta": d.get("cuenta_agenda")}
    r = reglas.decidir(d.get("estado_crm"), d.get("cuenta_crm"), agenda, cfg)
    return jsonify({"ok": True, "accion": r.accion, "estado_nuevo": r.estado_nuevo, "regla": r.regla,
                    "motivo": r.motivo})

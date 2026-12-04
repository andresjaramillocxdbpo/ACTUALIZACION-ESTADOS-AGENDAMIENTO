"""Consultas al CRM: qué ventas entran al corte del día (estados a incluir / excluir, ventana de días)."""

from collections import Counter

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from .. import db
from ..services import crm
from ..services.ciclo import cargar_reglas

bp = Blueprint("consultas", __name__, url_prefix="/consultas")


def _excluir_global() -> set[str]:
    try:
        return cargar_reglas().excluir
    except Exception:
        return set()


def _datos_form(f) -> dict:
    nombre = (f.get("nombre") or "").strip()[:100]
    if not nombre:
        raise ValueError("El nombre es obligatorio.")
    incluir = crm.lista_estados(",".join(f.getlist("estados_incluir") + [f.get("incluir_extra") or ""]))
    excluir = crm.lista_estados(",".join(f.getlist("estados_excluir") + [f.get("excluir_extra") or ""]))
    choque = set(incluir) & set(excluir)
    if choque:
        raise ValueError(f"Un estado no puede estar en Incluir y Excluir a la vez: {', '.join(sorted(choque))}.")
    try:
        dias = min(365, max(1, int(f.get("dias") or 60)))
        orden = int(f.get("orden") or 0)
    except ValueError:
        raise ValueError("Días y orden deben ser números.")
    return {"nombre": nombre, "activo": 1 if f.get("activo") else 0, "orden": orden,
            "campo_fecha": f.get("campo_fecha") if f.get("campo_fecha") in crm.CAMPOS_FECHA else "fecha_venta",
            "dias": dias, "estados_incluir": ",".join(incluir) or None, "estados_excluir": ",".join(excluir) or None,
            "condicion_extra": crm.validar_condicion(f.get("condicion_extra"))}


@bp.get("/")
def index():
    consultas = db.query("SELECT * FROM crm_consultas ORDER BY orden, id")
    for c in consultas:
        c["incluir_lista"] = crm.lista_estados(c["estados_incluir"])
        c["excluir_lista"] = crm.lista_estados(c["estados_excluir"])
    estados, error_crm = [], None
    try:
        estados = crm.estados_segmento(cargar_reglas().segmento)
    except Exception as e:
        error_crm = str(e)
    return render_template("consultas/index.html", consultas=consultas, estados=estados, error_crm=error_crm,
                           campos=crm.CAMPOS_FECHA, excluir_global=sorted(_excluir_global()))


@bp.post("/guardar")
def guardar():
    cid = request.form.get("id", type=int)
    try:
        d = _datos_form(request.form)
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for(".index"))
    if cid:
        db.execute(f"UPDATE crm_consultas SET {', '.join(f'{k}=%s' for k in d)} WHERE id=%s", (*d.values(), cid))
    else:
        db.execute(f"INSERT INTO crm_consultas ({', '.join(d)}) VALUES ({', '.join(['%s'] * len(d))})",
                   tuple(d.values()))
    flash(f"Consulta '{d['nombre']}' guardada. Aplica desde el próximo ciclo.", "success")
    return redirect(url_for(".index"))


@bp.post("/<int:cid>/activo")
def cambiar_activo(cid):
    db.execute("UPDATE crm_consultas SET activo = 1 - activo WHERE id=%s", (cid,))
    return redirect(url_for(".index"))


@bp.post("/<int:cid>/eliminar")
def eliminar(cid):
    db.execute("DELETE FROM crm_consultas WHERE id=%s", (cid,))
    flash("Consulta eliminada (el registro de días anteriores conserva su nombre).", "success")
    return redirect(url_for(".index"))


@bp.post("/probar")
def probar():
    """Ejecuta la consulta tal como está en el formulario (sin guardarla) y devuelve conteos."""
    try:
        d = _datos_form(request.form)
        ventas = crm.ventas_consulta(d, _excluir_global())
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "total": len(ventas), "ots": len({v["ot"] for v in ventas}),
                    "por_estado": Counter(v["estado"] or "(sin estado)" for v in ventas).most_common(),
                    "muestra": [{k: v[k] for k in ("id", "ot", "cuenta", "estado")} for v in ventas[:10]]})

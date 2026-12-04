from datetime import date

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from .. import db, services
from ..services import cortes, crm
from ..services.scheduler import a_hora

bp = Blueprint("programacion", __name__, url_prefix="/programacion")

DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]


def _entero(valor, defecto, minimo, maximo):
    try:
        return min(maximo, max(minimo, int(valor)))
    except (TypeError, ValueError):
        return defecto


@bp.get("/")
def index():
    prog, ciclos, ejec_rows, usuarios, consultas = db.multi(
        ("SELECT * FROM crm_programacion WHERE id=1", None),
        ("SELECT * FROM crm_ciclos ORDER BY id DESC LIMIT 30", None),
        ("""SELECT e.* FROM crm_ejecuciones e
            WHERE e.ciclo_id >= (SELECT COALESCE(MIN(id), 0) FROM (SELECT id FROM crm_ciclos ORDER BY id DESC LIMIT 30) t)
            ORDER BY e.id""", None),
        ("""SELECT u.id, u.usuario, u.isactive AS activo, u.ultimo_login_ok, u.ultimo_error,
                   s.nombre AS sesion_nombre, s.tipo AS sesion_tipo
            FROM crm_usuarios u LEFT JOIN crm_sesiones_correo s ON s.id=u.sesion_correo_id
            ORDER BY u.isactive DESC, u.usuario""", None),
        ("SELECT id, nombre, activo, ultimo_total, ultima_ejecucion, ultimo_error FROM crm_consultas "
         "ORDER BY activo DESC, orden, id", None),
    )
    p = prog[0]
    p["hora_inicio_txt"] = a_hora(p["hora_inicio"]).strftime("%H:%M")
    p["hora_fin_txt"] = a_hora(p["hora_fin"]).strftime("%H:%M")
    p["hora_corte_txt"] = a_hora(p["hora_corte"]).strftime("%H:%M")
    p["dias_set"] = {int(d) for d in (p["dias"] or "").split(",") if d.strip().isdigit()}
    usuario_crm = None
    if p["crm_usuario_id"]:
        try:
            usuario_crm = crm.usuario_crm(p["crm_usuario_id"]) or {"error": "No existe en el CRM"}
        except Exception as e:
            usuario_crm = {"error": str(e)}
    ejecs = {}
    for e in ejec_rows:
        ejecs.setdefault(e["ciclo_id"], []).append(e)
    return render_template("programacion/index.html", p=p, dias=DIAS, ciclos=ciclos, ejecs=ejecs, usuarios=usuarios,
                           consultas=consultas, corte_hoy=cortes.corte(date.today()),
                           usuario_crm=usuario_crm, proximo=services.programador.proximo_ciclo(p),
                           programador=services.programador)


@bp.post("/guardar")
def guardar():
    f = request.form
    modo = f.get("modo") if f.get("modo") in ("simulacion", "aplicar") else "simulacion"
    crm_uid = (_entero(f.get("crm_usuario_id"), None, 1, 2**31 - 1) if (f.get("crm_usuario_id") or "").strip()
               else crm.USUARIO_CRM_DEFECTO)
    if modo == "aplicar":
        if not crm_uid:
            flash("Para el modo Aplicar hay que indicar el id del usuario del CRM que firma los cambios.", "danger")
            return redirect(url_for(".index"))
        try:
            if not crm.usuario_crm(crm_uid):
                flash(f"El usuario {crm_uid} no existe en el CRM.", "danger")
                return redirect(url_for(".index"))
        except Exception as e:
            flash(f"No se pudo validar el usuario en el CRM: {e}", "danger")
            return redirect(url_for(".index"))
    dias = ",".join(sorted({d for d in f.getlist("dias") if d in "0123456"}))
    usuarios_auto = [int(u) for u in f.getlist("usuarios_auto") if u.isdigit()]
    if f.get("activo") and not usuarios_auto:
        flash("La ejecución automática necesita al menos un usuario de agendamiento.", "danger")
        return redirect(url_for(".index"))
    db.execute("""UPDATE crm_programacion SET activo=%s, modo=%s, intervalo_min=%s, hora_inicio=%s, hora_fin=%s,
                  hora_corte=%s, dias=%s, hilos_por_usuario=%s, max_sin_respuesta_min=%s, max_intentos_ot=%s,
                  crm_usuario_id=%s, retencion_dias=%s WHERE id=1""",
               (1 if f.get("activo") else 0, modo, _entero(f.get("intervalo_min"), 120, 5, 1440),
                f.get("hora_inicio") or "07:00", f.get("hora_fin") or "19:00", f.get("hora_corte") or "06:30", dias,
                _entero(f.get("hilos_por_usuario"), 6, 1, 32),
                _entero(f.get("max_sin_respuesta_min"), 15, 1, 240), _entero(f.get("max_intentos_ot"), 5, 1, 20),
                crm_uid, _entero(f.get("retencion_dias"), 90, 0, 3650)))
    # Usuarios de la ejecución automática = los activos de crm_usuarios (misma marca que en Usuarios)
    if usuarios_auto:
        db.execute(f"UPDATE crm_usuarios SET isactive = (id IN ({','.join(['%s'] * len(usuarios_auto))}))",
                   usuarios_auto)
    else:
        db.execute("UPDATE crm_usuarios SET isactive = 0")
    flash("Programación guardada. Se aplica en menos de 30 segundos.", "success")
    return redirect(url_for(".index"))


@bp.post("/ejecutar")
def ejecutar():
    datos = request.get_json(silent=True) or {}
    ids = datos.get("usuario_ids")
    ids = [int(i) for i in ids] if isinstance(ids, list) else None
    modo = datos.get("modo") if datos.get("modo") in ("simulacion", "aplicar") else "simulacion"
    ok, msg = services.runner.iniciar("manual", ids, modo=modo, iniciado_por=g.user["usuario"])
    return jsonify({"ok": ok, "mensaje": msg}), (200 if ok else 409)


@bp.post("/cancelar")
def cancelar():
    services.runner.cancelar()
    return jsonify({"ok": True})


@bp.get("/estado")
def estado():
    return jsonify(services.runner.estado())

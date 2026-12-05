"""Reporte de la mañana: cuenta que envía, destinatarios, horario y contenido."""

from datetime import date

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from .. import crypto, db, services
from ..services import alertas, notificador, reporte_diario
from ..services.scheduler import a_hora
from . import parse_fecha

bp = Blueprint("reporte", __name__, url_prefix="/reporte")


@bp.get("/")
def index():
    cfg = notificador.config()
    cfg["tiene_clave"] = bool(cfg.pop("smtp_clave", None))
    hora = a_hora(cfg.get("reporte_hora"))
    cfg["reporte_hora_txt"] = hora.strftime("%H:%M") if hora else "07:00"
    cfg["dias_set"] = {int(d) for d in (cfg.get("reporte_dias") or "").split(",") if d.strip().isdigit()}
    dia = reporte_diario.dia_a_reportar(date.today())
    return render_template("reporte/index.html", c=cfg, dias=reporte_diario.DIAS, dia_reporte=dia,
                           sesiones=services.store.list(),  # Outlook y mail: las dos sirven para enviar
                           variables=reporte_diario.VARIABLES, asunto_defecto=reporte_diario.ASUNTO_DEFECTO,
                           alertas_pendientes=len(alertas.pendientes()), alertas_recientes=alertas.recientes())


@bp.post("/alerta/guardar")
def alerta_guardar():
    """Destinatarios y activación de la alerta de cuentas por revisar."""
    f = request.form
    try:
        para = notificador.validar_lista(f.get("alerta_cuenta_para"), "Para")
        cc = notificador.validar_lista(f.get("alerta_cuenta_cc"), "CC")
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for(".index") + "#alerta")
    activo = 1 if f.get("alerta_cuenta_activo") else 0
    if activo and not para:
        flash("La alerta activa necesita al menos un correo en Para.", "danger")
        return redirect(url_for(".index") + "#alerta")
    db.execute("UPDATE crm_notificaciones SET alerta_cuenta_activo=%s, alerta_cuenta_para=%s, alerta_cuenta_cc=%s "
               "WHERE id=1", (activo, para, cc))
    flash("Alerta de cuentas por revisar guardada.", "success")
    return redirect(url_for(".index") + "#alerta")


@bp.post("/alerta/probar")
def alerta_probar():
    """Envía la alerta (casos pendientes o los últimos) solo al correo indicado."""
    d = request.get_json(silent=True) or {}
    destino = (d.get("prueba") or "").strip()
    if not destino:
        return jsonify({"ok": False, "error": "Escribe el correo de prueba."}), 400
    try:
        c = alertas.enviar_prueba(destino)
        return jsonify({"ok": True, "asunto": c["asunto"]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.post("/guardar")
def guardar():
    f = request.form
    try:
        campos = {
            "metodo": "smtp" if f.get("metodo") == "smtp" else "outlook",
            "sesion_correo_id": f.get("sesion_correo_id", type=int),
            "smtp_host": (f.get("smtp_host") or "").strip() or None,
            "smtp_puerto": int(f.get("smtp_puerto") or 465),
            "smtp_seguridad": f.get("smtp_seguridad") if f.get("smtp_seguridad") in ("ssl", "starttls", "ninguna") else "ssl",
            "smtp_usuario": (f.get("smtp_usuario") or "").strip() or None,
            "remitente": (f.get("remitente") or "").strip() or None,
            "reporte_activo": 1 if f.get("reporte_activo") else 0,
            "reporte_hora": (f.get("reporte_hora") or "07:00").strip(),
            "reporte_dias": ",".join(sorted({d for d in f.getlist("reporte_dias") if d in "0123456"})),
            "reporte_para": notificador.validar_lista(f.get("reporte_para"), "Para"),
            "reporte_cc": notificador.validar_lista(f.get("reporte_cc"), "CC"),
            "reporte_cco": notificador.validar_lista(f.get("reporte_cco"), "CCO"),
            "reporte_asunto": (f.get("reporte_asunto") or "").strip()[:255] or None,
            "reporte_adjuntar": 1 if f.get("reporte_adjuntar") else 0,
            "reporte_por_consulta": 1 if f.get("reporte_por_consulta") else 0,
            "reporte_transiciones": 1 if f.get("reporte_transiciones") else 0,
            "reporte_detalle_cambios": 1 if f.get("reporte_detalle_cambios") else 0,
        }
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for(".index"))
    if campos["reporte_activo"] and not campos["reporte_para"]:
        flash("El reporte activo necesita al menos un correo en Para.", "danger")
        return redirect(url_for(".index"))
    if f.get("smtp_clave"):
        campos["smtp_clave"] = crypto.cifrar(f["smtp_clave"])
    db.execute(f"UPDATE crm_notificaciones SET {', '.join(f'{k}=%s' for k in campos)} WHERE id=1",
               tuple(campos.values()))
    flash("Configuración del reporte guardada.", "success")
    return redirect(url_for(".index"))


@bp.get("/vista")
def vista():
    """Vista previa del reporte de un día (sin enviar)."""
    fecha = parse_fecha(request.args.get("fecha"))
    c = reporte_diario.contenido(fecha, notificador.config())
    return render_template("reporte/vista.html", fecha=fecha, c=c)


@bp.post("/enviar")
def enviar():
    """Envía ya el reporte de un día. Con 'prueba' va solo a ese correo."""
    d = request.get_json(silent=True) or {}
    fecha = parse_fecha(d.get("fecha"))
    try:
        c = reporte_diario.enviar(fecha, destinatarios=(d.get("prueba") or "").strip() or None)
        if not d.get("prueba"):
            db.execute("UPDATE crm_notificaciones SET ultimo_envio=NOW(), ultimo_error=NULL WHERE id=1")
        return jsonify({"ok": True, "asunto": c["asunto"]})
    except Exception as e:
        db.execute("UPDATE crm_notificaciones SET ultimo_error=%s WHERE id=1", (f"Envío manual: {e}"[:500],))
        return jsonify({"ok": False, "error": str(e)}), 400

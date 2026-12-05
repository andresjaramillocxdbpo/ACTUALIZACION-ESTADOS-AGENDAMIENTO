"""Alerta por correo de cuentas por revisar (aparte del reporte de la mañana).

Cuando agendamiento dice COMPLETADO (o el estado que diga "revisar_cuenta" en las Reglas)
pero la cuenta no coincide con la del CRM, la regla omite la venta en vez de marcarla
OT CANCELADA. Al terminar cada ciclo, esos casos se guardan en crm_alertas y los nuevos se
envían en un solo correo a los destinatarios de la alerta. Cada caso se avisa una sola vez;
si alguien cambia la cuenta en el CRM y sigue sin coincidir, es un caso nuevo y se vuelve a avisar.
Usa la misma cuenta que envía el reporte (pantalla Reporte).
"""

import logging
from datetime import datetime
from html import escape

from .. import db
from . import notificador

log = logging.getLogger("alertas")

TIPO_CUENTA = "revisar_cuenta"
COLUMNAS = [("venta_id", "Venta"), ("ot", "OT"), ("negocio", "Negocio"), ("cuenta_crm", "Cuenta en CRM"),
            ("cuenta_agenda", "Cuenta en agendamiento"), ("estado_crm", "Estado CRM"),
            ("estado_agenda", "Agendamiento"), ("fecha_programada", "Fecha visita"), ("tecnico", "Técnico")]


def registrar(ciclo_id: int) -> int:
    """Guarda en crm_alertas los casos 'revisar cuenta' del ciclo. Devuelve cuántos son nuevos."""
    with db.cursor() as cur:
        return cur.execute(
        """INSERT IGNORE INTO crm_alertas (tipo, venta_id, ot, cuenta_crm, cuenta_agenda, estado_crm, estado_agenda,
                                         fecha_programada, tecnico, negocio, ciclo_id, detectada_at)
           SELECT %s, r.venta_id, r.ot, COALESCE(r.cuenta_crm, ''), COALESCE(r.cuenta_agenda, ''), r.estado_crm,
                  r.estado_agenda, r.fecha_programada, r.tecnico, vd.negocio, r.ciclo_id, r.creado_at
           FROM crm_resultados r
           LEFT JOIN crm_ventas_dia vd ON vd.venta_id = r.venta_id AND vd.fecha = DATE(r.creado_at)
           WHERE r.ciclo_id = %s AND r.regla = %s""",
        (TIPO_CUENTA, ciclo_id, TIPO_CUENTA))


def pendientes() -> list[dict]:
    return db.query("SELECT * FROM crm_alertas WHERE tipo=%s AND alertado_at IS NULL ORDER BY id", (TIPO_CUENTA,))


def recientes(n: int = 15) -> list[dict]:
    return db.query("SELECT * FROM crm_alertas WHERE tipo=%s ORDER BY id DESC LIMIT %s", (TIPO_CUENTA, n))


def contenido(filas: list[dict], prueba: bool = False) -> dict:
    n = len(filas)
    asunto = (("[PRUEBA] " if prueba else "") +
              f"Alerta: {n} venta{'s' if n != 1 else ''} instalada{'s' if n != 1 else ''} con la cuenta por revisar")
    intro = ("Agendamiento reporta estas visitas como COMPLETADO, pero la cuenta no coincide con la del CRM "
             "(o en agendamiento está en cero). La app NO les cambió el estado: lo más probable es que la "
             "cuenta esté mal digitada en el CRM. Al corregirla, el siguiente ciclo las pasa a INSTALADO.")
    th = "".join(f'<th style="text-align:left;background:#f3f4f6;border-bottom:2px solid #d1d5db;'
                 f'padding:6px 10px;white-space:nowrap">{escape(t)}</th>' for _, t in COLUMNAS)
    trs = []
    for f in filas:
        celdas = []
        for c, _ in COLUMNAS:
            v = escape(str(f.get(c) or "—"))
            estilo = "border-bottom:1px solid #e5e7eb;padding:6px 10px"
            if c in ("cuenta_crm", "cuenta_agenda"):
                estilo += ";font-family:Consolas,monospace" + (";color:#b91c1c;font-weight:600" if c == "cuenta_agenda" else "")
            celdas.append(f'<td style="{estilo}">{v}</td>')
        trs.append("<tr>" + "".join(celdas) + "</tr>")
    html = (f'<div style="font-family:Segoe UI,Arial;font-size:14px;color:#111">'
            f'<h3 style="margin:0 0 8px">Ventas instaladas con la cuenta por revisar</h3>'
            f'<p style="margin:0 0 12px;max-width:760px">{escape(intro)}</p>'
            f'<table style="border-collapse:collapse;font-size:13px">{th}{"".join(trs)}</table></div>')
    texto = [intro, ""] + [" | ".join(f"{t}: {f.get(c) or '—'}" for c, t in COLUMNAS) for f in filas]
    return {"asunto": asunto, "html": html, "texto": "\n".join(texto)}


def enviar_pendientes(logger=None) -> int:
    """Envía en un solo correo los casos aún no avisados. Devuelve cuántos se avisaron (0 si no tocaba)."""
    cfg = notificador.config()
    if not cfg.get("alerta_cuenta_activo") or not cfg.get("alerta_cuenta_para"):
        return 0
    filas = pendientes()
    if not filas:
        return 0
    c = contenido(filas)
    try:
        notificador.enviar(c["asunto"], c["texto"], cfg["alerta_cuenta_para"], cfg,
                           cc=cfg.get("alerta_cuenta_cc"), html=c["html"])
    except Exception as e:
        # Quedan pendientes: se reintenta al terminar el próximo ciclo
        db.execute("UPDATE crm_notificaciones SET alerta_ultimo_error=%s WHERE id=1", (f"{e}"[:500],))
        log.warning("No se pudo enviar la alerta de cuentas: %s", e)
        if logger:
            logger(f"No se pudo enviar la alerta de cuentas por revisar: {e}")
        return 0
    ahora = datetime.now().replace(microsecond=0)
    ids = [f["id"] for f in filas]
    db.execute(f"UPDATE crm_alertas SET alertado_at=%s WHERE id IN ({','.join(['%s'] * len(ids))})", (ahora, *ids))
    db.execute("UPDATE crm_notificaciones SET alerta_ultimo_envio=%s, alerta_ultimo_error=NULL WHERE id=1", (ahora,))
    if logger:
        logger(f"Alerta enviada: {len(filas)} venta(s) instalada(s) con la cuenta por revisar")
    return len(filas)


def despues_del_ciclo(ciclo_id: int, logger=None) -> None:
    """Lo llama el ciclo al terminar: registra los casos y envía los nuevos. Nunca lanza."""
    try:
        nuevos = registrar(ciclo_id)
        if nuevos and logger:
            logger(f"{nuevos} caso(s) nuevo(s) de cuenta por revisar (visita COMPLETADO con otra cuenta)")
        enviar_pendientes(logger)
    except Exception as e:
        log.exception("Error en la alerta de cuentas")
        if logger:
            logger(f"Error en la alerta de cuentas por revisar: {e}")


def enviar_prueba(destinatario: str) -> dict:
    """Envía a un solo correo los casos pendientes (o los últimos si no hay), marcado [PRUEBA]. No marca nada."""
    filas = pendientes() or recientes(10)
    if not filas:
        raise ValueError("Todavía no hay casos de cuenta por revisar para mostrar en la prueba.")
    c = contenido(filas, prueba=True)
    notificador.enviar(c["asunto"], c["texto"], destinatario, html=c["html"])
    return c

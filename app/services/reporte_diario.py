"""Reporte de la mañana (el cierre del día está en cortes.py).

- Reporte: a la hora configurada se envía UNA vez el resumen del último corte
  (qué consulta las tomó, estado inicial -> estado final, cambios hechos por la app)
  con un Excel adjunto del detalle.
"""

import io
import json
import logging
from collections import Counter
from datetime import date, datetime
from html import escape

from .. import db
from . import notificador
from .cortes import cerrar_dia, cerrar_pendientes  # noqa: F401  (el cierre vive en cortes)

log = logging.getLogger("reporte")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
ASUNTO_DEFECTO = "Estados de ventas hogar {fecha}: {total} ventas, {cambiaron} cambiaron de estado"
VARIABLES = {"fecha": "día reportado (dd/mm/aaaa)", "total": "ventas tomadas",
             "cambiaron": "ventas con estado final distinto al inicial", "aplicados": "ventas cambiadas por la app",
             "propuestos": "cambios que la app propuso pero no aplicó (simulación)"}

COLUMNAS_EXCEL = [("venta_id", "Venta"), ("ot", "OT"), ("cuenta_crm", "Cuenta CRM"), ("negocio", "Negocio"),
                  ("fecha_venta", "Fecha venta"), ("fecha_agenda", "Fecha agenda"), ("consulta_nombre", "Consulta"),
                  ("estado_inicial", "Estado inicial"), ("estado_final_dia", "Estado final"),
                  ("estado_propuesto", "Propuesto por reglas"), ("estado_agenda", "Estado agendamiento"),
                  ("cambios_aplicados", "Cambios aplicados"), ("ultima_regla", "Regla"), ("ultimo_motivo", "Motivo"),
                  ("consultas_hechas", "Veces consultada"), ("primer_visto", "Primera consulta"),
                  ("ultimo_visto", "Última consulta"), ("historial_txt", "Actualizaciones")]


def dia_a_reportar(hoy: date) -> date | None:
    """Último corte antes de hoy."""
    r = db.one("SELECT MAX(fecha) f FROM crm_cortes WHERE fecha < %s", (hoy,))
    return r["f"] if r else None


# ── Contenido ─────────────────────────────────────────────────────────────────

def historial(f: dict) -> list[dict]:
    try:
        return json.loads(f.get("actualizaciones") or "[]")
    except ValueError:
        return []


def historial_txt(h: list[dict]) -> str:
    """Una línea por actualización: '08:10 agenda COMPLETADO -> INSTALADO (aplicado)'."""
    partes = []
    for e in h:
        hora = (e.get("hora") or "")[11:16]
        txt = f"{hora} agenda {e.get('agenda') or '—'}"
        if e.get("accion") == "cambiar":
            txt += f" → {e.get('propuesto')}" + (" (aplicado)" if e.get("aplicado") else " (propuesto)")
        elif e.get("accion") == "error":
            txt += f" error: {e.get('error') or ''}"
        else:
            txt += f" [{e.get('accion')}{': ' + e['regla'] if e.get('regla') else ''}]"
        partes.append(txt)
    return " | ".join(partes)


def filas_dia(fecha: date) -> list[dict]:
    filas = db.query("SELECT * FROM crm_ventas_dia WHERE fecha=%s ORDER BY consulta_nombre, venta_id", (fecha,))
    for f in filas:
        # Antes del cierre (día en curso) se usa el estado tras el último ciclo
        f["estado_final_dia"] = f["estado_final"] or f["estado_actual"]
        f["historial"] = historial(f)
        f["historial_txt"] = historial_txt(f["historial"])
    return filas


def resumen(filas: list[dict]) -> dict:
    """Cifras del día a partir de las filas de crm_ventas_dia (lógica pura)."""
    def final(f):
        return f.get("estado_final") or f.get("estado_actual")

    tot = {"cambiaron": 0, "aplicados": 0, "propuestos": 0}
    cambiaron, por_consulta = [], {}
    for f in filas:
        marcas = {
            "cambiaron": (final(f) or "") != (f.get("estado_inicial") or ""),
            "aplicados": int(f.get("cambios_aplicados") or 0) > 0,
            "propuestos": (not int(f.get("cambios_aplicados") or 0) and bool(f.get("estado_propuesto"))
                           and f.get("estado_propuesto") != f.get("estado_inicial")),
        }
        c = por_consulta.setdefault(f.get("consulta_nombre") or "(sin consulta)",
                                    {"total": 0, "cambiaron": 0, "aplicados": 0, "propuestos": 0})
        c["total"] += 1
        for k, v in marcas.items():
            c[k] += v
            tot[k] += v
        if marcas["cambiaron"]:
            cambiaron.append(f)
    transiciones = Counter((f.get("estado_inicial") or "—", final(f) or "—") for f in filas)
    return {"total": len(filas), **tot, "por_consulta": por_consulta,
            "transiciones": sorted(transiciones.items(), key=lambda x: (-x[1], x[0])),
            "lista_cambios": cambiaron, "cerrado": all(f.get("cerrado_at") for f in filas) if filas else False}


def excel(filas: list[dict]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Ventas del día")
    ws.append([t for _, t in COLUMNAS_EXCEL])
    for f in filas:
        ws.append([f.get(c) for c, _ in COLUMNAS_EXCEL])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _tabla(titulos: list[str], filas: list[list]) -> str:
    th = "".join(f'<th style="text-align:left;border-bottom:2px solid #ccc;padding:4px 8px">{escape(t)}</th>'
                 for t in titulos)
    trs = "".join("<tr>" + "".join(f'<td style="border-bottom:1px solid #eee;padding:4px 8px">{escape(str(c))}</td>'
                                   for c in fila) + "</tr>" for fila in filas)
    return f'<table style="border-collapse:collapse;font-family:Segoe UI,Arial;font-size:13px">{th}{trs}</table>'


def contenido(fecha: date, cfg: dict) -> dict:
    filas = filas_dia(fecha)
    r = resumen(filas)
    valores = {"fecha": fecha.strftime("%d/%m/%Y"), "total": r["total"], "cambiaron": r["cambiaron"],
               "aplicados": r["aplicados"], "propuestos": r["propuestos"]}
    asunto = notificador.formatear_asunto(cfg.get("reporte_asunto") or ASUNTO_DEFECTO, valores)

    texto = [f"Ventas de hogar tomadas del CRM el {valores['fecha']}: {r['total']}",
             f"Cambiaron de estado durante el día: {r['cambiaron']}",
             f"Cambiadas por la app: {r['aplicados']}"]
    if r["propuestos"]:
        texto.append(f"Cambios propuestos y no aplicados (simulación u omitidos): {r['propuestos']}")
    if not r["cerrado"]:
        texto.append("Nota: el día aún no está cerrado; el estado final es el del último ciclo.")

    partes = [f'<h3 style="font-family:Segoe UI,Arial">Estados de ventas hogar — {valores["fecha"]}</h3>',
              _tabla(["Ventas tomadas", "Cambiaron de estado", "Cambiadas por la app", "Propuestas sin aplicar"],
                     [[r["total"], r["cambiaron"], r["aplicados"], r["propuestos"]]])]
    if cfg.get("reporte_por_consulta", 1):
        partes += ['<h4 style="font-family:Segoe UI,Arial">Por consulta</h4>',
                   _tabla(["Consulta", "Ventas", "Cambiaron", "Por la app", "Propuestas"],
                          [[k, v["total"], v["cambiaron"], v["aplicados"], v["propuestos"]]
                           for k, v in r["por_consulta"].items()])]
        texto += ["", "Por consulta:"] + [f"  {k}: {v['total']} ventas, {v['cambiaron']} cambiaron"
                                          for k, v in r["por_consulta"].items()]
    if cfg.get("reporte_transiciones", 1):
        partes += ['<h4 style="font-family:Segoe UI,Arial">Estado inicial → estado final</h4>',
                   _tabla(["Estado inicial", "Estado final", "Ventas"], [[a, b, n] for (a, b), n in r["transiciones"]])]
        texto += ["", "Estado inicial -> final:"] + [f"  {a} -> {b}: {n}" for (a, b), n in r["transiciones"]]
    if cfg.get("reporte_detalle_cambios") and r["lista_cambios"]:
        partes += ['<h4 style="font-family:Segoe UI,Arial">Ventas que cambiaron</h4>',
                   _tabla(["Venta", "OT", "Consulta", "Inicial", "Final", "Regla"],
                          [[f["venta_id"], f["ot"], f.get("consulta_nombre") or "", f.get("estado_inicial") or "",
                            f["estado_final_dia"] or "", f.get("ultima_regla") or ""] for f in r["lista_cambios"][:500]])]
    if not r["cerrado"]:
        partes.append('<p style="color:#a60">El día aún no está cerrado: el estado final es el del último ciclo.</p>')

    adjuntos = [(f"ventas_dia_{fecha.isoformat()}.xlsx", excel(filas), XLSX)] if cfg.get("reporte_adjuntar", 1) else []
    return {"asunto": asunto, "texto": "\n".join(texto), "html": "".join(partes), "adjuntos": adjuntos,
            "resumen": r, "valores": valores}


# ── Envío ─────────────────────────────────────────────────────────────────────

def enviar(fecha: date, cfg: dict | None = None, destinatarios: str | None = None) -> dict:
    """Cierra el día si hace falta y envía el reporte. destinatarios: para pruebas (reemplaza Para/CC/CCO)."""
    cfg = cfg or notificador.config()
    if fecha < date.today():
        cerrar_dia(fecha)
    c = contenido(fecha, cfg)
    if destinatarios:
        notificador.enviar(c["asunto"], c["texto"], destinatarios, cfg, c["adjuntos"], html=c["html"])
    else:
        notificador.enviar(c["asunto"], c["texto"], cfg.get("reporte_para"), cfg, c["adjuntos"],
                           cc=cfg.get("reporte_cc"), cco=cfg.get("reporte_cco"), html=c["html"])
    return c


def toca_enviar(cfg: dict, ahora: datetime, hora) -> bool:
    if not cfg or not cfg.get("reporte_activo") or hora is None or ahora.time() < hora:
        return False
    dias = {d.strip() for d in (cfg.get("reporte_dias") or "").split(",") if d.strip()}
    if str(ahora.weekday()) not in dias:
        return False
    return not (cfg.get("reporte_ultimo") and cfg["reporte_ultimo"] >= ahora.date())


def programado(ahora: datetime) -> None:
    """Lo llama el programador. Envía una vez al día el último día aún no reportado."""
    from .scheduler import a_hora
    cfg = notificador.config()
    if not toca_enviar(cfg, ahora, a_hora(cfg.get("reporte_hora"))):
        return
    hoy = ahora.date()
    # Se marca antes de enviar: si falla no se reintenta cada 20 s (el error queda a la vista)
    db.execute("UPDATE crm_notificaciones SET reporte_ultimo=%s WHERE id=1", (hoy,))
    dia = dia_a_reportar(hoy)
    if not dia or (cfg.get("reporte_ultimo_dia") and dia <= cfg["reporte_ultimo_dia"]):
        log.info("Reporte de la mañana: no hay un día nuevo para reportar")
        return
    try:
        enviar(dia, cfg)
        db.execute("UPDATE crm_notificaciones SET reporte_ultimo_dia=%s, ultimo_envio=NOW(), ultimo_error=NULL "
                   "WHERE id=1", (dia,))
        db.execute("UPDATE crm_cortes SET reportado_at=NOW() WHERE fecha=%s", (dia,))
        log.info("Reporte de la mañana enviado (%s)", dia)
    except Exception as e:
        db.execute("UPDATE crm_notificaciones SET ultimo_error=%s WHERE id=1", (f"Reporte del {dia}: {e}"[:500],))
        log.warning("No se pudo enviar el reporte del %s: %s", dia, e)

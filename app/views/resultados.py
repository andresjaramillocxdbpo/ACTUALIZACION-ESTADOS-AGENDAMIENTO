"""Registro de decisiones (crm_resultados) con filtros y exportación CSV."""

import csv
import io
from datetime import timedelta

from flask import Blueprint, Response, render_template, request

from .. import db
from . import ACCIONES, REGLAS, paginar, parse_fecha, url_con

bp = Blueprint("resultados", __name__, url_prefix="/resultados")

COLUMNAS = ["creado_at", "ciclo_id", "venta_id", "ot", "cuenta_crm", "cuenta_agenda", "estado_crm", "estado_agenda",
            "resultado_visita", "fecha_programada", "franja", "tecnico", "accion", "estado_nuevo", "regla", "motivo",
            "aplicado", "error"]


def _filtros():
    a = request.args
    f = {"fecha": parse_fecha(a.get("fecha")), "ciclo_id": a.get("ciclo_id", "").strip(),
         "accion": a.get("accion", ""), "regla": a.get("regla", ""), "estado_nuevo": a.get("estado_nuevo", ""),
         "q": a.get("q", "").strip(), "aplicado": a.get("aplicado", "")}
    where, params = [], []
    if f["ciclo_id"].isdigit():
        where.append("r.ciclo_id=%s")
        params.append(int(f["ciclo_id"]))
    else:
        where.append("r.creado_at >= %s AND r.creado_at < %s")
        params += [f["fecha"], f["fecha"] + timedelta(days=1)]
    for campo in ("accion", "regla", "estado_nuevo"):
        if f[campo]:
            where.append(f"r.{campo}=%s")
            params.append(f[campo])
    if f["aplicado"] in ("0", "1"):
        where.append("r.aplicado=%s")
        params.append(int(f["aplicado"]))
    if f["q"]:
        where.append("(r.ot=%s OR r.venta_id=%s OR r.cuenta_crm=%s OR r.cuenta_agenda=%s)")
        params += [f["q"], int(f["q"]) if f["q"].isdigit() else -1, f["q"], f["q"]]
    return f, " AND ".join(where), params


@bp.get("/")
def index():
    f, where, params = _filtros()
    conteo = {c["accion"]: c["n"] for c in
              db.query(f"SELECT r.accion, COUNT(*) n FROM crm_resultados r WHERE {where} GROUP BY 1", params)}
    p = paginar(sum(conteo.values()))
    filas, opciones = db.multi(
        (f"SELECT r.*, c.modo FROM crm_resultados r JOIN crm_ciclos c ON c.id=r.ciclo_id WHERE {where} "
         f"ORDER BY r.id DESC LIMIT {p['por_pagina']} OFFSET {p['offset']}", params),
        ("""SELECT DISTINCT regla, estado_nuevo FROM crm_resultados
            WHERE creado_at >= CURDATE() - INTERVAL 30 DAY""", None),
    )
    reglas_op = sorted({o["regla"] for o in opciones if o["regla"]})
    estados_op = sorted({o["estado_nuevo"] for o in opciones if o["estado_nuevo"]})
    return render_template("resultados/index.html", f=f, filas=filas, conteo=conteo, p=p, url_con=url_con,
                           reglas_op=reglas_op, estados_op=estados_op, ACCIONES=ACCIONES, REGLAS=REGLAS)


@bp.get("/exportar")
def exportar():
    f, where, params = _filtros()
    filas = db.query(f"SELECT {', '.join('r.' + c for c in COLUMNAS)}, c.modo FROM crm_resultados r "
                     f"JOIN crm_ciclos c ON c.id=r.ciclo_id WHERE {where} ORDER BY r.id", params)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(COLUMNAS + ["modo"])
    for r in filas:
        w.writerow([r[c] for c in COLUMNAS + ["modo"]])
    nombre = f"resultados_{f['ciclo_id'] or f['fecha'].isoformat()}.csv"
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={nombre}"})

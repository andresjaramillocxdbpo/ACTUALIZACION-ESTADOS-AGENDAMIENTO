"""Ventas del día (crm_ventas_dia): qué se tomó, de qué consulta, estado inicial y final."""

import csv
import io
from datetime import date

from flask import Blueprint, Response, flash, g, redirect, render_template, request, url_for

from .. import auth, db, services
from ..services import cortes, reporte_diario
from . import REGLAS, paginar, parse_fecha, url_con

bp = Blueprint("ventas", __name__, url_prefix="/ventas-dia")


def _filtrar(filas: list[dict], a) -> tuple[list[dict], dict]:
    f = {"consulta": a.get("consulta", ""), "inicial": a.get("inicial", ""), "final": a.get("final", ""),
         "solo": a.get("solo", ""), "q": a.get("q", "").strip()}
    res = []
    for r in filas:
        if f["consulta"] and (r["consulta_nombre"] or "") != f["consulta"]:
            continue
        if f["inicial"] and (r["estado_inicial"] or "") != f["inicial"]:
            continue
        if f["final"] and (r["estado_final_dia"] or "") != f["final"]:
            continue
        if f["solo"] == "cambiaron" and (r["estado_final_dia"] or "") == (r["estado_inicial"] or ""):
            continue
        if f["solo"] == "aplicados" and not r["cambios_aplicados"]:
            continue
        if f["solo"] == "propuestos" and (not r["estado_propuesto"]
                                          or r["estado_propuesto"] == (r["estado_final_dia"] or "")):
            continue
        if f["q"] and f["q"] not in (str(r["venta_id"]), r["ot"], r["cuenta_crm"] or ""):
            continue
        res.append(r)
    return res, f


@bp.get("/")
def index():
    fecha = parse_fecha(request.args.get("fecha"))
    todas = reporte_diario.filas_dia(fecha)
    filas, f = _filtrar(todas, request.args)
    r = reporte_diario.resumen(todas)
    r["consultadas"] = sum(1 for x in todas if x["consultas_hechas"])
    dias = db.query("SELECT fecha, total n, cerrado_at IS NOT NULL cerrado FROM crm_cortes ORDER BY fecha DESC LIMIT 15")
    opciones = {"consulta": sorted({x["consulta_nombre"] or "" for x in todas}),
                "inicial": sorted({x["estado_inicial"] or "" for x in todas}),
                "final": sorted({x["estado_final_dia"] or "" for x in todas})}
    p = paginar(len(filas))
    return render_template("ventas/index.html", fecha=fecha, filas=filas[p["offset"]:p["offset"] + p["por_pagina"]],
                           p=p, url_con=url_con, REGLAS=REGLAS, r=r, f=f, opciones=opciones, dias=dias,
                           es_hoy=fecha >= date.today(), corte=cortes.corte(fecha))


@bp.get("/cortes")
def cortes_index():
    return render_template("ventas/cortes.html", cortes=cortes.lista(), hoy=date.today(),
                           corriendo=services.runner.corriendo)


@bp.post("/cortes/cargar")
def cargar():
    """(admin) Carga el corte de hoy: nuevo, agregar las ventas nuevas o reemplazarlo."""
    if g.user["rol"] != "admin":
        return redirect(url_for(".cortes_index"))
    modo = request.form.get("modo") if request.form.get("modo") in ("nuevo", "agregar", "reemplazar") else "nuevo"
    if modo == "reemplazar" and services.runner.corriendo:
        flash("Hay un ciclo en ejecución: espera a que termine para reemplazar el corte de hoy.", "warning")
        return redirect(url_for(".cortes_index"))
    try:
        res = cortes.cargar(date.today(), g.user["usuario"], modo)
    except Exception as e:
        flash(f"No se pudo cargar el corte: {e}", "danger")
        return redirect(url_for(".cortes_index"))
    if not res["cargado"]:
        flash(f"El corte de hoy ya estaba cargado ({res['total']} ventas).", "info")
    elif modo == "agregar":
        flash(f"Se agregaron {res['agregadas']} ventas al corte de hoy (total {res['total']}).", "success")
    else:
        flash(f"Corte de hoy cargado: {res['total']} ventas.", "success")
    auth.auditar("cortes.cargar", f"{modo}: {res['total']} ventas")
    return redirect(url_for(".cortes_index"))


@bp.post("/cortes/eliminar")
def eliminar():
    """(admin) Borra cortes: las ventas cargadas y, si se marca, los ciclos y resultados de esos días."""
    if g.user["rol"] != "admin":
        return redirect(url_for(".cortes_index"))
    hoy = date.today()
    if request.form.get("todos_pasados"):
        fechas = [r["fecha"] for r in db.query("SELECT fecha FROM crm_cortes WHERE fecha < %s", (hoy,))]
    else:
        fechas = sorted({parse_fecha(x) for x in request.form.getlist("fechas") if x})
    if hoy in fechas and services.runner.corriendo:
        flash("Hay un ciclo en ejecución: no se puede borrar el corte de hoy ahora.", "warning")
        return redirect(url_for(".cortes_index"))
    if not fechas:
        flash("No hay cortes para borrar.", "info")
        return redirect(url_for(".cortes_index"))
    res = cortes.eliminar(fechas, resultados=bool(request.form.get("resultados")))
    texto = ", ".join(f.strftime("%d/%m/%Y") for f in fechas[:10]) + ("…" if len(fechas) > 10 else "")
    flash(f"Cortes eliminados ({texto}): {res['ventas']} ventas cargadas"
          + (f", {res['ciclos']} ciclos con sus resultados" if request.form.get("resultados") else "") + ".", "success")
    auth.auditar("cortes.eliminar", f"{texto} · ventas {res['ventas']} · ciclos {res['ciclos']}")
    return redirect(url_for(".cortes_index"))


@bp.get("/exportar")
def exportar():
    fecha = parse_fecha(request.args.get("fecha"))
    filas, _ = _filtrar(reporte_diario.filas_dia(fecha), request.args)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([t for _, t in reporte_diario.COLUMNAS_EXCEL])
    for r in filas:
        w.writerow([r.get(c) for c, _ in reporte_diario.COLUMNAS_EXCEL])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=ventas_dia_{fecha.isoformat()}.csv"})


@bp.post("/cerrar")
def cerrar():
    """(admin) Vuelve a leer del CRM el estado final de un día anterior."""
    if g.user["rol"] != "admin":
        return redirect(url_for(".index"))
    fecha = parse_fecha(request.form.get("fecha"))
    if fecha >= date.today():
        flash("Solo se cierran días anteriores a hoy.", "warning")
    else:
        db.execute("UPDATE crm_ventas_dia SET cerrado_at=NULL WHERE fecha=%s", (fecha,))
        n = cortes.cerrar_dia(fecha)
        flash(f"Estado final actualizado desde el CRM para {n} ventas del {fecha:%d/%m/%Y}.", "success")
    return redirect(url_for(".index", fecha=fecha.isoformat()))

"""Panel: resumen del día en una sola ida a la base."""

from datetime import timedelta

from flask import Blueprint, render_template, request

from .. import db, services
from . import parse_fecha

bp = Blueprint("panel", __name__, url_prefix="/panel")


@bp.get("/")
def index():
    fecha = parse_fecha(request.args.get("fecha"))
    desde, hasta = fecha, fecha + timedelta(days=1)
    rango = "r.creado_at >= %s AND r.creado_at < %s"
    tot, por_destino, por_regla, ultimos, ultimo_ciclo, prog = db.multi(
        (f"""SELECT COUNT(DISTINCT r.ciclo_id) ciclos, SUM(r.accion='cambiar' AND r.aplicado=1) aplicados,
                    SUM(r.accion='cambiar' AND c.modo='simulacion') simulados,
                    SUM(r.accion='cambiar' AND c.modo='aplicar' AND r.aplicado=0) no_aplicados,
                    SUM(r.accion='error') errores
             FROM crm_resultados r JOIN crm_ciclos c ON c.id=r.ciclo_id WHERE {rango}""", (desde, hasta)),
        (f"""SELECT r.estado_crm, r.estado_nuevo, COUNT(*) n FROM crm_resultados r
             WHERE {rango} AND r.accion='cambiar' AND r.aplicado=1 GROUP BY 1, 2 ORDER BY n DESC""", (desde, hasta)),
        (f"""SELECT r.regla, r.accion, COUNT(*) n FROM crm_resultados r JOIN crm_ciclos c ON c.id=r.ciclo_id
             WHERE {rango} AND c.id = (SELECT MAX(id) FROM crm_ciclos WHERE inicio >= %s AND inicio < %s)
             GROUP BY 1, 2 ORDER BY n DESC""", (desde, hasta, desde, hasta)),
        (f"""SELECT r.* FROM crm_resultados r WHERE {rango} AND r.accion='cambiar' AND r.aplicado=1
             ORDER BY r.id DESC LIMIT 20""", (desde, hasta)),
        ("SELECT * FROM crm_ciclos ORDER BY id DESC LIMIT 1", None),
        ("SELECT * FROM crm_programacion WHERE id=1", None),
    )
    return render_template("panel/index.html", fecha=fecha, t=tot[0], por_destino=por_destino, por_regla=por_regla,
                           ultimos=ultimos, ultimo=ultimo_ciclo[0] if ultimo_ciclo else None, p=prog[0],
                           proximo=services.programador.proximo_ciclo(prog[0]))

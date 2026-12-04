"""Corte del día: las ventas que el bot trabaja se toman del CRM UNA sola vez al día.

- cargar(): corre las consultas activas y congela en crm_ventas_dia cada venta con sus
  datos y el estado con el que empieza el día. Los ciclos del día reconsultan en
  moduloagenda solo esas ventas (las que entren hoy al CRM se toman mañana).
- cerrar_dia(): después de medianoche fija el estado final leído del CRM.
- eliminar(): borra cortes pasados (ventas cargadas y, si se pide, ciclos y resultados).
"""

import json
import logging
import threading
from collections import Counter
from datetime import date, datetime

from .. import db
from . import crm, reglas

log = logging.getLogger("cortes")
_lock = threading.Lock()  # una sola carga a la vez (programador, ciclo o pantalla)

SQL_CARGA = """INSERT IGNORE INTO crm_ventas_dia (fecha, venta_id, ot, cuenta_crm, negocio, fecha_venta, fecha_agenda,
    consulta_id, consulta_nombre, estado_inicial, estado_inicial_id, agenda_inicial, cargado_at, estado_actual)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"""


def cargar_reglas() -> reglas.Config:
    fila = db.one("SELECT contenido FROM crm_reglas WHERE id=1")
    return reglas.Config.desde_dict(json.loads(fila["contenido"]))


def tomar_ventas(excluir_global: set[str], logger=None) -> tuple[list[dict], list[str]]:
    """Ejecuta las consultas activas (por orden) y une las ventas: si una venta sale en
    varias, queda con la primera. Devuelve (ventas, errores). Registra el total de cada consulta."""
    vistas: dict[int, dict] = {}
    errores = []
    for c in db.query("SELECT * FROM crm_consultas WHERE activo=1 ORDER BY orden, id"):
        try:
            filas = crm.ventas_consulta(c, excluir_global)
            nuevas = 0
            for v in filas:
                if v["id"] not in vistas:
                    vistas[v["id"]] = {**v, "consulta_id": c["id"], "consulta_nombre": c["nombre"]}
                    nuevas += 1
            db.execute("UPDATE crm_consultas SET ultima_ejecucion=NOW(), ultimo_total=%s, ultimo_error=NULL WHERE id=%s",
                       (len(filas), c["id"]))
            if logger:
                logger(f"Consulta '{c['nombre']}': {len(filas)} ventas ({nuevas} no tomadas por otra consulta)")
        except Exception as e:
            msg = f"{c['nombre']}: {e}"
            errores.append(msg)
            db.execute("UPDATE crm_consultas SET ultima_ejecucion=NOW(), ultimo_error=%s WHERE id=%s",
                       (str(e)[:500], c["id"]))
            if logger:
                logger(f"ERROR en la consulta {msg}")
    return list(vistas.values()), errores


def _txt(v, n):
    return (str(v)[:n] or None) if v not in (None, "") else None


def corte(fecha: date) -> dict | None:
    return db.one("SELECT * FROM crm_cortes WHERE fecha=%s", (fecha,))


def cargar(fecha: date, por: str, modo: str = "nuevo", logger=None) -> dict:
    """modo: 'nuevo' (solo si el día no tiene corte), 'agregar' (suma las ventas que ahora
    salen en las consultas sin tocar las ya cargadas) o 'reemplazar' (borra el corte del día
    y lo vuelve a tomar; se pierde el seguimiento de ese día).
    Devuelve {cargado: bool, total, agregadas}."""
    lg = logger or log.info
    with _lock:
        actual = corte(fecha)
        if actual and modo == "nuevo":
            return {"cargado": False, "total": actual["total"], "agregadas": 0}
        cfg = cargar_reglas()
        lg(f"Cargando el corte del {fecha:%d/%m/%Y} ({modo})")
        ventas, errores = tomar_ventas(cfg.excluir, lg)
        if errores and not ventas:
            raise RuntimeError("Ninguna consulta del CRM se pudo ejecutar: " + "; ".join(errores))
        ahora = datetime.now().replace(microsecond=0)
        filas = [(fecha, v["id"], v["ot"][:30], _txt(v.get("cuenta"), 30), _txt(v.get("negocio"), 100),
                  v.get("fecha_venta"), v.get("fecha_agenda"), v["consulta_id"], _txt(v["consulta_nombre"], 100),
                  _txt(v.get("estado"), 60), v.get("estado_id"), _txt(v.get("estado_agenda"), 80), ahora,
                  _txt(v.get("estado"), 60)) for v in ventas]
        por_consulta = Counter(v["consulta_nombre"] for v in ventas)
        with db.transaccion() as cur:
            if modo == "reemplazar":
                cur.execute("DELETE FROM crm_ventas_dia WHERE fecha=%s", (fecha,))
            agregadas = 0
            for i in range(0, len(filas), 1000):
                agregadas += cur.executemany(SQL_CARGA, filas[i:i + 1000]) or 0
            cur.execute("SELECT COUNT(*) n FROM crm_ventas_dia WHERE fecha=%s", (fecha,))
            total = cur.fetchone()["n"]
            detalle = json.dumps({"consultas": dict(por_consulta), "errores": errores,
                                  "ultima_carga": {"modo": modo, "por": por, "hora": ahora.isoformat(" "),
                                                   "agregadas": agregadas}}, ensure_ascii=False)
            if actual and modo == "agregar":
                cur.execute("UPDATE crm_cortes SET total=%s, detalle=%s WHERE fecha=%s", (total, detalle, fecha))
            else:
                cur.execute("""INSERT INTO crm_cortes (fecha, cargado_at, cargado_por, total, detalle) VALUES (%s,%s,%s,%s,%s)
                               ON DUPLICATE KEY UPDATE cargado_at=VALUES(cargado_at), cargado_por=VALUES(cargado_por),
                               total=VALUES(total), detalle=VALUES(detalle), cerrado_at=NULL, reportado_at=NULL""",
                            (fecha, ahora, por[:60], total, detalle))
        lg(f"Corte del {fecha:%d/%m/%Y}: {total} ventas" + (f" ({agregadas} agregadas)" if modo == "agregar" else "")
           + (f". Consultas con error: {'; '.join(errores)}" if errores else ""))
        return {"cargado": True, "total": total, "agregadas": agregadas}


# ── Cierre ────────────────────────────────────────────────────────────────────

def cerrar_dia(fecha: date) -> int:
    """Fija estado_final con el estado actual del CRM para las ventas del día aún sin cerrar."""
    ids = [r["venta_id"] for r in db.query(
        "SELECT venta_id FROM crm_ventas_dia WHERE fecha=%s AND cerrado_at IS NULL", (fecha,))]
    ahora = datetime.now().replace(microsecond=0)
    if ids:
        estados = crm.estados_actuales(ids)
        with db.cursor() as cur:
            cur.executemany("UPDATE crm_ventas_dia SET estado_final=%s, cerrado_at=%s WHERE fecha=%s AND venta_id=%s",
                            [(estados.get(i), ahora, fecha, i) for i in ids])
        log.info("Cierre del %s: %s ventas", fecha, len(ids))
    db.execute("UPDATE crm_cortes SET cerrado_at=%s WHERE fecha=%s AND cerrado_at IS NULL", (ahora, fecha))
    return len(ids)


def cerrar_pendientes(hoy: date) -> None:
    """Cierra los días anteriores a hoy que aún no se cerraron."""
    for r in db.query("""SELECT fecha FROM crm_cortes WHERE fecha < %s AND cerrado_at IS NULL
                         UNION SELECT DISTINCT fecha FROM crm_ventas_dia WHERE fecha < %s AND cerrado_at IS NULL
                         ORDER BY fecha""", (hoy, hoy)):
        cerrar_dia(r["fecha"])


# ── Listado y borrado ─────────────────────────────────────────────────────────

def lista(limite: int = 60) -> list[dict]:
    """Cortes con cuántas ventas, ciclos y resultados tiene cada día."""
    cortes = db.query("SELECT * FROM crm_cortes ORDER BY fecha DESC LIMIT %s", (limite,))
    if not cortes:
        return []
    fechas = [c["fecha"] for c in cortes]
    marcas = ",".join(["%s"] * len(fechas))
    ventas, ciclos = db.multi(
        (f"""SELECT fecha, COUNT(*) n, SUM(cambios_aplicados > 0) aplicadas,
                    SUM(COALESCE(estado_final, estado_actual, '') <> COALESCE(estado_inicial, '')) cambiaron
             FROM crm_ventas_dia WHERE fecha IN ({marcas}) GROUP BY fecha""", fechas),
        (f"""SELECT DATE(c.inicio) fecha, COUNT(DISTINCT c.id) ciclos, COUNT(r.id) resultados
             FROM crm_ciclos c LEFT JOIN crm_resultados r ON r.ciclo_id = c.id
             WHERE DATE(c.inicio) IN ({marcas}) GROUP BY DATE(c.inicio)""", fechas),
    )
    v = {r["fecha"]: r for r in ventas}
    ci = {r["fecha"]: r for r in ciclos}
    for c in cortes:
        c.update(ventas=int((v.get(c["fecha"]) or {}).get("n") or 0),
                 aplicadas=int((v.get(c["fecha"]) or {}).get("aplicadas") or 0),
                 cambiaron=int((v.get(c["fecha"]) or {}).get("cambiaron") or 0),
                 ciclos=int((ci.get(c["fecha"]) or {}).get("ciclos") or 0),
                 resultados=int((ci.get(c["fecha"]) or {}).get("resultados") or 0))
        try:
            c["detalle_json"] = json.loads(c["detalle"] or "{}")
        except ValueError:
            c["detalle_json"] = {}
    return cortes


def eliminar(fechas: list[date], resultados: bool = True) -> dict:
    """Borra el corte de esos días: ventas cargadas (crm_ventas_dia) y el corte. Con
    resultados=True también los ciclos de esos días (y en cascada ejecuciones y resultados).
    Nunca borra un ciclo en curso."""
    if not fechas:
        return {"ventas": 0, "ciclos": 0}
    marcas = ",".join(["%s"] * len(fechas))
    with db.transaccion() as cur:
        n_ventas = cur.execute(f"DELETE FROM crm_ventas_dia WHERE fecha IN ({marcas})", fechas)
        cur.execute(f"DELETE FROM crm_cortes WHERE fecha IN ({marcas})", fechas)
        n_ciclos = 0
        if resultados:
            n_ciclos = cur.execute(f"DELETE FROM crm_ciclos WHERE DATE(inicio) IN ({marcas}) "
                                   "AND estado <> 'corriendo'", fechas)
    log.info("Cortes eliminados %s: %s ventas, %s ciclos", fechas, n_ventas, n_ciclos)
    return {"ventas": n_ventas, "ciclos": n_ciclos}

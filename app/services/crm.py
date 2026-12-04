"""Lectura y escritura de ventas de hogar en el CRM (CRMConexiones).

Escritura:
- ventas_hogar: fk_estado_venta + columnas de agendamiento (estado_agenda,
  franja_agenda, resultado_de_la_visita, notas_agendamiento,
  fecha_actualizacion_agendamiento) y, cuando la venta queda INSTALADO,
  fecha_agenda = Fecha Programada de agendamiento.
- ventas_hogar_historial y log_cambios_ventas: igual que cuando un usuario
  edita la venta desde el CRM (mismo formato JSON, solo los campos que cambian;
  accion 'Actualización automática agendamiento'),
  firmado con `crm_usuario_id` (por defecto el usuario 1). Sin cambios no se escribe nada.

Cada UPDATE lleva `AND fk_estado_venta = <estado leído>`: si alguien cambió la
venta a mano mientras corría el ciclo, no se pisa (queda como no aplicada).
"""

import json
import re
from datetime import date, datetime, time, timedelta, timezone

from .. import db

LARGO = {"estado_agenda": 30, "franja_agenda": 30}
ACCION_LOG = "Actualización automática agendamiento"  # distingue los cambios del bot de las ediciones a mano
USUARIO_CRM_DEFECTO = 1  # usuarios.id = 1 (DIME AUTOMATIZACIÓN) firma los cambios si no se configura otro
CAMPOS_FECHA = {"fecha_venta": "Fecha de venta", "fecha_agenda": "Fecha de agenda"}

# Condición extra de una consulta: solo un fragmento de WHERE (además corre en transacción READ ONLY)
RE_PROHIBIDO = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|rename|grant|revoke|call|load|lock|unlock|"
    r"handler|set|union|sleep|benchmark|into\s+outfile|into\s+dumpfile)\b", re.IGNORECASE)


def lista_estados(texto: str | None) -> list[str]:
    return list(dict.fromkeys(e.strip().upper() for e in (texto or "").split(",") if e.strip()))


def validar_condicion(texto: str | None) -> str | None:
    """Limpia y valida la condición extra. Lanza ValueError si no es aceptable."""
    s = (texto or "").strip().rstrip(";").strip()
    if not s:
        return None
    sin_textos = re.sub(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"", "''", s)
    if re.search(r";|--|#|/\*", sin_textos):
        raise ValueError("La condición no puede tener ';' ni comentarios.")
    m = RE_PROHIBIDO.search(sin_textos)
    if m:
        raise ValueError(f"Palabra no permitida en la condición: {m.group(0).upper()}")
    if sin_textos.count("(") != sin_textos.count(")"):
        raise ValueError("Los paréntesis de la condición no cuadran.")
    return s


# Datos de una venta que usan el corte y los ciclos (alias vh, e, n también en la condición extra)
SQL_VENTA = """SELECT vh.id, TRIM(vh.orden_trabajo) AS ot, TRIM(vh.numero_cuenta) AS cuenta,
                      vh.fk_estado_venta AS estado_id, UPPER(TRIM(e.nombre)) AS estado,
                      vh.estado_agenda, vh.resultado_de_la_visita, vh.franja_agenda, vh.notas_agendamiento,
                      vh.fecha_venta, vh.fecha_agenda, n.nombre AS negocio
               FROM ventas_hogar vh
               LEFT JOIN estados e ON e.id = vh.fk_estado_venta
               LEFT JOIN negocios n ON n.id = vh.fk_negocio"""


def ventas_por_ids(venta_ids: list[int]) -> dict[int, dict]:
    """Datos actuales en el CRM de las ventas de un corte (los ciclos no vuelven a correr las consultas)."""
    res: dict[int, dict] = {}
    for i in range(0, len(venta_ids), 1000):
        lote = venta_ids[i:i + 1000]
        for r in db.crm_query(SQL_VENTA + f" WHERE vh.id IN ({','.join(['%s'] * len(lote))})", lote):
            res[r["id"]] = r
    return res


def sql_consulta(c: dict, excluir_global: set[str]) -> tuple[str, list]:
    """SELECT de ventas de hogar con OT para una fila de crm_consultas."""
    campo = c.get("campo_fecha") if c.get("campo_fecha") in CAMPOS_FECHA else "fecha_venta"
    sql = SQL_VENTA + f""" WHERE vh.orden_trabajo IS NOT NULL AND TRIM(vh.orden_trabajo) <> ''
                AND vh.{campo} >= CURDATE() - INTERVAL %s DAY"""
    params: list = [max(1, int(c.get("dias") or 60))]
    incluir = lista_estados(c.get("estados_incluir"))
    excluir = sorted(set(lista_estados(c.get("estados_excluir"))) | set(excluir_global))
    if incluir:
        sql += f" AND UPPER(TRIM(e.nombre)) IN ({','.join(['%s'] * len(incluir))})"
        params += incluir
    if excluir:
        sql += f" AND (e.nombre IS NULL OR UPPER(TRIM(e.nombre)) NOT IN ({','.join(['%s'] * len(excluir))}))"
        params += excluir
    cond = validar_condicion(c.get("condicion_extra"))
    if cond:
        sql += f" AND ({cond.replace('%', '%%')})"
    return sql + f" ORDER BY vh.{campo} DESC, vh.id DESC", params


def ventas_consulta(c: dict, excluir_global: set[str]) -> list[dict]:
    sql, params = sql_consulta(c, excluir_global)
    return db.crm_query(sql, params)


def estados_segmento(segmento: str) -> list[dict]:
    """Estados para elegir en las consultas: los del segmento más los que tienen ventas de hogar
    en los últimos 60 días (con su conteo)."""
    nombres = [r["nombre"] for r in db.crm_query(
        "SELECT DISTINCT UPPER(TRIM(nombre)) AS nombre FROM estados WHERE UPPER(segmento) = %s", (segmento.upper(),))]
    conteo = {r["nombre"]: r["n"] for r in db.crm_query(
        """SELECT UPPER(TRIM(e.nombre)) AS nombre, COUNT(*) AS n FROM ventas_hogar vh
           JOIN estados e ON e.id = vh.fk_estado_venta
           WHERE vh.fecha_venta >= CURDATE() - INTERVAL 60 DAY GROUP BY 1""")}
    todos = dict.fromkeys(list(conteo) + nombres)
    return sorted(({"nombre": n, "ventas_60d": int(conteo.get(n) or 0)} for n in todos),
                  key=lambda x: (-x["ventas_60d"], x["nombre"]))


def estados_actuales(venta_ids: list[int]) -> dict[int, str]:
    """{venta_id: NOMBRE del estado actual} leído del CRM, en lotes."""
    res: dict[int, str] = {}
    for i in range(0, len(venta_ids), 1000):
        lote = venta_ids[i:i + 1000]
        for r in db.crm_query(f"""SELECT vh.id, UPPER(TRIM(e.nombre)) AS estado FROM ventas_hogar vh
                                  LEFT JOIN estados e ON e.id = vh.fk_estado_venta
                                  WHERE vh.id IN ({','.join(['%s'] * len(lote))})""", lote):
            res[r["id"]] = r["estado"]
    return res


def ids_estados(segmento: str) -> dict[str, int]:
    """{NOMBRE: id} de la tabla estados para un segmento. Error si un nombre se repite."""
    filas = db.crm_query("SELECT id, UPPER(TRIM(nombre)) AS nombre, estado FROM estados WHERE UPPER(segmento)=%s",
                         (segmento.upper(),))
    res: dict[str, int] = {}
    for f in sorted(filas, key=lambda f: (not f["estado"], f["id"])):  # primero los activos
        res.setdefault(f["nombre"], f["id"])
    return res


def validar_destinos(destinos: list[str], ids: dict[str, int], segmento: str) -> list[str]:
    """Estados de destino de las reglas que no existen en el CRM para el segmento."""
    return [d for d in destinos if d not in ids]


def usuario_crm(usuario_id: int) -> dict | None:
    return (db.crm_query("SELECT id, nombre FROM usuarios WHERE id=%s", (int(usuario_id),)) or [None])[0]


def _info_agenda(a: dict | None) -> dict:
    a = a or {}
    return {"estado_agenda": (a.get("estado") or "")[:LARGO["estado_agenda"]] or None,
            "franja_agenda": (a.get("franja") or "")[:LARGO["franja_agenda"]] or None,
            "resultado_de_la_visita": a.get("resultado") or None,
            "notas_agendamiento": a.get("notas") or None}


CAMPOS_AGENDA = ("estado_agenda", "franja_agenda", "resultado_de_la_visita", "notas_agendamiento")
ZONA_CRM = timezone(timedelta(hours=-5))  # America/Bogota (sin horario de verano), la del servidor del CRM

# Cuando la venta queda en este estado, fecha_agenda del CRM toma la Fecha Programada de agendamiento
ESTADO_ACTUALIZA_FECHA_AGENDA = "INSTALADO"
RE_FECHA_AMD = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")   # 2026-12-05
RE_FECHA_DMA = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b")   # 05/12/2026
RE_FECHA_MES = re.compile(r"\b(\d{1,2})[-/. ]([A-Za-z]{3})[A-Za-z]*\.?[-/. ](\d{4})\b")  # 05-NOV-2026 (moduloagenda)
MESES = {m: i for i, ms in enumerate([("ENE", "JAN"), ("FEB",), ("MAR",), ("ABR", "APR"), ("MAY",), ("JUN",),
                                      ("JUL",), ("AGO", "AUG"), ("SEP", "SET"), ("OCT",), ("NOV",),
                                      ("DIC", "DEC")], start=1) for m in ms}


def fecha_agenda_desde(texto) -> date | None:
    """Fecha Programada de moduloagenda (texto, con o sin hora) -> date. None si no se reconoce.
    moduloagenda la trae como '05-NOV-2026'; también acepta 2026-11-05 y 05/11/2026."""
    s = str(texto or "")
    if m := RE_FECHA_MES.search(s):
        d, mes, a = m.group(1), MESES.get(m.group(2).upper()), m.group(3)
        if mes is None:
            return None
    elif m := RE_FECHA_AMD.search(s):
        a, mes, d = m.groups()
    elif m := RE_FECHA_DMA.search(s):
        d, mes, a = m.groups()
    else:
        return None
    try:
        return date(int(a), int(mes), int(d))
    except ValueError:
        return None


def iso_crm(fecha: datetime | None) -> str | None:
    """Fecha local del CRM -> texto como lo escribe el CRM en log_cambios_ventas: '2026-12-02T20:17:47.973Z'."""
    if fecha is None:
        return None
    utc = fecha.replace(tzinfo=ZONA_CRM).astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _vacio(v):
    return None if v is None or (isinstance(v, str) and not v.strip()) else v


def diferencias(actual: dict, estado_antes: str | None, estado_nuevo: str | None, agenda: dict | None) -> dict:
    """{campo: (antes, después)} de lo que de verdad cambia. Los datos de agendamiento vacíos
    no borran lo que ya tiene la venta. Lógica pura."""
    dif = {}
    if estado_nuevo and estado_nuevo != estado_antes:
        dif["estado_venta"] = (estado_antes, estado_nuevo)
    info = _info_agenda(agenda)
    for campo in CAMPOS_AGENDA:
        nuevo = _vacio(info[campo])
        if nuevo is not None and nuevo != _vacio(actual.get(campo)):
            dif[campo] = (actual.get(campo), nuevo)
    # Venta que queda INSTALADO: fecha_agenda = Fecha Programada de agendamiento (si se reconoce)
    if (estado_nuevo or estado_antes) == ESTADO_ACTUALIZA_FECHA_AGENDA:
        nueva = fecha_agenda_desde((agenda or {}).get("fecha_programada"))
        antes = actual.get("fecha_agenda")
        antes = antes.date() if isinstance(antes, datetime) else antes
        if nueva is not None and nueva != antes:
            dif["fecha_agenda"] = (antes, nueva)
    return dif


def valor_log(campo: str, valor, nuevo: bool):
    """Valor para el JSON de log_cambios_ventas con el formato del CRM. fecha_agenda: la anterior
    como '2026-12-06' y la nueva como medianoche de Bogotá en UTC, '2026-12-05T05:00:00.000Z'."""
    if isinstance(valor, date) and not isinstance(valor, datetime):
        return iso_crm(datetime.combine(valor, time())) if nuevo else valor.isoformat()
    return valor


def _json(d: dict) -> str:
    return json.dumps(d, ensure_ascii=False, separators=(",", ":"))  # igual que JSON.stringify del CRM


def aplicar(cambios: list[dict], crm_usuario_id: int) -> dict[int, str | None]:
    """Escribe en el CRM en UNA transacción, como lo hace el CRM al editar una venta:

    - ventas_hogar: solo si algo cambia (estado y/o datos de agendamiento) + fecha_actualizacion.
    - ventas_hogar_historial: una fila si cambia el estado.
    - log_cambios_ventas: accion ACCION_LOG con SOLO los campos que cambiaron (antes/después)
      y fecha_actualizacion, firmado por crm_usuario_id.
    Si nada cambia no se actualiza ni se registra nada.

    cambios: [{venta_id, estado_id_antes, estado_id_nuevo (None = solo datos de agenda),
               estado_antes, estado_nuevo, agenda: {...}, observacion}]
    Devuelve {venta_id: None si se aplicó (o no había nada que cambiar) | motivo si no}.
    """
    if not cambios:
        return {}
    res: dict[int, str | None] = {}
    ahora_dt = datetime.now()
    ahora = ahora_dt.replace(microsecond=0)
    ids = [c["venta_id"] for c in cambios]
    with db.crm_transaccion() as cur:
        cur.execute(f"""SELECT id, fk_estado_venta, fecha_actualizacion, fecha_agenda, {', '.join(CAMPOS_AGENDA)}
                        FROM ventas_hogar WHERE id IN ({','.join(['%s'] * len(ids))}) FOR UPDATE""", ids)
        actuales = {r["id"]: r for r in cur.fetchall()}
        upd, hist, logs = [], [], []
        for c in cambios:
            vid = c["venta_id"]
            actual = actuales.get(vid)
            if actual is None:
                res[vid] = "La venta ya no existe en el CRM."
                continue
            if actual["fk_estado_venta"] != c["estado_id_antes"]:
                res[vid] = "El estado de la venta cambió en el CRM durante el ciclo; no se tocó."
                continue
            res[vid] = None
            dif = diferencias(actual, c.get("estado_antes"), c.get("estado_nuevo") if c["estado_id_nuevo"] else None,
                              c.get("agenda"))
            if not dif:
                continue  # nada cambia: ni UPDATE ni log
            nuevo_id = c["estado_id_nuevo"] if "estado_venta" in dif else c["estado_id_antes"]
            agenda_cambia = any(k in dif for k in (*CAMPOS_AGENDA, "fecha_agenda"))
            valores = [dif[k][1] if k in dif else actual[k] for k in CAMPOS_AGENDA]
            fecha_agenda = dif["fecha_agenda"][1] if "fecha_agenda" in dif else actual["fecha_agenda"]
            upd.append((nuevo_id, *valores, fecha_agenda, ahora if agenda_cambia else None, ahora, vid,
                        c["estado_id_antes"]))
            if "estado_venta" in dif:
                hist.append((vid, crm_usuario_id, ahora, nuevo_id, (c.get("observacion") or "")[:1000]))
            antes = {k: valor_log(k, v[0], False) for k, v in dif.items()}
            despues = {k: valor_log(k, v[1], True) for k, v in dif.items()}
            antes["fecha_actualizacion"] = iso_crm(actual["fecha_actualizacion"])
            despues["fecha_actualizacion"] = iso_crm(ahora_dt)
            logs.append((crm_usuario_id, ACCION_LOG, _json(antes), _json(despues), ahora, vid))
        if upd:
            cur.executemany("""UPDATE ventas_hogar SET fk_estado_venta=%s, estado_agenda=%s, franja_agenda=%s,
                                      resultado_de_la_visita=%s, notas_agendamiento=%s, fecha_agenda=%s,
                                      fecha_actualizacion_agendamiento=COALESCE(%s, fecha_actualizacion_agendamiento),
                                      fecha_actualizacion=%s
                               WHERE id=%s AND fk_estado_venta=%s""", upd)
        if hist:
            cur.executemany("INSERT INTO ventas_hogar_historial (fk_venta, fk_usuario, fecha, fk_estado, observacion) "
                            "VALUES (%s,%s,%s,%s,%s)", hist)
        if logs:
            cur.executemany("INSERT INTO log_cambios_ventas (fk_usuario, accion, informacion_anterior, "
                            "informacion_nueva, fecha_hora, ventas_hogar) VALUES (%s,%s,%s,%s,%s,%s)", logs)
    return res


def agenda_difiere(venta: dict, agenda: dict | None) -> bool:
    """¿Los datos de agendamiento guardados en la venta están desactualizados?"""
    return bool(diferencias(venta, None, None, agenda))

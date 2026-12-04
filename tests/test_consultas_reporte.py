import pytest

from app.services import notificador
from app.services.crm import lista_estados, sql_consulta, validar_condicion
from datetime import datetime, timedelta

from app.services.reporte_diario import historial_txt, resumen
from app.services.scheduler import toca_ciclo, toca_corte


# ── Condición extra de las consultas ──────────────────────────────────────────

@pytest.mark.parametrize("cond", [
    "n.nombre = 'BOGOTA'",
    "vh.region IN ('CENTRO', 'NORTE') AND (vh.id > 10 OR vh.id < 5)",
    "n.nombre = 'DROP; -- nada'",          # palabras prohibidas dentro de un texto no cuentan
])
def test_condicion_valida(cond):
    assert validar_condicion(cond) == cond


@pytest.mark.parametrize("cond", [
    "1=1; DELETE FROM ventas_hogar",
    "1=1 -- comentario",
    "1=1 /* x */",
    "vh.id IN (SELECT 1 UNION SELECT 2)",
    "SLEEP(10)",
    "(vh.id = 1",
])
def test_condicion_invalida(cond):
    with pytest.raises(ValueError):
        validar_condicion(cond)


def test_condicion_vacia():
    assert validar_condicion("  ;") is None


# ── SQL de las consultas ──────────────────────────────────────────────────────

def test_sql_incluir_excluir_y_global():
    sql, params = sql_consulta({"campo_fecha": "fecha_agenda", "dias": 30, "estados_incluir": "agendado, rechazado",
                                "estados_excluir": "NO AGENDADO", "condicion_extra": "vh.id LIKE '1%'"},
                               {"INSTALADO"})
    assert "vh.fecha_agenda >=" in sql
    assert params[0] == 30
    assert "AGENDADO" in params and "RECHAZADO" in params
    assert "NO AGENDADO" in params and "INSTALADO" in params
    assert "LIKE '1%%'" in sql            # el % se escapa para PyMySQL


def test_sql_campo_invalido_usa_fecha_venta():
    sql, _ = sql_consulta({"campo_fecha": "id; drop", "dias": 0}, set())
    assert "vh.fecha_venta >=" in sql and "drop" not in sql


def test_lista_estados_normaliza():
    assert lista_estados(" agendado,AGENDADO , iniciado,") == ["AGENDADO", "INICIADO"]


# ── Resumen del reporte diario ────────────────────────────────────────────────

def _f(cons, ini, fin=None, actual=None, prop=None, aplic=0, cerrado=True):
    return {"consulta_nombre": cons, "estado_inicial": ini, "estado_final": fin, "estado_actual": actual,
            "estado_propuesto": prop, "cambios_aplicados": aplic, "cerrado_at": "x" if cerrado else None}


def test_resumen():
    filas = [
        _f("A", "AGENDADO", "INSTALADO", prop="INSTALADO", aplic=1),        # cambiada por la app
        _f("A", "AGENDADO", "AGENDADO", prop="NO INSTALADO"),               # propuesta sin aplicar
        _f("B", "RECHAZADO", "INSTALADO", prop="RECHAZADO"),                # cambió por fuera de la app
        _f("B", "INICIADO", None, actual="INICIADO", prop="INICIADO", cerrado=False),
    ]
    r = resumen(filas)
    assert (r["total"], r["cambiaron"], r["aplicados"], r["propuestos"]) == (4, 2, 1, 1)
    assert r["por_consulta"]["A"] == {"total": 2, "cambiaron": 1, "aplicados": 1, "propuestos": 1}
    assert r["por_consulta"]["B"]["cambiaron"] == 1
    assert dict(r["transiciones"])[("AGENDADO", "INSTALADO")] == 1
    assert r["cerrado"] is False


def test_resumen_vacio():
    r = resumen([])
    assert r["total"] == 0 and r["transiciones"] == [] and r["cerrado"] is False


def test_historial_txt():
    h = [{"hora": "2026-12-02 08:10:00", "agenda": "AGENDADO", "accion": "sin_cambio", "regla": "conversor"},
         {"hora": "2026-12-02 10:15:00", "agenda": "COMPLETADO", "accion": "cambiar", "propuesto": "INSTALADO", "aplicado": 1},
         {"hora": "2026-12-02 12:00:00", "agenda": None, "accion": "error", "error": "timeout"}]
    assert historial_txt(h) == ("08:10 agenda AGENDADO [sin_cambio: conversor] | "
                                "10:15 agenda COMPLETADO → INSTALADO (aplicado) | 12:00 agenda — error: timeout")


# ── Programador: corte del día y ciclos ───────────────────────────────────────

P = {"activo": 1, "dias": "0,1,2,3,4", "hora_corte": timedelta(hours=6, minutes=30),
     "hora_inicio": timedelta(hours=7), "hora_fin": timedelta(hours=19), "intervalo_min": 60, "ultimo_ciclo": None}


def test_toca_corte():
    lunes = datetime(2026, 11, 30)
    assert not toca_corte(P, lunes.replace(hour=6, minute=29))
    assert toca_corte(P, lunes.replace(hour=6, minute=30))
    assert not toca_corte(P, datetime(2026, 12, 5, 8))          # sábado no marcado
    assert not toca_corte({**P, "activo": 0}, lunes.replace(hour=8))


def test_toca_ciclo_intervalo():
    ahora = datetime(2026, 11, 30, 9)
    assert toca_ciclo(P, ahora)
    assert not toca_ciclo({**P, "ultimo_ciclo": ahora - timedelta(minutes=30)}, ahora)
    assert not toca_ciclo(P, ahora.replace(hour=20))


# ── Escritura en el CRM: solo lo que cambia ───────────────────────────────────

from datetime import date  # noqa: E402

from app.services.crm import diferencias, fecha_agenda_desde, iso_crm, valor_log  # noqa: E402


def test_diferencias_cambio_de_estado_y_agenda():
    actual = {"estado_agenda": "AGENDADO", "franja_agenda": "AM", "resultado_de_la_visita": None, "notas_agendamiento": "x"}
    d = diferencias(actual, "AGENDADO", "INSTALADO", {"estado": "COMPLETADO", "franja": "AM", "resultado": "OK", "notas": "x"})
    assert d == {"estado_venta": ("AGENDADO", "INSTALADO"), "estado_agenda": ("AGENDADO", "COMPLETADO"),
                 "resultado_de_la_visita": (None, "OK")}


def test_diferencias_sin_cambios_y_vacios_no_borran():
    actual = {"estado_agenda": "AGENDADO", "franja_agenda": "AM", "resultado_de_la_visita": "r", "notas_agendamiento": "n"}
    assert diferencias(actual, "AGENDADO", None, {"estado": "AGENDADO", "franja": "AM", "resultado": "r", "notas": "n"}) == {}
    assert diferencias(actual, "AGENDADO", None, None) == {}               # sin datos de agenda: no se borra nada
    assert diferencias(actual, "AGENDADO", "AGENDADO", {"estado": " "}) == {}


@pytest.mark.parametrize("texto, esperado", [
    ("05-NOV-2026", date(2026, 11, 5)),          # formato real de moduloagenda
    ("5-dic-2026", date(2026, 12, 5)),
    ("12-ENE-2027 08:00", date(2027, 1, 12)),
    ("01-AGO-2026", date(2026, 8, 1)), ("01-AUG-2026", date(2026, 8, 1)),
    ("05-XYZ-2026", None),
    ("2026-12-05", date(2026, 12, 5)),
    ("2026-12-05 08:00:00", date(2026, 12, 5)),
    ("05/12/2026", date(2026, 12, 5)),
    ("5-12-2026 14:30", date(2026, 12, 5)),
    ("", None), (None, None), ("sin fecha", None), ("31/02/2026", None),
])
def test_fecha_agenda_desde(texto, esperado):
    assert fecha_agenda_desde(texto) == esperado


def test_instalado_actualiza_fecha_agenda():
    actual = {"estado_agenda": "AGENDADO", "fecha_agenda": date(2026, 12, 6)}
    d = diferencias(actual, "AGENDADO", "INSTALADO", {"estado": "COMPLETADO", "fecha_programada": "2026-12-05"})
    assert d["fecha_agenda"] == (date(2026, 12, 6), date(2026, 12, 5))
    # misma fecha (aunque el CRM la devuelva como datetime): no cambia
    actual["fecha_agenda"] = datetime(2026, 12, 5)
    assert "fecha_agenda" not in diferencias(actual, "AGENDADO", "INSTALADO", {"fecha_programada": "05/12/2026"})
    # fecha no reconocida: no se toca
    assert "fecha_agenda" not in diferencias(actual, "AGENDADO", "INSTALADO", {"fecha_programada": "pendiente"})


def test_otro_estado_no_actualiza_fecha_agenda():
    actual = {"estado_agenda": "AGENDADO", "fecha_agenda": date(2026, 12, 6)}
    for nuevo in ("AGENDADO", "NO INSTALADO", None):
        d = diferencias(actual, "AGENDADO", nuevo, {"estado": "REPROGRAMADA", "fecha_programada": "2026-12-09"})
        assert "fecha_agenda" not in d


def test_valor_log_fecha_agenda_como_el_crm():
    assert valor_log("fecha_agenda", date(2026, 12, 6), False) == "2026-12-06"
    assert valor_log("fecha_agenda", date(2026, 12, 5), True) == "2026-12-05T05:00:00.000Z"
    assert valor_log("estado_agenda", "COMPLETADO", True) == "COMPLETADO"


def test_iso_crm():
    assert iso_crm(datetime(2026, 12, 2, 15, 17, 47, 973000)) == "2026-12-02T20:17:47.973Z"
    assert iso_crm(datetime(2026, 7, 1, 9, 8, 27)) == "2026-07-01T14:08:27.000Z"
    assert iso_crm(None) is None


# ── Notificador ───────────────────────────────────────────────────────────────

def test_validar_lista_correos():
    assert notificador.validar_lista("a@b.co; c@d.com  e@f.org", "Para") == "a@b.co, c@d.com, e@f.org"
    with pytest.raises(ValueError):
        notificador.validar_lista("a@b.co, malo", "Para")


def test_formatear_asunto_variable_desconocida():
    assert notificador.formatear_asunto("Reporte {fecha} {otra}", {"fecha": "01/12"}) == "Reporte 01/12 {otra}"

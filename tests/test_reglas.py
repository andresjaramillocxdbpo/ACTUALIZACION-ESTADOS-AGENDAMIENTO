import pytest

from app.services.reglas import CAMBIAR, OMITIR, SIN_CAMBIO, Config, cargar_semilla, decidir, normalizar_cuenta


@pytest.fixture
def cfg():
    return Config.desde_dict(cargar_semilla())


def ag(estado, cuenta="123456"):
    return {"estado": estado, "cuenta": cuenta}


def test_semilla_carga(cfg):
    assert cfg.excluir == {"INSTALADO", "PENDIENTE BACK", "PENDIENTE DIG", "RECUPERADA"}
    assert cfg.conversor["COMPLETADO"] == "INSTALADO"
    assert cfg.conversor["REPROGRAMADA"] == "AGENDADO"
    assert cfg.conversor["NO REALIZADO"] == "NO INSTALADO"
    assert "OT CANCELADA" in cfg.destinos and "NO ENCONTRADO AGENDAMIENTO" in cfg.destinos


@pytest.mark.parametrize("a,b", [("000123", "123"), (" 123-456 ", "123456"), ("0", ""), (None, ""), ("", "")])
def test_normalizar_cuenta(a, b):
    assert normalizar_cuenta(a) == b


@pytest.mark.parametrize("estado", ["INSTALADO", "PENDIENTE BACK", "pendiente dig", "RECUPERADA"])
def test_excluidos_no_se_tocan(cfg, estado):
    d = decidir(estado, "123456", ag("CANCELADA", "0"), cfg)
    assert d.accion == OMITIR and d.regla == "excluido"


def test_conversor(cfg):
    d = decidir("AGENDADO", "123456", ag("COMPLETADO"), cfg)
    assert (d.accion, d.estado_nuevo, d.regla) == (CAMBIAR, "INSTALADO", "conversor")
    assert decidir("NO AGENDADO", "123456", ag("REPROGRAMADA"), cfg).estado_nuevo == "AGENDADO"
    assert decidir("AGENDADO", "123456", ag("NO REALIZADO"), cfg).estado_nuevo == "NO INSTALADO"


def test_mismo_estado_sin_cambio(cfg):
    d = decidir("AGENDADO", "123456", ag("AGENDADO"), cfg)
    assert d.accion == SIN_CAMBIO and d.estado_nuevo == "AGENDADO"


def test_no_encontrado(cfg):
    d = decidir("AGENDADO", "123456", None, cfg)
    assert (d.accion, d.estado_nuevo) == (CAMBIAR, "NO ENCONTRADO AGENDAMIENTO")


def test_cuenta_cero_es_ot_cancelada(cfg):
    for cuenta in ("0", "000", ""):
        d = decidir("AGENDADO", "123456", ag("NO REALIZADO", cuenta), cfg)
        assert (d.estado_nuevo, d.regla) == ("OT CANCELADA", "cuenta_cero")


@pytest.mark.parametrize("cuenta_agenda", ["64209447", "0", ""])
def test_completado_con_cuenta_mala_se_omite_para_revisar(cfg, cuenta_agenda):
    """Visita COMPLETADO con cuenta distinta o en cero: no es OT CANCELADA; se omite y se alerta."""
    d = decidir("AGENDADO", "6420947", ag("COMPLETADO", cuenta_agenda), cfg)
    assert (d.accion, d.estado_nuevo, d.regla) == (OMITIR, "INSTALADO", "revisar_cuenta")
    assert "revisar la cuenta" in d.motivo


def test_revisar_cuenta_no_afecta_otros_estados(cfg):
    assert decidir("AGENDADO", "123456", ag("NO REALIZADO", "999999"), cfg).regla == "cuenta_distinta"
    assert decidir("AGENDADO", "123456", ag("CANCELADA", "0"), cfg).regla == "cuenta_cero"
    assert decidir("AGENDADO", "123456", ag("COMPLETADO", "123456"), cfg).estado_nuevo == "INSTALADO"


def test_revisar_cuenta_configurable(cfg):
    sin = Config.desde_dict({**cargar_semilla(), "revisar_cuenta": []})
    assert decidir("AGENDADO", "123456", ag("COMPLETADO", "999999"), sin).estado_nuevo == "OT CANCELADA"
    with pytest.raises(ValueError):
        Config.desde_dict({**cargar_semilla(), "revisar_cuenta": "COMPLETADO"})


def test_cuenta_distinta_es_ot_cancelada(cfg):
    d = decidir("AGENDADO", "123456", ag("CANCELADA", "999999"), cfg)
    assert (d.accion, d.estado_nuevo, d.regla) == (CAMBIAR, "OT CANCELADA", "cuenta_distinta")


def test_cuenta_con_ceros_a_la_izquierda_es_la_misma(cfg):
    d = decidir("AGENDADO", "00123456", ag("COMPLETADO", "123456"), cfg)
    assert d.estado_nuevo == "INSTALADO"


def test_cancelada_misma_cuenta_es_no_instalado(cfg):
    d = decidir("AGENDADO", "123456", ag("CANCELADA", "123456"), cfg)
    assert (d.accion, d.estado_nuevo, d.regla) == (CAMBIAR, "NO INSTALADO", "cancelada_misma_cuenta")


def test_cancelada_sin_cuenta_crm_se_omite(cfg):
    d = decidir("AGENDADO", "", ag("CANCELADA", "123456"), cfg)
    assert d.accion == OMITIR and d.regla == "sin_cuenta_crm"


def test_sin_cuenta_crm_usa_conversor(cfg):
    d = decidir("AGENDADO", None, ag("COMPLETADO", "123456"), cfg)
    assert d.estado_nuevo == "INSTALADO"


def test_estado_sin_conversion_se_omite(cfg):
    d = decidir("AGENDADO", "123456", ag("SUSPENDIDOS"), cfg)
    assert d.accion == OMITIR and d.regla == "sin_conversion"


def test_rechazado_solo_pasa_a_instalado(cfg):
    assert decidir("RECHAZADO", "123456", ag("COMPLETADO"), cfg).estado_nuevo == "INSTALADO"
    assert decidir("RECHAZADO", "123456", ag("COMPLETADO"), cfg).accion == CAMBIAR
    for caso in (ag("AGENDADO"), ag("NO REALIZADO"), ag("CANCELADA"), ag("NO REALIZADO", "0"), None):
        d = decidir("RECHAZADO", "123456", caso, cfg)
        assert d.accion == OMITIR and d.regla == "restringido", caso
    # COMPLETADO con la cuenta mala también se omite, pero para revisar la cuenta (y alertar)
    d = decidir("RECHAZADO", "123456", ag("COMPLETADO", "0"), cfg)
    assert d.accion == OMITIR and d.regla == "revisar_cuenta"


def test_ot_cancelada_solo_si_cancelada():
    datos = {**cargar_semilla(), "ot_cancelada_solo_si_cancelada": True}
    cfg = Config.desde_dict(datos)
    # cuenta distinta pero agendamiento COMPLETADO: con la opción activa manda el conversor
    assert decidir("AGENDADO", "123456", ag("COMPLETADO", "999"), cfg).estado_nuevo == "INSTALADO"
    assert decidir("AGENDADO", "123456", ag("CANCELADA", "999"), cfg).estado_nuevo == "OT CANCELADA"
    assert decidir("AGENDADO", "123456", ag("CANCELADA", "0"), cfg).estado_nuevo == "OT CANCELADA"
    assert decidir("AGENDADO", "123456", ag("CANCELADA", "123456"), cfg).estado_nuevo == "NO INSTALADO"


def test_estado_en_dos_destinos_es_error():
    with pytest.raises(ValueError, match="dos destinos"):
        Config.desde_dict({"estados a excluir": [], "conversor de estados": {"A": ["X"], "B": ["X"]}})

"""Reglas para decidir el nuevo estado de una venta de hogar.

Lógica pura (sin base de datos ni red): recibe la venta del CRM, lo que devolvió
moduloagenda y la configuración, y devuelve una Decision.

Orden de evaluación:
  1. Estado del CRM en "estados a excluir"            -> omitir (no se toca)
  2. La OT no aparece en moduloagenda                 -> NO ENCONTRADO AGENDAMIENTO
  3. Cuenta de agendamiento en cero                   -> OT CANCELADA
  4. Cuenta de agendamiento distinta a la del CRM     -> OT CANCELADA
     (salvo si agendamiento está en "revisar_cuenta", p. ej. COMPLETADO: se omite y se alerta)
  5. Misma cuenta y estado de agendamiento CANCELADA  -> NO INSTALADO
  6. Conversor de estados (estado agendamiento -> estado CRM)
  7. Restricción: una venta RECHAZADO solo puede pasar a INSTALADO
  8. Si el estado nuevo es igual al actual            -> sin cambio
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

CAMBIAR, SIN_CAMBIO, OMITIR = "cambiar", "sin_cambio", "omitir"

ARCHIVO_SEMILLA = Path(__file__).resolve().parents[2] / "estados_hohar.json"

# Valores por defecto de las reglas especiales (se pueden cambiar en la pantalla Reglas)
ESPECIALES_DEFECTO = {
    "estado_no_encontrado": "NO ENCONTRADO AGENDAMIENTO",
    "estado_ot_cancelada": "OT CANCELADA",
    "estado_no_instalado": "NO INSTALADO",
    "agenda_cancelada": "CANCELADA",
    # false: la regla de cuenta (cero o distinta) aplica con cualquier estado de agendamiento.
    # true: solo cuando agendamiento dice CANCELADA.
    "ot_cancelada_solo_si_cancelada": False,
    # Ventas en estos estados del CRM se consultan, pero solo pueden pasar a los estados permitidos
    "restringidos": {"RECHAZADO": ["INSTALADO"]},
    # Estados de agendamiento en los que una cuenta en cero o distinta NO es OT CANCELADA: la visita
    # se hizo y lo más probable es que la cuenta esté mal digitada en el CRM. Se omite la venta
    # (regla revisar_cuenta) y se avisa por la alerta de correo para que la corrijan a mano.
    "revisar_cuenta": ["COMPLETADO"],
    # Segmento de la tabla `estados` del CRM (los nombres se repiten entre segmentos)
    "segmento": "RESIDENCIAL",
}

RE_NO_DIGITO = re.compile(r"\D")


def _up(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().upper()


def normalizar_cuenta(valor) -> str:
    """Solo dígitos y sin ceros a la izquierda: '000123' == '123'; '0', '' y None -> ''."""
    return RE_NO_DIGITO.sub("", str(valor or "")).lstrip("0")


@dataclass
class Config:
    excluir: set[str]
    conversor: dict[str, str]              # estado agendamiento -> estado CRM
    estado_no_encontrado: str
    estado_ot_cancelada: str
    estado_no_instalado: str
    agenda_cancelada: str
    ot_cancelada_solo_si_cancelada: bool
    restringidos: dict[str, set[str]]
    segmento: str
    revisar_cuenta: set[str] = field(default_factory=set)  # estados de agenda: cuenta mala -> omitir y alertar
    destinos: list[str] = field(default_factory=list)  # todos los estados CRM que se pueden poner

    @classmethod
    def desde_dict(cls, d: dict) -> "Config":
        """Acepta el formato de estados_hohar.json ("estados a excluir", "conversor de estados")
        más las claves opcionales de ESPECIALES_DEFECTO. Lanza ValueError si algo no cuadra."""
        if not isinstance(d, dict):
            raise ValueError("La configuración debe ser un objeto JSON.")
        excluir = d.get("estados a excluir", [])
        conv = d.get("conversor de estados", {})
        if not isinstance(excluir, list) or not isinstance(conv, dict):
            raise ValueError('"estados a excluir" debe ser una lista y "conversor de estados" un objeto.')
        esp = {**ESPECIALES_DEFECTO, **{k: v for k, v in d.items() if k in ESPECIALES_DEFECTO}}

        inverso: dict[str, str] = {}
        for destino, origenes in conv.items():
            if not isinstance(origenes, list):
                raise ValueError(f'En el conversor, "{destino}" debe tener una lista de estados de agendamiento.')
            for o in origenes:
                o = _up(o)
                if o in inverso and inverso[o] != _up(destino):
                    raise ValueError(f'El estado de agendamiento "{o}" está en dos destinos: '
                                     f'"{inverso[o]}" y "{_up(destino)}".')
                inverso[o] = _up(destino)

        restringidos = esp["restringidos"]
        if not isinstance(restringidos, dict) or not all(isinstance(v, list) for v in restringidos.values()):
            raise ValueError('"restringidos" debe ser un objeto {estado CRM: [estados permitidos]}.')
        if not isinstance(esp["revisar_cuenta"], list):
            raise ValueError('"revisar_cuenta" debe ser una lista de estados de agendamiento.')

        cfg = cls(
            excluir={_up(e) for e in excluir if _up(e)},
            conversor=inverso,
            estado_no_encontrado=_up(esp["estado_no_encontrado"]),
            estado_ot_cancelada=_up(esp["estado_ot_cancelada"]),
            estado_no_instalado=_up(esp["estado_no_instalado"]),
            agenda_cancelada=_up(esp["agenda_cancelada"]),
            ot_cancelada_solo_si_cancelada=bool(esp["ot_cancelada_solo_si_cancelada"]),
            restringidos={_up(k): {_up(x) for x in v} for k, v in restringidos.items()},
            segmento=_up(esp["segmento"]),
            revisar_cuenta={_up(x) for x in esp["revisar_cuenta"] if _up(x)},
        )
        cfg.destinos = sorted({_up(k) for k in conv} | set(inverso.values())
                              | {cfg.estado_no_encontrado, cfg.estado_ot_cancelada, cfg.estado_no_instalado})
        return cfg


def cargar_semilla() -> dict:
    """Contenido de estados_hohar.json (valores iniciales de las reglas)."""
    return json.loads(ARCHIVO_SEMILLA.read_text(encoding="utf-8"))


@dataclass
class Decision:
    accion: str                 # cambiar | sin_cambio | omitir
    estado_nuevo: str | None    # estado CRM que corresponde (aunque se omita)
    regla: str                  # identificador corto de la regla aplicada
    motivo: str                 # explicación legible


def decidir(estado_crm: str, cuenta_crm, agenda: dict | None, cfg: Config) -> Decision:
    """
    estado_crm: nombre del estado actual de la venta en el CRM.
    cuenta_crm: numero_cuenta de la venta en el CRM.
    agenda: None si moduloagenda no encontró la OT; si no, {"estado": ..., "cuenta": ...}.
    """
    actual = _up(estado_crm)
    if actual in cfg.excluir:
        return Decision(OMITIR, None, "excluido", f"Estado del CRM '{actual}' está en estados a excluir.")

    if agenda is None:
        nuevo, regla, motivo = cfg.estado_no_encontrado, "no_encontrado", "La OT no aparece en moduloagenda."
    else:
        estado_ag = _up(agenda.get("estado"))
        c_crm, c_ag = normalizar_cuenta(cuenta_crm), normalizar_cuenta(agenda.get("cuenta"))
        aplica_cuenta = not cfg.ot_cancelada_solo_si_cancelada or estado_ag == cfg.agenda_cancelada
        cuenta_mala = not c_ag or (c_crm and c_ag != c_crm)
        if aplica_cuenta and cuenta_mala and estado_ag in cfg.revisar_cuenta:
            # Visita hecha con otra cuenta: no se cancela; se omite para que corrijan la cuenta en el CRM
            return Decision(OMITIR, cfg.conversor.get(estado_ag), "revisar_cuenta",
                            f"Agendamiento dice {estado_ag} pero la cuenta no coincide "
                            f"(CRM {c_crm or 'vacía'}, agendamiento {c_ag or '0'}): revisar la cuenta en el CRM.")
        if aplica_cuenta and not c_ag:
            nuevo, regla, motivo = cfg.estado_ot_cancelada, "cuenta_cero", "La cuenta en agendamiento está en cero."
        elif aplica_cuenta and c_crm and c_ag != c_crm:
            nuevo, regla, motivo = (cfg.estado_ot_cancelada, "cuenta_distinta",
                                    f"Cuenta en agendamiento ({c_ag}) distinta a la del CRM ({c_crm}).")
        elif estado_ag == cfg.agenda_cancelada:
            # Aquí la cuenta de agendamiento no está en cero (se trató arriba): falta confirmar que sea la misma
            if not c_crm:
                return Decision(OMITIR, None, "sin_cuenta_crm",
                                "Agendamiento dice CANCELADA pero la venta no tiene cuenta en el CRM para comparar.")
            nuevo, regla, motivo = (cfg.estado_no_instalado, "cancelada_misma_cuenta",
                                    "Misma cuenta en CRM y agendamiento, y agendamiento dice CANCELADA.")
        elif not estado_ag:
            return Decision(OMITIR, None, "sin_estado", "moduloagenda no trae estado para la OT.")
        elif estado_ag in cfg.conversor:
            nuevo, regla, motivo = (cfg.conversor[estado_ag], "conversor",
                                    f"Agendamiento '{estado_ag}' equivale a '{cfg.conversor[estado_ag]}'.")
        else:
            return Decision(OMITIR, None, "sin_conversion",
                            f"El estado de agendamiento '{estado_ag}' no está en el conversor.")

    permitidos = cfg.restringidos.get(actual)
    if permitidos is not None and nuevo not in permitidos:
        return Decision(OMITIR, nuevo, "restringido",
                        f"Una venta en '{actual}' solo puede pasar a {', '.join(sorted(permitidos))} "
                        f"(correspondería '{nuevo}').")
    if nuevo == actual:
        return Decision(SIN_CAMBIO, nuevo, regla, motivo)
    return Decision(CAMBIAR, nuevo, regla, motivo)

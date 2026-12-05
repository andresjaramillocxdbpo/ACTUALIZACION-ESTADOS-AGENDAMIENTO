from datetime import date

from flask import request, url_for

POR_PAGINA = 100

# Nombres legibles para las tablas
ACCIONES = {"cambiar": "Cambia", "sin_cambio": "Sin cambio", "omitir": "Omitida", "error": "Error"}
REGLAS = {"conversor": "Conversor", "cuenta_cero": "Cuenta en cero", "cuenta_distinta": "Cuenta distinta",
          "cancelada_misma_cuenta": "Cancelada, misma cuenta", "revisar_cuenta": "Revisar cuenta", "no_encontrado": "OT no encontrada",
          "restringido": "Restringido", "excluido": "Estado excluido", "sin_estado": "Sin estado en agenda",
          "sin_conversion": "Sin conversión", "sin_cuenta_crm": "Sin cuenta en CRM"}


def parse_fecha(valor: str | None) -> date:
    try:
        return date.fromisoformat(valor) if valor else date.today()
    except ValueError:
        return date.today()


def paginar(total: int, por_pagina: int = POR_PAGINA) -> dict:
    """Página pedida en ?pagina= (acotada) con lo necesario para la plantilla."""
    paginas = max(1, -(-total // por_pagina))
    try:
        pagina = min(max(1, int(request.args.get("pagina", 1))), paginas)
    except ValueError:
        pagina = 1
    return {"pagina": pagina, "paginas": paginas, "total": total, "por_pagina": por_pagina,
            "offset": (pagina - 1) * por_pagina}


def url_con(**cambios) -> str:
    """URL de la vista actual conservando sus filtros, con los cambios dados (None quita el parámetro)."""
    args = {k: v for k, v in request.args.items() if v != ""}
    args.update(cambios)
    return url_for(request.endpoint, **{k: v for k, v in args.items() if v is not None})

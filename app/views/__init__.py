from datetime import date


def parse_fecha(valor: str | None) -> date:
    try:
        return date.fromisoformat(valor) if valor else date.today()
    except ValueError:
        return date.today()

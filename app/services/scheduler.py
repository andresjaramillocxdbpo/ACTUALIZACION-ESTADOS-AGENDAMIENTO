"""Programador interno: un hilo que cada 20 s revisa, en este orden:
- cierre de los días anteriores (estado final de cada venta del corte, leído del CRM);
- reporte de la mañana (una vez al día, a la hora y en los días configurados);
- inicio del día: a la hora de corte (programación activa y día marcado) carga el corte
  de hoy: las consultas al CRM corren una sola vez al día;
- si toca un ciclo (programación activa, día y hora dentro de la ventana, intervalo cumplido),
  con los usuarios activos: reconsulta las ventas del corte;
- de madrugada, borrar el registro más viejo que la retención."""

import logging
import threading
import time
from datetime import date, datetime, time as dtime, timedelta

from .. import db
from . import cortes, reporte_diario

log = logging.getLogger("scheduler")


def a_hora(valor) -> dtime | None:
    """MySQL TIME llega como timedelta en PyMySQL."""
    if valor is None:
        return None
    if isinstance(valor, dtime):
        return valor
    s = int(valor.total_seconds()) % 86400
    return dtime(s // 3600, (s % 3600) // 60, s % 60)


def dia_habil(p: dict | None, ahora: datetime) -> bool:
    if not p or not p["activo"]:
        return False
    return str(ahora.weekday()) in {d.strip() for d in (p["dias"] or "").split(",") if d.strip()}


def toca_corte(p: dict | None, ahora: datetime) -> bool:
    """Hora de cargar el corte del día (si aún no existe)."""
    return dia_habil(p, ahora) and ahora.time() >= (a_hora(p.get("hora_corte")) or dtime(6, 30))


def toca_ciclo(p: dict | None, ahora: datetime) -> bool:
    if not dia_habil(p, ahora):
        return False
    if not (a_hora(p["hora_inicio"]) <= ahora.time() <= a_hora(p["hora_fin"])):
        return False
    ultimo = p["ultimo_ciclo"]
    return not (ultimo and ahora - ultimo < timedelta(minutes=max(1, int(p["intervalo_min"]))))


class Programador(threading.Thread):
    INTERVALO = 20

    def __init__(self, runner):
        super().__init__(daemon=True, name="programador")
        self.runner = runner
        self.ultimo_chequeo = None
        self.ultimo_error = None
        self._fallo_corte = None  # (fecha, monotonic) del último intento fallido de cargar el corte

    def run(self):
        time.sleep(5)
        while True:
            try:
                self.ultimo_error = None
                self.tick()  # puede dejar ultimo_error si falló el cierre o el reporte
            except Exception as e:
                self.ultimo_error = str(e)
                log.exception("Error en el programador")
            self.ultimo_chequeo = datetime.now()
            time.sleep(self.INTERVALO)

    def tick(self):
        ahora = datetime.now()
        p = db.one("SELECT * FROM crm_programacion WHERE id=1")
        self._limpieza(p, ahora, date.today())
        # Primero el cierre de días anteriores y el reporte de la mañana; cada uno por separado
        # para que una falla del CRM o del correo no impida el ciclo.
        for tarea, nombre in ((lambda: cortes.cerrar_pendientes(ahora.date()), "cierre del día"),
                              (lambda: reporte_diario.programado(ahora), "reporte de la mañana"),
                              (lambda: self._corte(p, ahora), "corte del día")):
            try:
                tarea()
            except Exception as e:
                self.ultimo_error = f"{nombre}: {e}"
                log.exception("Error en %s", nombre)
        if not self.runner.corriendo and toca_ciclo(p, ahora):
            self.runner.iniciar("programado")

    def _corte(self, p: dict | None, ahora: datetime):
        """Carga el corte de hoy a la hora de corte. Si falla (CRM caído) reintenta cada 10 min;
        igual el primer ciclo del día lo intenta por su cuenta."""
        hoy = ahora.date()
        if not toca_corte(p, ahora) or self.runner.corriendo or cortes.corte(hoy):
            return
        if self._fallo_corte and self._fallo_corte[0] == hoy and time.monotonic() - self._fallo_corte[1] < 600:
            self.ultimo_error = f"corte del día: {self._fallo_corte[2]} (se reintenta cada 10 min)"
            return
        try:
            cortes.cargar(hoy, "programador")
            self._fallo_corte = None
        except Exception as e:
            self._fallo_corte = (hoy, time.monotonic(), str(e)[:300])
            raise

    @staticmethod
    def _limpieza(p: dict | None, ahora: datetime, hoy: date):
        if not p or int(p.get("retencion_dias") or 0) <= 0 or ahora.hour < 1:
            return
        if p.get("ultima_limpieza") and p["ultima_limpieza"] >= hoy:
            return
        db.execute("UPDATE crm_programacion SET ultima_limpieza=%s WHERE id=1", (hoy,))
        limite = hoy - timedelta(days=int(p["retencion_dias"]))
        # crm_resultados y crm_ejecuciones se borran en cascada con su ciclo
        n = db.execute("DELETE FROM crm_ciclos WHERE inicio < %s AND estado <> 'corriendo'", (limite,))
        db.execute("DELETE FROM crm_auditoria WHERE fecha < %s", (limite,))
        db.execute("DELETE FROM crm_ventas_dia WHERE fecha < %s", (limite,))
        db.execute("DELETE FROM crm_cortes WHERE fecha < %s", (limite,))
        db.execute("DELETE FROM crm_alertas WHERE detectada_at < %s AND alertado_at IS NOT NULL", (limite,))
        log.info("Limpieza: %s ciclos anteriores a %s borrados", n, limite)

    def proximo_ciclo(self, p: dict | None = None) -> str | None:
        p = p or db.one("SELECT * FROM crm_programacion WHERE id=1")
        if not p or not p["activo"]:
            return None
        base = (p["ultimo_ciclo"] + timedelta(minutes=int(p["intervalo_min"]))) if p["ultimo_ciclo"] else datetime.now()
        ini, fin = a_hora(p["hora_inicio"]), a_hora(p["hora_fin"])
        dias = {int(d) for d in (p["dias"] or "").split(",") if d.strip().isdigit()}
        cand = max(base, datetime.now())
        for _ in range(8):
            if cand.weekday() in dias:
                if cand.time() < ini:
                    cand = datetime.combine(cand.date(), ini)
                if cand.time() <= fin:
                    return cand.strftime("%Y-%m-%d %H:%M")
            cand = datetime.combine(cand.date() + timedelta(days=1), ini)
        return None

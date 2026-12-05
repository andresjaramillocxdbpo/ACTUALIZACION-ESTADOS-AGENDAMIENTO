"""Ciclo de actualización de estados de ventas de hogar.

1. Lee las reglas (crm_reglas) y resuelve los ids de los estados destino en el CRM.
2. Toma las ventas del CORTE del día (crm_ventas_dia; si aún no existe, lo carga:
   las consultas corren una sola vez al día). Relee su estado actual en el CRM,
   descarta las que ya quedaron en un estado excluido y agrupa por OT.
3. Inicia sesión en moduloagenda con los usuarios activos de crm_usuarios
   (uno tras otro; cada uno empieza a consultar apenas entra).
4. Por cada OT consultada decide, venta por venta, con reglas.decidir().
5. El Escritor, en lotes: si el modo es 'aplicar' escribe en el CRM, y siempre
   deja el registro de cada decisión en crm_resultados y el seguimiento en crm_ventas_dia.
"""

import logging
import queue
import threading
import time
from collections import Counter, deque
from datetime import date, datetime

import requests

from .. import crypto, db
from . import alertas, correo, cortes, crm, reglas
from .agendamiento import Agendamiento, get_respuesta
from .cortes import cargar_reglas, tomar_ventas  # noqa: F401  (se usan desde otras partes)

log = logging.getLogger("ciclo")

SIN_DATOS = "moduloagenda no devolvió datos para la OT"
MAPEO = {"No. Cuenta:": "cuenta", "Estado Visita:": "estado", "Fecha Programada :": "fecha_programada",
         "Resultado de la Visita :": "resultado", "Franja Suscriptor :": "franja",
         "Nombre del Técnico :": "tecnico", "Notas :": "notas"}
PAUSAS_REINTENTO_S = [10, 20, 40, 60, 90, 120]
_SATURACION = ("timed out", "timeout", "502", "503", "504", "bad gateway", "service unavailable",
               "connection aborted", "connection reset", "max retries", "connectionerror",
               "remote end closed", "ssl")


def es_saturacion(msg: str) -> bool:
    m = (msg or "").lower()
    return any(x in m for x in _SATURACION)


def ventas_del_corte(fecha: date, excluir: set[str], logger=None) -> tuple[list[dict], dict]:
    """Ventas del corte con sus datos ACTUALES del CRM. Se descartan las que ya no existen
    o que ya quedaron en un estado excluido (p. ej. INSTALADO): no hace falta reconsultarlas."""
    ids = [r["venta_id"] for r in db.query("SELECT venta_id FROM crm_ventas_dia WHERE fecha=%s", (fecha,))]
    actuales = crm.ventas_por_ids(ids)
    ventas, fuera = [], Counter()
    for i in ids:
        v = actuales.get(i)
        if v is None:
            fuera["ya no existe en el CRM"] += 1
        elif not (v.get("ot") or "").strip():
            fuera["quedó sin OT"] += 1
        elif v["estado"] in excluir:
            fuera[f"ya en {v['estado']}"] += 1
        else:
            ventas.append(v)
    if logger and fuera:
        logger("No se reconsultan: " + ", ".join(f"{n} {k}" for k, n in fuera.most_common()))
    return ventas, dict(fuera)


class Limitador:
    """Consultas simultáneas por usuario, adaptativo (igual que en aut_agendamiento):
    ante saturación baja un hilo; tras SUBIR_TRAS éxitos seguidos sube uno."""

    SUBIR_TRAS = 20
    ESPERA_BAJAR_S = 15

    def __init__(self, maximo: int, logger=None):
        self.maximo = max(1, int(maximo))
        self.limite = self.maximo
        self.activos = 0
        self.racha = 0
        self.logger = logger
        self.cond = threading.Condition()
        self.ultimo_bajon = 0.0

    def entrar(self, cancelar: threading.Event):
        with self.cond:
            while self.activos >= self.limite and not cancelar.is_set():
                self.cond.wait(1)
            self.activos += 1

    def salir(self, exito: bool, saturado: bool):
        cambio = None
        with self.cond:
            self.activos -= 1
            if saturado:
                self.racha = 0
                if self.limite > 1 and time.monotonic() - self.ultimo_bajon >= self.ESPERA_BAJAR_S:
                    self.ultimo_bajon = time.monotonic()
                    self.limite -= 1
                    cambio = f"moduloagenda saturado: baja a {self.limite} consulta(s) simultánea(s)"
            elif exito:
                self.racha += 1
                if self.racha >= self.SUBIR_TRAS and self.limite < self.maximo:
                    self.limite += 1
                    self.racha = 0
                    cambio = f"moduloagenda responde bien: sube a {self.limite} consulta(s) simultánea(s)"
            self.cond.notify_all()
        if cambio and self.logger:
            self.logger(cambio)


SQL_RESULTADO = """INSERT INTO crm_resultados (ciclo_id, venta_id, ot, cuenta_crm, cuenta_agenda, estado_crm,
    estado_agenda, resultado_visita, fecha_programada, franja, tecnico, accion, estado_nuevo, regla, motivo,
    aplicado, error, creado_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"""


# Seguimiento de la venta en el corte del día (la fila la creó la carga del corte con el
# estado inicial). `actualizaciones` (JSON) suma una entrada solo cuando cambia lo visto o
# decidido respecto a la anterior (ultima_firma): MariaDB evalúa los SET de izquierda a
# derecha, así que la comparación usa la firma vieja antes de reemplazarla.
SQL_DIA = """UPDATE crm_ventas_dia SET
    actualizaciones = IF(ultima_firma <=> %s, actualizaciones,
        JSON_ARRAY_APPEND(COALESCE(actualizaciones, JSON_ARRAY()), '$',
            JSON_OBJECT('hora', %s, 'ciclo', %s, 'estado_crm', %s, 'agenda', %s, 'cuenta_agenda', %s,
                        'accion', %s, 'propuesto', %s, 'aplicado', %s, 'regla', %s, 'error', %s))),
    ultima_firma = %s, consultas_hechas = consultas_hechas + 1,
    primer_ciclo_id = COALESCE(primer_ciclo_id, %s), primer_visto = COALESCE(primer_visto, %s),
    estado_actual = %s, estado_propuesto = %s, estado_agenda = COALESCE(%s, estado_agenda),
    ultima_accion = %s, ultima_regla = %s, ultimo_motivo = %s, cambios_aplicados = cambios_aplicados + %s,
    ultimo_ciclo_id = %s, ultimo_visto = %s
    WHERE fecha = %s AND venta_id = %s"""


def _txt(v, n):
    return (str(v)[:n] or None) if v not in (None, "") else None


class Escritor:
    """Acumula decisiones y las procesa en lotes: primero el CRM (modo aplicar),
    luego el registro en crm_resultados y crm_ventas_dia. Si falla el registro, las
    filas quedan en memoria y se reintentan (el CRM no se vuelve a tocar)."""

    LOTE = 200
    MAX_ESPERA_S = 20

    def __init__(self, ciclo_id: int, modo: str, crm_usuario_id: int | None, ids: dict[str, int], logger=None,
                 fecha: date | None = None):
        self.ciclo_id, self.modo, self.crm_usuario_id, self.ids = ciclo_id, modo, crm_usuario_id, ids
        self.fecha = fecha or date.today()
        self.logger = logger
        self.lock = threading.Lock()
        self.lock_envio = threading.Lock()
        self.pendientes: list[dict] = []
        self.filas: list[tuple] = []
        self.filas_dia: list[tuple] = []
        self.ultimo_envio = time.monotonic()
        self.aplicados = 0
        self.no_aplicados = 0

    def agregar(self, items: list[dict]):
        with self.lock:
            self.pendientes += items
            toca = len(self.pendientes) >= self.LOTE or time.monotonic() - self.ultimo_envio >= self.MAX_ESPERA_S
        if toca:
            try:
                self.subir()
            except Exception as e:
                if self.logger:
                    self.logger(f"No se pudo guardar el lote (se reintentará): {e}")

    def subir(self):
        if not self.lock_envio.acquire(blocking=False):
            return
        try:
            with self.lock:
                items, self.pendientes = self.pendientes, []
                self.ultimo_envio = time.monotonic()
            if items:
                filas, filas_dia = self._procesar(items)
                self.filas += filas
                self.filas_dia += filas_dia
            if self.filas or self.filas_dia:
                with db.cursor() as cur:
                    if self.filas:
                        cur.executemany(SQL_RESULTADO, self.filas)
                        n, self.filas = len(self.filas), []
                    else:
                        n = 0
                    if self.filas_dia:
                        cur.executemany(SQL_DIA, self.filas_dia)
                        self.filas_dia = []
                if self.logger and n:
                    self.logger(f"Registradas {n} decisiones")
        finally:
            self.lock_envio.release()

    def _procesar(self, items: list[dict]) -> tuple[list[tuple], list[tuple]]:
        """Aplica en el CRM (si corresponde) y devuelve las filas para crm_resultados y crm_ventas_dia."""
        res_crm: dict[int, str | None] = {}
        if self.modo == "aplicar":
            cambios = []
            for it in items:
                d, v = it["decision"], it["venta"]
                if d is None:
                    continue
                if d.accion == reglas.CAMBIAR:
                    nuevo_id = self.ids[d.estado_nuevo]
                elif d.accion == reglas.SIN_CAMBIO and crm.agenda_difiere(v, it["agenda"]):
                    nuevo_id = None  # solo se refrescan los datos de agendamiento
                else:
                    continue
                cambios.append({"venta_id": v["id"], "estado_id_antes": v["estado_id"], "estado_id_nuevo": nuevo_id,
                                "estado_antes": v["estado"], "estado_nuevo": d.estado_nuevo, "agenda": it["agenda"],
                                "observacion": f"Automático agendamiento (OT {v['ot']}): {d.motivo}"[:1000]})
            if cambios:
                try:
                    res_crm = crm.aplicar(cambios, self.crm_usuario_id)
                except Exception as e:
                    log.exception("Error escribiendo en el CRM")
                    res_crm = {c["venta_id"]: f"Error al escribir en el CRM: {e}"[:500] for c in cambios}
                    if self.logger:
                        self.logger(f"ERROR escribiendo {len(cambios)} cambios en el CRM: {e}")
        ahora = datetime.now()
        filas, filas_dia = [], []
        for it in items:
            v, a, d = it["venta"], it["agenda"] or {}, it["decision"]
            aplicado, error = 0, it.get("error")
            if d is not None and d.accion == reglas.CAMBIAR and self.modo == "aplicar":
                motivo_crm = res_crm.get(v["id"], "No se envió al CRM.")
                aplicado = 1 if motivo_crm is None else 0
                error = error or motivo_crm
                if aplicado:
                    self.aplicados += 1
                else:
                    self.no_aplicados += 1
            elif d is not None and v["id"] in res_crm and res_crm[v["id"]]:
                error = res_crm[v["id"]]  # falló el refresco de datos de agenda
            filas.append((self.ciclo_id, v["id"], v["ot"][:30], _txt(v.get("cuenta"), 30), _txt(a.get("cuenta"), 30),
                          _txt(v.get("estado"), 60), _txt(a.get("estado"), 80), _txt(a.get("resultado"), 200),
                          _txt(a.get("fecha_programada"), 30), _txt(a.get("franja"), 30), _txt(a.get("tecnico"), 150),
                          d.accion if d else "error", _txt(d.estado_nuevo if d else None, 60),
                          d.regla if d else None, _txt(d.motivo if d else None, 300), aplicado,
                          _txt(error, 500), ahora))
            antes = _txt(v.get("estado"), 60)
            propuesto = _txt(d.estado_nuevo if d and d.accion in (reglas.CAMBIAR, reglas.SIN_CAMBIO) else antes, 60)
            accion = d.accion if d else "error"
            regla = d.regla if d else None
            ag_estado, ag_cuenta = _txt(a.get("estado"), 80), _txt(a.get("cuenta"), 30)
            firma = "|".join(str(x or "") for x in (antes, ag_estado, ag_cuenta, accion, propuesto, aplicado, regla))[:250]
            hora = ahora.strftime("%Y-%m-%d %H:%M:%S")
            filas_dia.append((firma, hora, self.ciclo_id, antes, ag_estado, ag_cuenta, accion, propuesto, aplicado,
                              regla, _txt(error, 200),
                              firma, self.ciclo_id, ahora,
                              _txt(d.estado_nuevo, 60) if aplicado else antes, propuesto, ag_estado, accion, regla,
                              _txt(d.motivo if d else error, 300), aplicado, self.ciclo_id, ahora,
                              self.fecha, v["id"]))
        return filas, filas_dia

    def cerrar(self):
        with self.lock_envio:
            pass
        self.subir()


class Runner:
    SEG_POR_MIN = 60

    def __init__(self, store, msal_cfg, base_url: str):
        self.store, self.msal_cfg, self.base_url = store, msal_cfg, base_url
        self._lock = threading.Lock()
        self._thread = None
        self._cancelar = threading.Event()
        self._log = deque(maxlen=400)
        self._estado = {"corriendo": False}
        self._sin_servicio = threading.Event()
        self._ultimo_exito = time.monotonic()
        self._limite_corte_s = 15 * 60
        self.servicio = {"estado": None, "desde": None, "detalle": None}
        try:
            p = db.one("SELECT servicio_estado, servicio_desde, servicio_detalle FROM crm_programacion WHERE id=1")
            if p:
                self.servicio = {"estado": p["servicio_estado"], "desde": p["servicio_desde"],
                                 "detalle": p["servicio_detalle"]}
        except Exception:
            pass

    # ── Estado del servicio moduloagenda ─────────────────────────────────────
    def marcar_servicio(self, estado: str, detalle: str | None = None):
        if self.servicio.get("estado") == estado:
            return
        ahora = datetime.now().replace(microsecond=0)
        self.servicio = {"estado": estado, "desde": ahora, "detalle": (detalle or "")[:500] or None}
        try:
            db.execute("UPDATE crm_programacion SET servicio_estado=%s, servicio_desde=%s, servicio_detalle=%s "
                       "WHERE id=1", (estado, ahora, self.servicio["detalle"]))
        except Exception:
            log.exception("No se pudo guardar el estado del servicio")
        self.logger("moduloagenda vuelve a responder." if estado == "ok" else f"moduloagenda SIN SERVICIO: {detalle}")

    def _sonda_web(self) -> tuple[bool, str]:
        try:
            r = requests.get(f"{self.base_url}/index.php", timeout=(10, 20), verify=False)
            if r.status_code != 200:
                return False, f"la página de inicio respondió HTTP {r.status_code}"
            if "LoginCsrf" not in r.text:
                return False, "la página de inicio no trae el formulario de login"
            return True, "ok"
        except Exception as e:
            return False, f"no se pudo cargar la página de inicio: {e}"

    def _registrar_exito(self):
        self._ultimo_exito = time.monotonic()
        if self.servicio.get("estado") != "ok":
            self.marcar_servicio("ok")

    def _revisar_corte(self) -> bool:
        if not self._sin_servicio.is_set() and time.monotonic() - self._ultimo_exito >= self._limite_corte_s:
            self._sin_servicio.set()
            self.marcar_servicio("sin_servicio", f"ninguna consulta de OT respondió en "
                                                 f"{int(self._limite_corte_s // self.SEG_POR_MIN)} min")
        return self._sin_servicio.is_set()

    # ── API pública ──────────────────────────────────────────────────────────
    @property
    def corriendo(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def estado(self) -> dict:
        with self._lock:
            e = dict(self._estado)
            e["usuarios"] = {k: dict(v) for k, v in e.get("usuarios", {}).items()}
            e["log"] = list(self._log)[-150:]
        e["corriendo"] = self.corriendo
        return e

    def iniciar(self, origen: str = "manual", usuario_ids: list[int] | None = None, modo: str | None = None,
                iniciado_por: str | None = None) -> tuple[bool, str]:
        """usuario_ids None = los activos en crm_usuarios. modo None = el de la programación."""
        if usuario_ids is not None and not usuario_ids:
            return False, "Elige al menos un usuario."
        if modo not in (None, "simulacion", "aplicar"):
            return False, "Modo inválido."
        with self._lock:
            if self.corriendo:
                return False, "Ya hay un ciclo en ejecución."
            self._cancelar.clear()
            self._log.clear()
            self._estado = {"corriendo": True, "origen": origen, "inicio": datetime.now().isoformat(" ", "seconds"),
                            "ventas": 0, "total": 0, "hechas": 0, "ok": 0, "errores": 0, "cambios": 0,
                            "sin_cambio": 0, "omitidas": 0, "fase": "iniciando", "usuarios": {}}
            self._thread = threading.Thread(target=self._ciclo_seguro, args=(origen, usuario_ids, modo, iniciado_por),
                                            daemon=True, name="ciclo-ae")
            self._thread.start()
        return True, "Ciclo iniciado."

    def cancelar(self):
        self._cancelar.set()
        self.logger("Cancelación solicitada: se terminan las OTs en curso.")

    # ── Internos ─────────────────────────────────────────────────────────────
    def logger(self, msg: str, usuario: str | None = None):
        linea = f"{datetime.now():%H:%M:%S} " + (f"[{usuario}] " if usuario else "") + str(msg)
        with self._lock:
            self._log.append(linea)
        log.info(linea)

    def _set(self, **kw):
        with self._lock:
            self._estado.update(kw)

    def _sumar(self, **kw):
        with self._lock:
            for k, n in kw.items():
                self._estado[k] = self._estado.get(k, 0) + n

    def _set_usuario(self, usuario: str, **kw):
        with self._lock:
            u = self._estado["usuarios"].setdefault(usuario, {"ok": 0, "errores": 0, "estado": ""})
            for k, v in kw.items():
                u[k] = u.get(k, 0) + v if isinstance(v, int) and k in ("ok", "errores") else v

    def _ciclo_seguro(self, *args):
        try:
            self._ciclo(*args)
        except Exception as e:
            log.exception("Error en ciclo")
            self.logger(f"ERROR: {e}")
            self._set(fase="error", mensaje=str(e))
            ciclo_id = self._estado.get("ciclo_id")
            if ciclo_id:
                try:
                    db.execute("UPDATE crm_ciclos SET fin=NOW(), estado='error', mensaje=%s WHERE id=%s AND fin IS NULL",
                               (str(e)[:500], ciclo_id))
                except Exception:
                    pass

    def _ciclo(self, origen: str, usuario_ids: list[int] | None, modo: str | None, iniciado_por: str | None):
        prog = db.one("SELECT * FROM crm_programacion WHERE id=1")
        fecha_ciclo = date.today()  # día al que se cargan las ventas en crm_ventas_dia
        modo = modo or prog["modo"] or "simulacion"
        hilos = max(1, int(prog["hilos_por_usuario"] or 1))
        db.execute("UPDATE crm_programacion SET ultimo_ciclo=NOW() WHERE id=1")
        ciclo_id = db.execute("INSERT INTO crm_ciclos (origen, modo, iniciado_por, inicio, estado) "
                              "VALUES (%s,%s,%s,NOW(),'corriendo')", (origen, modo, iniciado_por))
        self._set(ciclo_id=ciclo_id, modo=modo, fase="preparando")
        self.logger(f"Ciclo #{ciclo_id} en modo {modo.upper()}"
                    + (" (no se escribe en el CRM)" if modo == "simulacion" else " (se ESCRIBE en el CRM)"))

        def cerrar_ciclo(estado, mensaje):
            e = self.estado()
            db.execute("""UPDATE crm_ciclos SET fin=NOW(), estado=%s, ventas=%s, ots=%s, consultadas=%s, cambios=%s,
                          sin_cambio=%s, omitidas=%s, errores=%s, mensaje=%s WHERE id=%s""",
                       (estado, e.get("ventas", 0), e.get("total", 0), e.get("ok", 0), e.get("cambios", 0),
                        e.get("sin_cambio", 0), e.get("omitidas", 0), e.get("errores", 0), mensaje[:500], ciclo_id))
            self._set(fase=estado, mensaje=mensaje, fin=datetime.now().isoformat(" ", "seconds"))
            self.logger(mensaje)

        # ── Reglas, estados del CRM y ventas ──
        try:
            cfg = cargar_reglas()
        except Exception as e:
            return cerrar_ciclo("error", f"Las reglas no son válidas: {e}")
        ids = crm.ids_estados(cfg.segmento)
        faltan = crm.validar_destinos(cfg.destinos, ids, cfg.segmento)
        if faltan:
            return cerrar_ciclo("error", f"Estos estados de las reglas no existen en el CRM (segmento "
                                         f"{cfg.segmento}): {', '.join(faltan)}")
        crm_uid = prog.get("crm_usuario_id") or crm.USUARIO_CRM_DEFECTO
        if modo == "aplicar":
            if not crm_uid or not crm.usuario_crm(crm_uid):
                return cerrar_ciclo("error", "Para aplicar cambios hay que configurar en Programación un usuario "
                                             "del CRM válido (firma el historial de la venta).")
        # Corte del día: las consultas al CRM corren una sola vez al día (lo normal es que ya
        # lo haya cargado el programador al iniciar el día).
        try:
            c = cortes.cargar(fecha_ciclo, f"ciclo #{ciclo_id}", "nuevo", self.logger)
            if not c["cargado"]:
                self.logger(f"Corte del día ya cargado: {c['total']} ventas (no se vuelve a consultar el CRM)")
        except Exception as e:
            return cerrar_ciclo("error", f"No se pudo cargar el corte del día: {e}")
        self._set(fase="leyendo el corte")
        ventas, _ = ventas_del_corte(fecha_ciclo, cfg.excluir, self.logger)
        por_ot: dict[str, list[dict]] = {}
        for v in ventas:
            por_ot.setdefault(v["ot"], []).append(v)
        ots = list(por_ot)
        self._set(ventas=len(ventas), total=len(ots))
        self.logger(f"{len(ventas)} ventas del corte por reconsultar ({len(ots)} OTs)")
        if not ots:
            return cerrar_ciclo("ok", "No quedan ventas del corte por reconsultar.")

        sql = """SELECT u.*, s.nombre AS sesion_nombre, s.tipo AS sesion_tipo
                 FROM crm_usuarios u LEFT JOIN crm_sesiones_correo s ON s.id = u.sesion_correo_id WHERE """
        if usuario_ids is None:
            usuarios = db.query(sql + "u.isactive = 1 ORDER BY u.id")
        else:
            usuarios = db.query(sql + f"u.id IN ({','.join(['%s'] * len(usuario_ids))}) ORDER BY u.id",
                                [int(i) for i in usuario_ids])
        if not usuarios:
            return cerrar_ciclo("error", "No hay usuarios de agendamiento para esta ejecución (activos o elegidos).")

        web_ok, detalle = self._sonda_web()
        if not web_ok:
            self.marcar_servicio("sin_servicio", detalle)
            return cerrar_ciclo("sin_servicio", f"moduloagenda no responde ({detalle}). No se pidió PIN.")

        self._limite_corte_s = max(1, int(prog.get("max_sin_respuesta_min") or 15)) * self.SEG_POR_MIN
        self._sin_servicio.clear()
        self._ultimo_exito = time.monotonic()

        escritor = Escritor(ciclo_id, modo, crm_uid, ids, logger=self.logger, fecha=fecha_ciclo)

        def procesar(ot: str, agenda: dict | None, error: str | None = None):
            """Decisión final de una OT (una sola vez por OT): una fila por cada venta que la tiene."""
            self._sumar(hechas=1)
            items = []
            for v in por_ot[ot]:
                d = None if error else reglas.decidir(v["estado"], v["cuenta"], agenda, cfg)
                items.append({"venta": v, "agenda": agenda, "decision": d, "error": error})
                if d is None:
                    self._sumar(errores=1)
                else:
                    self._sumar(**{{reglas.CAMBIAR: "cambios", reglas.SIN_CAMBIO: "sin_cambio",
                                     reglas.OMITIR: "omitidas"}[d.accion]: 1})
            escritor.agregar(items)

        cola: queue.Queue = queue.Queue()
        for ot in ots:
            cola.put(ot)
        sesiones, fallidas, fallidas_lock, intentos = [], [], threading.Lock(), {}
        max_intentos = max(1, int(prog.get("max_intentos_ot") or 5))
        trabajadores = []
        try:
            for u in usuarios:
                if self._cancelar.is_set() or cola.empty() or self._sin_servicio.is_set():
                    break
                ses = self._abrir_sesion(u, ciclo_id, hilos)
                if ses is None:
                    continue
                sesiones.append(ses)
                self._set(fase="consultando")
                trabajadores += self._lanzar(ses, cola, procesar, ses["limitador"].maximo, fallidas, fallidas_lock)
            for t in trabajadores:
                t.join()

            ronda = 0
            while fallidas and not self._cancelar.is_set():
                if self._revisar_corte():
                    self.logger(f"Corte: {len(fallidas)} OTs sin respuesta quedan para el próximo ciclo.")
                    break
                vivas = [x for x in sesiones if not x["caida"].is_set()]
                if not vivas:
                    self.logger("No quedan sesiones activas.")
                    break
                reintentar = []
                for ot, msg in fallidas:
                    intentos[ot] = intentos.get(ot, 0) + 1
                    if intentos[ot] < max_intentos:
                        reintentar.append(ot)
                    elif msg.startswith(SIN_DATOS):
                        procesar(ot, None)  # agotó intentos sin datos: la OT no existe en moduloagenda
                    else:
                        procesar(ot, None, msg[:500])
                fallidas.clear()
                if not reintentar:
                    break
                pausa = PAUSAS_REINTENTO_S[min(ronda, len(PAUSAS_REINTENTO_S) - 1)]
                ronda += 1
                self._set(fase=f"reintento {ronda}", reintentando=len(reintentar))
                self.logger(f"Reintento {ronda}: {len(reintentar)} OTs; espera {pausa}s")
                if self._cancelar.wait(pausa):
                    fallidas += [(ot, "cancelado") for ot in reintentar]
                    break
                cola_r: queue.Queue = queue.Queue()
                for ot in reintentar:
                    cola_r.put(ot)
                hs = []
                for ses in vivas:
                    hs += self._lanzar(ses, cola_r, procesar, 1, fallidas, fallidas_lock)
                for t in hs:
                    t.join()
                while not cola_r.empty():
                    cola.put(cola_r.get_nowait())
            self._set(reintentando=0)
        finally:
            for ot, msg in list(fallidas):  # sin respuesta definitiva: queda registrado como error
                procesar(ot, None, f"Sin respuesta de moduloagenda: {msg}"[:500])
            try:
                escritor.cerrar()
            except Exception as e:
                self.logger(f"ERROR guardando las últimas decisiones: {e}")
            for ses in sesiones:
                estado = "caida" if ses["caida"].is_set() else ("cancelado" if self._cancelar.is_set() else "ok")
                self._set_usuario(ses["u"]["usuario"], estado=estado)
                db.execute("UPDATE crm_ejecuciones SET fin=NOW(), estado=%s, ok=%s, errores=%s WHERE id=%s",
                           (estado, ses["ok"], ses["err"], ses["ejec_id"]))

        # Visitas COMPLETADO con la cuenta distinta: se registran y se avisa por correo a los de la alerta
        alertas.despues_del_ciclo(ciclo_id, self.logger)

        e = self.estado()
        sin_consultar = cola.qsize()
        if self._cancelar.is_set():
            estado, msg = "cancelado", "Ciclo cancelado."
        elif self._sin_servicio.is_set():
            estado, msg = "sin_servicio", "moduloagenda dejó de responder."
        elif not sesiones:
            estado, msg = "error", "Ningún usuario pudo iniciar sesión."
        else:
            estado, msg = "ok", "Ciclo terminado."
        msg += f" Cambios: {e['cambios']}"
        if modo == "aplicar":
            msg += f" (aplicados {escritor.aplicados}" + (f", NO aplicados {escritor.no_aplicados}"
                                                         if escritor.no_aplicados else "") + ")"
        else:
            msg += " (simulados)"
        msg += f", sin cambio: {e['sin_cambio']}, omitidas: {e['omitidas']}, errores: {e['errores']}"
        if sin_consultar:
            msg += f", OTs sin consultar: {sin_consultar}"
        cerrar_ciclo(estado, msg)

    def _abrir_sesion(self, u: dict, ciclo_id: int, hilos: int) -> dict | None:
        nombre = u["usuario"]
        ejec_id = db.execute("INSERT INTO crm_ejecuciones (ciclo_id, usuario_id, usuario, inicio, estado) "
                             "VALUES (%s,%s,%s,NOW(),'login')", (ciclo_id, u["id"], nombre))
        self._set_usuario(nombre, estado="login")
        try:
            ag = self._login(u, hilos)
        except Exception as e:
            msg = str(e)[:500]
            self.logger(f"Login falló: {msg}", nombre)
            self._set_usuario(nombre, estado="error login")
            db.execute("UPDATE crm_usuarios SET ultimo_error=%s WHERE id=%s", (msg, u["id"]))
            db.execute("UPDATE crm_ejecuciones SET fin=NOW(), estado='error', mensaje=%s WHERE id=%s", (msg, ejec_id))
            return None
        db.execute("UPDATE crm_usuarios SET ultimo_login_ok=NOW(), ultimo_error=NULL WHERE id=%s", (u["id"],))
        db.execute("UPDATE crm_ejecuciones SET estado='consultando' WHERE id=%s", (ejec_id,))
        self._set_usuario(nombre, estado="consultando")
        return {"ag": ag, "u": u, "ejec_id": ejec_id, "caida": threading.Event(), "ok": 0, "err": 0,
                "lock": threading.Lock(), "limitador": Limitador(hilos, logger=lambda m: self.logger(m, nombre))}

    def _login(self, u: dict, hilos: int) -> Agendamiento:
        if not u["sesion_correo_id"]:
            raise RuntimeError("El usuario no tiene sesión de correo asignada.")
        nombre = u["usuario"]
        lg = lambda m: self.logger(m, nombre)  # noqa: E731
        lg(f"Iniciando sesión (PIN desde '{u['sesion_nombre']}', {u['sesion_tipo']})")
        provider = correo.pin_provider(self.store, self.msal_cfg, u["sesion_correo_id"], logger=lg)
        ag = Agendamiento(self.base_url, logger=lg, pin_provider=provider, hilos=hilos)
        if not ag.login(nombre, crypto.descifrar(u["clave"])):
            raise RuntimeError("No se obtuvo el PIN.")
        return ag

    def _lanzar(self, ses, cola, procesar, n_hilos, fallidas, fallidas_lock):
        ag, nombre, lim, caida = ses["ag"], ses["u"]["usuario"], ses["limitador"], ses["caida"]

        def hilo():
            while not self._cancelar.is_set() and not caida.is_set() and not self._sin_servicio.is_set():
                try:
                    ot = cola.get_nowait()
                except queue.Empty:
                    return
                lim.entrar(self._cancelar)
                exito = saturado = False
                try:
                    html = ag.consultar_ot(ot)
                    d = get_respuesta(html, logger=lambda m: self.logger(m, nombre))
                    agenda = {MAPEO[k]: v for k, v in d.items() if k in MAPEO}
                    if not any(agenda.values()):
                        raise RuntimeError(SIN_DATOS)
                    exito = True
                    self._registrar_exito()
                    with ses["lock"]:
                        ses["ok"] += 1
                    self._sumar(ok=1)
                    self._set_usuario(nombre, ok=1)
                    procesar(ot, agenda)
                except Exception as e:
                    msg = str(e)
                    if exito:  # falló procesar(), no la consulta: no se reintenta la OT
                        self.logger(f"Error procesando la OT {ot}: {msg}", nombre)
                        continue
                    saturado = es_saturacion(msg)
                    if "no autenticada" in msg:
                        cola.put(ot)
                        if not caida.is_set():
                            caida.set()
                            self.logger("La sesión de moduloagenda expiró; este usuario se detiene.", nombre)
                        return
                    with ses["lock"]:
                        ses["err"] += 1
                    self._set_usuario(nombre, errores=1)
                    with fallidas_lock:
                        fallidas.append((ot, msg))
                    if saturado and self._revisar_corte():
                        self.logger("Corte por falta de respuesta: los hilos se detienen.", nombre)
                finally:
                    lim.salir(exito, saturado)

        hs = [threading.Thread(target=hilo, daemon=True, name=f"{nombre}-{i}") for i in range(n_hilos)]
        for h in hs:
            h.start()
        return hs

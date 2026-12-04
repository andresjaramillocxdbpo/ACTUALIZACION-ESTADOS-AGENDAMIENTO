"""Conexiones MySQL/MariaDB.

- base_agendam: base aut_agendam. Tablas propias de esta app con prefijo crm_
  (y app_usuarios, compartida con aut_agendamiento para el login). Con pool.
- crm: lectura de ventas y ESCRITURA de estados (transacciones explícitas).

No depende del contexto de Flask: lo usan también los hilos del programador.
"""

import queue
import threading
import time
from contextlib import contextmanager

import pymysql
import pymysql.constants.CLIENT
from pymysql.cursors import DictCursor

_conexiones: dict = {}


def init(conexiones: dict):
    _conexiones.clear()
    _conexiones.update(conexiones)
    _pool.vaciar()


def conectar(nombre: str = "base_agendam", **extra) -> pymysql.connections.Connection:
    c = _conexiones[nombre]
    if nombre == "base_agendam":  # solo la base propia admite varias sentencias por viaje
        extra.setdefault("client_flag", pymysql.constants.CLIENT.MULTI_STATEMENTS)
    return pymysql.connect(
        host=c["host"], port=int(c.get("port", 3306)), user=c["user"], password=c["password"],
        database=c["database"], charset="utf8mb4", cursorclass=DictCursor,
        autocommit=extra.pop("autocommit", True), connect_timeout=10,
        read_timeout=extra.pop("read_timeout", 120), **extra,
    )


def nombre_base(nombre: str) -> str:
    return _conexiones.get(nombre, {}).get("database", "?")


class _Pool:
    """Conexiones ociosas en una cola; las que llevan mucho sin usarse se descartan."""

    MAX_OCIOSAS = 8
    MAX_EDAD_OCIOSA = 300  # s

    def __init__(self):
        self._cola: queue.LifoQueue = queue.LifoQueue()

    def tomar(self):
        while True:
            try:
                con, desde = self._cola.get_nowait()
            except queue.Empty:
                return conectar()
            if time.monotonic() - desde < self.MAX_EDAD_OCIOSA and con.open:
                return con
            self._cerrar(con)

    def devolver(self, con):
        if con.open and self._cola.qsize() < self.MAX_OCIOSAS:
            self._cola.put((con, time.monotonic()))
        else:
            self._cerrar(con)

    def vaciar(self):
        while True:
            try:
                self._cerrar(self._cola.get_nowait()[0])
            except queue.Empty:
                return

    @staticmethod
    def _cerrar(con):
        try:
            con.close()
        except Exception:
            pass


_pool = _Pool()
ERRORES_CONEXION = (pymysql.err.OperationalError, pymysql.err.InterfaceError, BrokenPipeError, ConnectionError)


@contextmanager
def cursor():
    """Cursor de base_agendam tomado del pool."""
    con = _pool.tomar()
    try:
        with con.cursor() as cur:
            yield cur
    except ERRORES_CONEXION:
        _pool._cerrar(con)
        raise
    except BaseException:
        _pool.devolver(con)
        raise
    else:
        _pool.devolver(con)


@contextmanager
def transaccion():
    """Cursor de base_agendam dentro de una transacción explícita (el pool usa autocommit)."""
    with cursor() as cur:
        cur.execute("START TRANSACTION")
        try:
            yield cur
            cur.execute("COMMIT")
        except BaseException:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise


def _con_reintento(fn):
    try:
        with cursor() as cur:
            return fn(cur)
    except ERRORES_CONEXION:
        with cursor() as cur:
            return fn(cur)


def query(sql: str, params=None) -> list[dict]:
    def fn(cur):
        cur.execute(sql, params)
        return list(cur.fetchall())
    return _con_reintento(fn)


def one(sql: str, params=None) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params=None) -> int:
    """Ejecuta y devuelve lastrowid (si hubo INSERT) o filas afectadas."""
    def fn(cur):
        n = cur.execute(sql, params)
        return cur.lastrowid or n
    return _con_reintento(fn)


def multi(*consultas: tuple[str, tuple | list | None]) -> list[list[dict]]:
    """Varias consultas de lectura en UN solo viaje de red."""
    def fn(cur):
        sql = ";\n".join(cur.mogrify(s.strip().rstrip(";"), p) for s, p in consultas)
        cur.execute(sql)
        res = [list(cur.fetchall())]
        while cur.nextset():
            res.append(list(cur.fetchall()))
        return res
    return _con_reintento(fn)


# ── CRM ───────────────────────────────────────────────────────────────────────

def crm_query(sql: str, params=None, timeout_s: int = 120) -> list[dict]:
    """SELECT en el CRM dentro de una transacción READ ONLY."""
    con = conectar("crm", read_timeout=timeout_s + 10)
    try:
        with con.cursor() as cur:
            cur.execute(f"SET SESSION max_statement_time = {int(timeout_s)}")
            cur.execute("START TRANSACTION READ ONLY")
            try:
                cur.execute(sql, params)
                return list(cur.fetchall())
            finally:
                con.rollback()
    finally:
        con.close()


@contextmanager
def crm_transaccion():
    """Conexión al CRM con autocommit apagado: commit al salir bien, rollback si falla."""
    con = conectar("crm", autocommit=False)
    try:
        with con.cursor() as cur:
            yield cur
        con.commit()
    except BaseException:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        con.close()

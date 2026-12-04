"""Lectura del PIN por IMAP (sesiones de tipo 'mail', p. ej. el servidor Modoboa).

Portado de bots/agendamiento/mailpin.py. Para no leer un PIN viejo, antes de
pedir el envío se marca el UIDNEXT del buzón y luego solo se aceptan mensajes
con UID igual o mayor a esa marca.
"""

import email
import imaplib
import re
import time
from email.header import decode_header

from lxml import html as lhtml

RE_ESPACIOS = re.compile(r"\s+")
RE_PIN = re.compile(r"\b(\d{6})\b")
RE_PIN_ETIQUETADO = re.compile(r"(?:c[oó]digo|clave|pin)[^0-9]{0,40}?(\d{4,8})", re.IGNORECASE)


def extraer_pin(mensaje) -> str | None:
    """Saca el código del correo ignorando <style>/<script> (colores tipo #666666)."""
    cuerpos = []
    partes = list(mensaje.walk()) if mensaje.is_multipart() else [mensaje]
    for parte in partes:
        tipo = parte.get_content_type()
        if tipo not in ("text/plain", "text/html"):
            continue
        try:
            crudo = parte.get_payload(decode=True)
        except Exception:
            continue
        if not crudo:
            continue
        texto = crudo.decode(parte.get_content_charset() or "utf-8", "ignore")
        if tipo == "text/html":
            try:
                root = lhtml.fromstring(texto)
                for basura in root.xpath("//style|//script"):
                    basura.getparent().remove(basura)
                texto = root.text_content()
            except Exception:
                texto = re.sub(r"<[^>]+>", " ", texto)
        cuerpos.append(RE_ESPACIOS.sub(" ", texto).strip())

    cuerpos.sort(key=len)  # text/plain primero
    for texto in cuerpos:
        m = RE_PIN_ETIQUETADO.search(texto)
        if m:
            return m.group(1)
    for texto in cuerpos:
        m = RE_PIN.search(texto)
        if m:
            return m.group(1)
    return None


class LectorPinImap:
    """pin_provider para Agendamiento: preparar() antes del envío, luego llamar."""

    def __init__(self, host, usuario, clave, puerto=993, remitente=None,
                 carpeta="INBOX", espera_s=180, intervalo_s=3, logger=print):
        self.host = host
        self.puerto = int(puerto or 993)
        self.usuario = usuario
        self.clave = clave
        self.remitente = remitente or "no-reply@gpin.com.co"
        self.carpeta = carpeta or "INBOX"
        self.espera_s = int(espera_s)
        self.intervalo_s = max(1, int(intervalo_s))
        self.logger = logger
        self._marca = None

    def _conectar(self):
        M = imaplib.IMAP4_SSL(self.host, self.puerto, timeout=30)
        M.login(self.usuario, self.clave)
        typ, _ = M.select(self.carpeta, readonly=True)
        if typ != "OK":
            raise RuntimeError(f"No existe la carpeta '{self.carpeta}' en el buzón IMAP")
        return M

    @staticmethod
    def _cerrar(M):
        for fn in (M.close, M.logout):
            try:
                fn()
            except Exception:
                pass

    def _uidnext(self, M):
        typ, datos = M.status(self.carpeta, "(UIDNEXT)")
        if typ != "OK" or not datos:
            return None
        m = re.search(rb"UIDNEXT\s+(\d+)", datos[0])
        return int(m.group(1)) if m else None

    def probar(self) -> str:
        M = self._conectar()
        try:
            return f"Conexión OK. UIDNEXT={self._uidnext(M)}"
        finally:
            self._cerrar(M)

    def preparar(self):
        try:
            M = self._conectar()
            try:
                self._marca = self._uidnext(M)
                self.logger(f"Buzón IMAP marcado (UIDNEXT={self._marca})")
            finally:
                self._cerrar(M)
        except Exception as e:
            self._marca = None
            self.logger(f"No se pudo marcar el buzón IMAP: {e}")

    def _buscar_nuevos(self, M):
        criterio = ["FROM", self.remitente]
        if self._marca is not None:
            criterio = ["UID", f"{self._marca}:*"] + criterio
        typ, datos = M.uid("SEARCH", None, *criterio)
        if typ != "OK" or not datos or not datos[0]:
            return []
        uids = [int(x) for x in datos[0].split()]
        if self._marca is not None:  # "N:*" puede devolver el UID más alto aunque sea < N
            uids = [u for u in uids if u >= self._marca]
        return sorted(uids)

    def ultimo_pin(self) -> dict | None:
        """Último PIN del remitente, sin marca (para la ventana de pruebas)."""
        M = self._conectar()
        try:
            for uid in reversed(self._buscar_nuevos(M)[-10:]):
                typ, datos = M.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if typ == "OK" and datos and datos[0]:
                    msg = email.message_from_bytes(datos[0][1])
                    pin = extraer_pin(msg)
                    if pin:
                        return {"pin": pin, "received": msg["Date"], "subject": self._asunto(msg)}
        finally:
            self._cerrar(M)
        return None

    @staticmethod
    def _asunto(msg):
        asunto = msg["Subject"] or ""
        try:
            valor, enc = decode_header(asunto)[0]
            return valor.decode(enc or "utf-8", "ignore") if isinstance(valor, bytes) else valor
        except Exception:
            return asunto

    def __call__(self) -> str | None:
        limite = time.monotonic() + self.espera_s
        if self._marca is None:
            self.logger("Sin marca previa del buzón: se tomará el correo más reciente.")
        self.logger(f"Esperando PIN por IMAP en '{self.carpeta}' (máx {self.espera_s}s)")
        while time.monotonic() < limite:
            try:
                M = self._conectar()
                try:
                    for uid in reversed(self._buscar_nuevos(M)):
                        typ, datos = M.uid("FETCH", str(uid), "(BODY.PEEK[])")
                        if typ != "OK" or not datos or not datos[0]:
                            continue
                        pin = extraer_pin(email.message_from_bytes(datos[0][1]))
                        if pin:
                            self._marca = uid + 1  # el siguiente login no reutiliza este PIN
                            self.logger("PIN recibido por IMAP")
                            return pin
                finally:
                    self._cerrar(M)
            except Exception as e:
                self.logger(f"Error consultando IMAP: {e}")
            time.sleep(self.intervalo_s)
        self.logger("El PIN no llegó a tiempo")
        return None

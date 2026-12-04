"""Lectura del PIN de Claro desde una carpeta de Outlook vía Microsoft Graph.
Solo lectura: no marca los correos como leídos.
"""

import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

GRAPH = "https://graph.microsoft.com/v1.0/me"
_PIN_RE = re.compile(r"c[oó]digo de acceso es:?\s*(\d{4,8})", re.IGNORECASE)

# Mensajes cuyo PIN ya se usó: evita que dos logins seguidos tomen el mismo PIN.
_usados: set[str] = set()
_usados_lock = threading.Lock()


def extract_pin(text: str) -> str | None:
    m = _PIN_RE.search(text or "")
    return m.group(1) if m else None


def _get(url: str, token: str, params: dict | None = None) -> dict:
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def find_folder_id(token: str, name: str) -> str | None:
    """Busca la carpeta por nombre en la raíz y en subcarpetas."""
    queue = [f"{GRAPH}/mailFolders?$top=100"]
    while queue:
        url = queue.pop(0)
        while url:
            data = _get(url, token)
            for f in data.get("value", []):
                if f["displayName"].strip().lower() == name.strip().lower():
                    return f["id"]
                if f.get("childFolderCount"):
                    queue.append(f"{GRAPH}/mailFolders/{f['id']}/childFolders?$top=100")
            url = data.get("@odata.nextLink")
    return None


def get_latest_pin(token: str, carpeta: str, remitente: str,
                   since: datetime | None = None, excluir_usados: bool = False) -> dict | None:
    """Último PIN de `remitente` en `carpeta`. `since` en UTC (aware o naive-UTC)."""
    folder_id = find_folder_id(token, carpeta)
    if not folder_id:
        raise RuntimeError(f"No existe la carpeta '{carpeta}' en el buzón.")

    params = {"$top": 10, "$orderby": "receivedDateTime desc",
              "$select": "id,subject,from,receivedDateTime,isRead,bodyPreview"}
    if since:
        params["$filter"] = f"receivedDateTime gt {since.strftime('%Y-%m-%dT%H:%M:%SZ')}"

    for m in _get(f"{GRAPH}/mailFolders/{folder_id}/messages", token, params)["value"]:
        sender = m.get("from", {}).get("emailAddress", {}).get("address", "")
        if sender.lower() != remitente.lower():
            continue
        if excluir_usados and m["id"] in _usados:
            continue
        pin = extract_pin(m.get("bodyPreview"))
        if pin:
            return {"pin": pin, "received": m["receivedDateTime"], "subject": m["subject"],
                    "is_read": m["isRead"], "message_id": m["id"]}
    return None


class PinProvider:
    """Proveedor de PIN para el login del bot.

    preparar() se llama justo antes de que moduloagenda envíe el PIN: marca la
    hora, y luego __call__() espera un correo posterior a esa hora.
    """

    MARGEN = timedelta(seconds=15)  # tolerancia de reloj entre este equipo y Microsoft

    def __init__(self, obtener_token, carpeta: str, remitente: str,
                 espera_s: int = 180, intervalo_s: int = 5, logger=print):
        self.obtener_token = obtener_token
        self.carpeta = carpeta
        self.remitente = remitente
        self.espera_s = espera_s
        self.intervalo_s = intervalo_s
        self.logger = logger
        self.desde = None

    def preparar(self):
        self.desde = datetime.now(timezone.utc) - self.MARGEN

    def __call__(self) -> str | None:
        if self.desde is None:
            self.preparar()
        limite = time.time() + self.espera_s
        self.logger(f"Esperando PIN en la carpeta '{self.carpeta}' (máx {self.espera_s}s)")
        while time.time() < limite:
            try:
                r = get_latest_pin(self.obtener_token(), self.carpeta, self.remitente,
                                   since=self.desde, excluir_usados=True)
                if r:
                    with _usados_lock:
                        if r["message_id"] in _usados:
                            continue
                        _usados.add(r["message_id"])
                    self.logger(f"PIN recibido ({r['received']})")
                    return r["pin"]
            except Exception as e:
                self.logger(f"Error leyendo PIN: {e}")
            time.sleep(self.intervalo_s)
        self.logger("El PIN no llegó a tiempo")
        return None

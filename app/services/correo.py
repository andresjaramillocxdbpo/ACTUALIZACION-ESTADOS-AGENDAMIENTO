"""Punto único para obtener el PIN según el tipo de sesión de correo:
- outlook: Microsoft Graph con la sesión MSAL guardada.
- mail: IMAP con host/usuario/clave.
"""

from .. import crypto
from .msal_session import MsalConfig, SessionStore, get_access_token
from .pin_imap import LectorPinImap
from .pin_reader import PinProvider, get_latest_pin


def pin_provider(store: SessionStore, msal_cfg: MsalConfig, sesion_id: int, logger=print):
    s = store.get_raw(sesion_id)
    if not s:
        raise RuntimeError(f"La sesión de correo {sesion_id} no existe.")
    if s["tipo"] == "mail":
        return LectorPinImap(s["imap_host"], s["correo"], crypto.descifrar(s["imap_clave"]),
                             puerto=s["imap_puerto"], remitente=s["remitente"],
                             carpeta=s["carpeta"], logger=logger)
    return PinProvider(lambda: get_access_token(store, msal_cfg, sesion_id),
                       s["carpeta"], s["remitente"], logger=logger)


def ultimo_pin(store: SessionStore, msal_cfg: MsalConfig, sesion_id: int) -> dict | None:
    """Para el botón 'Probar' de la ventana de correos."""
    s = store.get_raw(sesion_id)
    if not s:
        raise RuntimeError("La sesión no existe.")
    if s["tipo"] == "mail":
        return pin_provider(store, msal_cfg, sesion_id).ultimo_pin()
    token = get_access_token(store, msal_cfg, sesion_id)
    return get_latest_pin(token, s["carpeta"], s["remitente"])

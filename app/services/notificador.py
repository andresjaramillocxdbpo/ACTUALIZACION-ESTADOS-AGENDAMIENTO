"""Envío de correos (Outlook con Microsoft Graph o SMTP), igual que en aut_agendamiento.

La cuenta que envía vive en crm_notificaciones (fila id=1) y se edita en la
pantalla Reporte. metodo='outlook' (nombre histórico) = una cuenta de
crm_sesiones_correo de cualquiera de los dos tipos: Outlook (Graph) o mail (SMTP
del mismo servidor y credenciales que su IMAP). metodo='smtp' = SMTP manual.
"""

import base64
import re
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import requests

from .. import crypto, db

RE_CORREO = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
NOMBRE_APP = "Act. Estados Agendamiento"


def lista_correos(texto: str | None) -> list[str]:
    return [c for c in (x.strip() for x in re.split(r"[,;\s]+", texto or "")) if c]


def validar_lista(texto: str | None, campo: str) -> str | None:
    """Normaliza una lista de correos; ValueError si alguno es inválido."""
    lista = lista_correos(texto)
    malos = [d for d in lista if not RE_CORREO.match(d)]
    if malos:
        raise ValueError(f"Correos inválidos en {campo}: {', '.join(malos)}")
    return ", ".join(lista) or None


def config() -> dict:
    return db.one("SELECT * FROM crm_notificaciones WHERE id=1") or {}


class _Valores(dict):
    def __missing__(self, clave):
        return "{" + clave + "}"


def formatear_asunto(plantilla: str, valores: dict) -> str:
    """Rellena las {variables} de un asunto; una variable desconocida se deja tal cual."""
    try:
        return plantilla.format_map(_Valores(valores)).strip()[:250]
    except (ValueError, IndexError):
        return plantilla.strip()[:250]


def _pie() -> str:
    return f"\n\n—\nEnviado automáticamente por {NOMBRE_APP} el {datetime.now():%d/%m/%Y %H:%M}."


def _pie_html() -> str:
    return (f'<p style="color:#888;font-size:12px;margin-top:24px">Enviado automáticamente por {NOMBRE_APP} '
            f'el {datetime.now():%d/%m/%Y %H:%M}.</p>')


def enviar(asunto: str, cuerpo: str, destinatarios: str | None, cfg: dict | None = None,
           adjuntos: list[tuple] | None = None, cc: str | None = None, cco: str | None = None,
           html: str | None = None) -> None:
    """Envía ya (bloqueante). Lanza excepción si falla. adjuntos: [(nombre, bytes, tipo_mime)]."""
    cfg = cfg or config()
    adjuntos = adjuntos or []
    destinos = lista_correos(destinatarios)
    copia, oculta = lista_correos(cc), lista_correos(cco)
    if not destinos:
        raise ValueError("No hay destinatarios.")
    for lista, campo in ((destinos, "Para"), (copia, "CC"), (oculta, "CCO")):
        validar_lista(", ".join(lista), campo)
    if (cfg.get("metodo") or "outlook") != "smtp":
        # Cuenta guardada en Correos: Outlook (Graph) o mail (SMTP del mismo servidor que el IMAP)
        from .. import services
        sid = cfg.get("sesion_correo_id")
        s = services.store.get_raw(sid) if sid else None
        if not s:
            raise ValueError("Elige la cuenta de correo que envía (pantalla Reporte).")
        if s["tipo"] == "outlook":
            return _enviar_outlook(asunto, cuerpo, destinos, cfg, adjuntos, copia, oculta, html)
        if not (s.get("imap_host") and s.get("correo") and s.get("imap_clave")):
            raise ValueError(f"La cuenta '{s['nombre']}' está incompleta (servidor, correo o clave).")
        return _enviar_smtp(asunto, cuerpo, destinos, copia, oculta, adjuntos, html,
                            host=(cfg.get("smtp_host") or s["imap_host"]),
                            puerto=int(cfg.get("smtp_puerto") or 465), seguridad=cfg.get("smtp_seguridad") or "ssl",
                            usuario=s["correo"], clave=crypto.descifrar(s["imap_clave"]) or "",
                            remitente=cfg.get("remitente") or s["correo"])
    if not cfg.get("smtp_host"):
        raise ValueError("Falta el servidor SMTP.")
    remitente = cfg.get("remitente") or cfg.get("smtp_usuario")
    if not remitente:
        raise ValueError("Falta el remitente.")
    return _enviar_smtp(asunto, cuerpo, destinos, copia, oculta, adjuntos, html,
                        host=cfg["smtp_host"], puerto=int(cfg.get("smtp_puerto") or 465),
                        seguridad=cfg.get("smtp_seguridad") or "ssl", usuario=cfg.get("smtp_usuario"),
                        clave=crypto.descifrar(cfg.get("smtp_clave")) or "", remitente=remitente)


def _enviar_smtp(asunto, cuerpo, destinos, copia, oculta, adjuntos, html, *, host, puerto, seguridad,
                 usuario, clave, remitente) -> None:
    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = formataddr((NOMBRE_APP, remitente))
    msg["To"] = ", ".join(destinos)
    if copia:
        msg["Cc"] = ", ".join(copia)
    msg["Message-ID"] = make_msgid(domain=remitente.split("@")[-1])
    msg.set_content(cuerpo + _pie())
    if html:
        msg.add_alternative(html + _pie_html(), subtype="html")
    for nombre, contenido, mime in adjuntos:
        principal, _, sub = mime.partition("/")
        msg.add_attachment(contenido, maintype=principal, subtype=sub, filename=nombre)

    ctx = ssl.create_default_context()
    clase = smtplib.SMTP_SSL if seguridad == "ssl" else smtplib.SMTP
    kwargs = {"context": ctx} if seguridad == "ssl" else {}
    with clase(host, puerto, timeout=30, **kwargs) as smtp:
        if seguridad == "starttls":
            smtp.starttls(context=ctx)
        if usuario:
            smtp.login(usuario, clave)
        smtp.send_message(msg, to_addrs=destinos + copia + oculta)  # la CCO solo va en el sobre


def _enviar_outlook(asunto, cuerpo, destinos, cfg, adjuntos, copia=None, oculta=None, html=None) -> None:
    """Graph /me/sendMail con una sesión Outlook guardada (queda en sus Elementos enviados)."""
    from .. import services
    from .msal_session import get_access_token

    sid = cfg.get("sesion_correo_id")
    if not sid:
        raise ValueError("Elige la cuenta Outlook que envía.")
    s = services.store.get_raw(sid)
    if not s or s["tipo"] != "outlook":
        raise ValueError("La cuenta elegida no existe o no es de tipo Outlook.")
    token = get_access_token(services.store, services.msal_cfg, sid)
    para = lambda lista: [{"emailAddress": {"address": d}} for d in (lista or [])]  # noqa: E731
    cuerpo_graph = ({"contentType": "HTML", "content": html + _pie_html()} if html
                    else {"contentType": "Text", "content": cuerpo + _pie()})
    r = requests.post(
        "https://graph.microsoft.com/v1.0/me/sendMail",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": {"subject": asunto, "body": cuerpo_graph, "toRecipients": para(destinos),
                          "ccRecipients": para(copia), "bccRecipients": para(oculta),
                          "attachments": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": n,
                                           "contentType": m, "contentBytes": base64.b64encode(c).decode()}
                                          for n, c, m in adjuntos]},
              "saveToSentItems": True},
        timeout=60,
    )
    if r.status_code != 202:
        try:
            detalle = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            detalle = r.text
        raise RuntimeError(f"Outlook rechazó el envío (HTTP {r.status_code}): {detalle[:300]}")

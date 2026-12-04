"""Cifrado simétrico (Fernet) para claves de usuarios y cachés de correo."""

from cryptography.fernet import Fernet, InvalidToken

_fernet: Fernet | None = None


def init(key: str):
    global _fernet
    _fernet = Fernet(key.encode() if isinstance(key, str) else key)


def cifrar(texto: str | None) -> str | None:
    if texto is None:
        return None
    return _fernet.encrypt(texto.encode("utf-8")).decode("ascii")


def descifrar(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise RuntimeError("No se pudo descifrar el dato: la llave (instance/secret.key) cambió.")

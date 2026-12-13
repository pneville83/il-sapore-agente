import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException

CERT_SECRET = os.getenv("CERT_SECRET", "")


def _clave() -> bytes:
    if not CERT_SECRET:
        raise HTTPException(status_code=500, detail="CERT_SECRET no está configurado.")
    return hashlib.sha256(CERT_SECRET.encode()).digest()


def cifrar(datos: bytes):
    nonce = os.urandom(12)
    return AESGCM(_clave()).encrypt(nonce, datos, None), nonce


def descifrar(cifrado: bytes, nonce: bytes) -> bytes:
    return AESGCM(_clave()).decrypt(nonce, cifrado, None)
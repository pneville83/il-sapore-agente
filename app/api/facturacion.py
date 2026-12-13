# app/api/facturacion.py
"""
Configuración de facturación electrónica: emisor, ambiente, secuenciales
y certificado .p12 cifrado.

No emite comprobantes: eso vive en app/tools/sri_emision.py.
"""
import base64
import os
from datetime import date
from typing import Optional

import psycopg2
from cryptography.hazmat.primitives.serialization import pkcs12
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.pos import usuario_actual
from app.core.certificados import cifrar
from app.core.config import DATABASE_URL

router = APIRouter()

OID_RUC = "2.5.4.97"


# ============================================================
# AUTORIZACIÓN
# ============================================================

def solo_superadmin(usuario: dict = Depends(usuario_actual)) -> dict:
    if usuario["rol"] != "superadmin":
        raise HTTPException(
            status_code=403,
            detail="Solo el superadmin puede cambiar la configuración de facturación.",
        )
    return usuario


# ============================================================
# CONFIGURACIÓN DEL EMISOR
# ============================================================

class ConfigFacturacion(BaseModel):
    ruc: Optional[str] = None
    razon_social: Optional[str] = None
    nombre_comercial: Optional[str] = None
    direccion: Optional[str] = None
    estab: Optional[str] = None
    pto_emi: Optional[str] = None
    regimen: Optional[str] = None
    obligado_contab: Optional[bool] = None
    ambiente: Optional[str] = None
    iva_tarifa: Optional[float] = None


@router.get("/config/facturacion")
def obtener_config(usuario: dict = Depends(usuario_actual)):
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT id, ruc, razon_social, nombre_comercial, direccion,
                   estab, pto_emi, regimen, obligado_contab, ambiente, iva_tarifa
            FROM facturacion_config
            WHERE activo = true
            ORDER BY id DESC LIMIT 1
        """)
        f = cursor.fetchone()
        if not f:
            raise HTTPException(status_code=404, detail="No hay configuración de facturación creada.")
        return {
            "id": f[0], "ruc": f[1], "razon_social": f[2], "nombre_comercial": f[3],
            "direccion": f[4], "estab": f[5], "pto_emi": f[6], "regimen": f[7],
            "obligado_contab": f[8], "ambiente": f[9], "iva_tarifa": float(f[10]),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al leer la configuración: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.put("/config/facturacion")
def actualizar_config(body: ConfigFacturacion, usuario: dict = Depends(solo_superadmin)):
    datos = {k: v for k, v in body.model_dump().items() if v is not None}
    if not datos:
        raise HTTPException(status_code=400, detail="No enviaste ningún campo para actualizar.")

    if "ambiente" in datos and datos["ambiente"] not in ("1", "2"):
        raise HTTPException(status_code=400, detail="El ambiente debe ser '1' (pruebas) o '2' (producción).")
    if "regimen" in datos and datos["regimen"] not in (
        "general", "rimpe_emprendedor", "rimpe_negocio_popular"
    ):
        raise HTTPException(status_code=400, detail="Régimen inválido.")

    columnas = ", ".join(f"{k} = %s" for k in datos)
    valores = list(datos.values())

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute(f"""
            UPDATE facturacion_config
            SET {columnas}, updated_at = now()
            WHERE activo = true
            RETURNING id
        """, valores)
        fila = cursor.fetchone()
        if not fila:
            raise HTTPException(status_code=404, detail="No hay configuración activa para actualizar.")
        conexion.commit()
        return {"estado": "ok", "id": fila[0], "mensaje": "Configuración actualizada."}
    except HTTPException:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al actualizar la configuración: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


# ============================================================
# CERTIFICADO .P12
# ============================================================

class CertificadoIn(BaseModel):
    nombre_archivo: str = "certificado.p12"
    p12_base64: str
    password: str


@router.post("/config/certificado")
def subir_certificado(body: CertificadoIn, usuario: dict = Depends(solo_superadmin)):
    """Valida el .p12, lo cifra con AES-256-GCM y lo guarda."""
    try:
        binario = base64.b64decode(body.p12_base64)
    except Exception:
        raise HTTPException(status_code=400, detail="El archivo no está en base64 válido.")

    try:
        _, cert, _ = pkcs12.load_key_and_certificates(binario, body.password.encode())
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="No se pudo abrir el certificado. Revisa el archivo o la contraseña.",
        )

    if cert is None:
        raise HTTPException(status_code=400, detail="El archivo no contiene un certificado válido.")

    vencimiento = cert.not_valid_after_utc.date()
    dias = (vencimiento - date.today()).days
    if dias < 0:
        raise HTTPException(status_code=400, detail=f"El certificado venció el {vencimiento}.")

    ruc_cert = next(
        (a.value for a in cert.subject if a.oid.dotted_string == OID_RUC),
        None,
    )
    titular = cert.subject.rfc4514_string()

    # Cada cifrado con su propio nonce
    p12_cifrado, nonce_p12 = cifrar(binario)
    pwd_cifrada, nonce_pwd = cifrar(body.password.encode())

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        cursor.execute("UPDATE certificados_firma SET activo = false WHERE activo = true")
        cursor.execute("""
            INSERT INTO certificados_firma
                (nombre_archivo, p12_cifrado, iv, password_cifrada, iv_password,
                 fecha_vencimiento, activo)
            VALUES (%s, %s, %s, %s, %s, %s, true)
            RETURNING id
        """, (body.nombre_archivo, p12_cifrado, nonce_p12,
              pwd_cifrada, nonce_pwd, vencimiento))
        certificado_id = cursor.fetchone()[0]
        conexion.commit()

        return {
            "estado": "ok",
            "certificado_id": certificado_id,
            "titular": titular,
            "ruc_certificado": ruc_cert,
            "fecha_vencimiento": vencimiento.isoformat(),
            "dias_restantes": dias,
            "aviso": "Vence en menos de 30 días." if dias <= 30 else None,
            "mensaje": f"Certificado guardado y cifrado. Vence el {vencimiento}.",
        }

    except HTTPException:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al guardar el certificado: {type(e).__name__}: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.get("/config/certificado")
def estado_certificado(usuario: dict = Depends(usuario_actual)):
    """Metadatos del certificado activo. Nunca devuelve el archivo."""
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT id, nombre_archivo, fecha_vencimiento, created_at
            FROM certificados_firma
            WHERE activo = true
            ORDER BY id DESC LIMIT 1
        """)
        f = cursor.fetchone()
        if not f:
            return {"activo": False}
        vencimiento = f[2]
        dias = (vencimiento - date.today()).days
        return {
            "activo": True,
            "certificado_id": f[0],
            "nombre_archivo": f[1],
            "fecha_vencimiento": vencimiento.isoformat(),
            "dias_restantes": dias,
            "por_vencer": dias <= 30,
            "subido": f[3].isoformat(),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al leer el certificado: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


# ============================================================
# SECUENCIALES
# ============================================================

class SecuencialIn(BaseModel):
    tipo_doc: str = "01"
    ultimo_numero: int
    ubicacion_id: int = 1
    pto_emi: str = "001"


@router.get("/config/secuenciales")
def listar_secuenciales(usuario: dict = Depends(usuario_actual)):
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT s.ubicacion_id, u.nombre, s.pto_emi, s.tipo_doc, s.ultimo_numero
            FROM secuenciales s
            LEFT JOIN ubicaciones u ON u.id = s.ubicacion_id
            ORDER BY s.ubicacion_id, s.pto_emi, s.tipo_doc
        """)
        return [
            {"ubicacion_id": f[0], "ubicacion": f[1], "pto_emi": f[2],
             "tipo_doc": f[3], "ultimo_numero": f[4], "siguiente": f[4] + 1}
            for f in cursor.fetchall()
        ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al leer secuenciales: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.put("/config/secuenciales")
def fijar_secuencial(body: SecuencialIn, usuario: dict = Depends(solo_superadmin)):
    """Permite arrancar una serie desde un número específico."""
    if body.ultimo_numero < 0:
        raise HTTPException(status_code=400, detail="El secuencial no puede ser negativo.")

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            INSERT INTO secuenciales (ubicacion_id, pto_emi, tipo_doc, ultimo_numero)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (ubicacion_id, pto_emi, tipo_doc)
            DO UPDATE SET ultimo_numero = EXCLUDED.ultimo_numero, updated_at = now()
            RETURNING ultimo_numero
        """, (body.ubicacion_id, body.pto_emi, body.tipo_doc, body.ultimo_numero))
        ultimo = cursor.fetchone()[0]
        conexion.commit()
        return {"estado": "ok", "ultimo_numero": ultimo, "siguiente": ultimo + 1}
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al fijar el secuencial: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


# ============================================================
# PUNTOS DE EMISIÓN (series)
# ============================================================

class PuntoEmisionIn(BaseModel):
    ubicacion_id: int
    codigo_estab: str = "001"
    pto_emi: str = "001"
    direccion: str


@router.get("/config/puntos-emision")
def listar_puntos(usuario: dict = Depends(usuario_actual)):
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT p.id, p.ubicacion_id, u.nombre, p.codigo_estab, p.pto_emi,
                   p.direccion, p.activo,
                   (SELECT s.ultimo_numero FROM secuenciales s
                     WHERE s.ubicacion_id = p.ubicacion_id
                       AND s.pto_emi = p.pto_emi
                       AND s.tipo_doc = '01')
            FROM puntos_emision p
            LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
            ORDER BY p.codigo_estab, p.pto_emi
        """)
        return [
            {"id": f[0], "ubicacion_id": f[1], "ubicacion": f[2],
             "codigo_estab": f[3], "pto_emi": f[4], "direccion": f[5],
             "activo": f[6], "ultimo_factura": f[7]}
            for f in cursor.fetchall()
        ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al listar puntos de emisión: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.post("/config/puntos-emision")
def crear_punto(body: PuntoEmisionIn, usuario: dict = Depends(solo_superadmin)):
    """Agrega una serie nueva (por ejemplo, una segunda caja 001-002)."""
    for valor, nombre in ((body.codigo_estab, "establecimiento"), (body.pto_emi, "punto de emisión")):
        if not valor.strip().isdigit() or len(valor.strip()) != 3:
            raise HTTPException(
                status_code=400,
                detail=f"El {nombre} debe tener 3 dígitos (ej: 001).",
            )
    if not body.direccion.strip():
        raise HTTPException(status_code=400, detail="La dirección del establecimiento es obligatoria.")

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            INSERT INTO puntos_emision (ubicacion_id, codigo_estab, pto_emi, direccion, activo)
            VALUES (%s, %s, %s, %s, true)
            RETURNING id
        """, (body.ubicacion_id, body.codigo_estab.strip(),
              body.pto_emi.strip(), body.direccion.strip()))
        punto_id = cursor.fetchone()[0]
        conexion.commit()
        return {
            "estado": "ok",
            "punto_id": punto_id,
            "serie": f"{body.codigo_estab.strip()}-{body.pto_emi.strip()}",
            "mensaje": "Punto de emisión creado.",
        }
    except psycopg2.errors.UniqueViolation:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=400, detail="Esa sede ya tiene ese punto de emisión.")
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al crear el punto de emisión: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.put("/config/puntos-emision/{punto_id}")
def actualizar_punto(punto_id: int, body: PuntoEmisionIn, usuario: dict = Depends(solo_superadmin)):
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            UPDATE puntos_emision
            SET codigo_estab = %s, pto_emi = %s, direccion = %s
            WHERE id = %s
            RETURNING id
        """, (body.codigo_estab.strip(), body.pto_emi.strip(), body.direccion.strip(), punto_id))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Punto de emisión no encontrado.")
        conexion.commit()
        return {"estado": "ok", "mensaje": "Punto de emisión actualizado."}
    except HTTPException:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al actualizar el punto de emisión: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.delete("/config/puntos-emision/{punto_id}")
def desactivar_punto(punto_id: int, usuario: dict = Depends(solo_superadmin)):
    """No se borra: se desactiva, porque las facturas lo referencian."""
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            UPDATE puntos_emision SET activo = false WHERE id = %s RETURNING id
        """, (punto_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Punto de emisión no encontrado.")
        conexion.commit()
        return {"estado": "ok", "mensaje": "Punto de emisión desactivado."}
    except HTTPException:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al desactivar: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass
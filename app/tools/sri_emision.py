# app/tools/sri_emision.py
"""
Emite una factura electrónica contra el sri-core-service.

Toma un pedido, sus detalles y sus pagos, arma el payload que espera el motor,
llama al SRI y guarda el resultado (incluido el XML autorizado) en facturas.

La serie se resuelve por sede + punto de emisión:
    Villas del Rey caja 1 -> 001-001
    Villas del Rey caja 2 -> 001-002
    La Joya               -> 002-001
Cada serie tiene su propio secuencial.
"""
import base64
import os
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

import psycopg2
import psycopg2.extras
import requests

from app.core.certificados import descifrar
from app.core.config import DATABASE_URL

SRI_CORE_URL = os.getenv("SRI_CORE_URL", "").rstrip("/")
TIMEOUT = 90

FORMA_PAGO = {
    "efectivo": "01",
    "transferencia": "20",
    "tarjeta": "19",
    "pedidosya": "20",
}

TIPO_ID = {
    "ruc": "04",
    "cedula": "05",
    "pasaporte": "06",
    "consumidor_final": "07",
}

CONSUMIDOR_FINAL_ID = "9999999999999"


def _config(cursor):
    cursor.execute("""
        SELECT ruc, razon_social, nombre_comercial, direccion, estab, pto_emi,
               regimen, obligado_contab, ambiente, iva_tarifa
        FROM facturacion_config WHERE activo = true ORDER BY id DESC LIMIT 1
    """)
    f = cursor.fetchone()
    if not f:
        raise ValueError("No hay configuración de facturación activa.")
    return {
        "ruc": f[0], "razon_social": f[1], "nombre_comercial": f[2],
        "direccion": f[3], "estab": f[4], "pto_emi": f[5], "regimen": f[6],
        "obligado_contab": f[7], "ambiente": f[8], "iva_tarifa": float(f[9]),
    }


def _punto_emision(cursor, ubicacion_id):
    """Serie (establecimiento + punto de emisión) de esa sede."""
    cursor.execute("""
        SELECT codigo_estab, pto_emi, direccion
        FROM puntos_emision
        WHERE ubicacion_id = %s AND activo = true
        ORDER BY pto_emi
        LIMIT 1
    """, (ubicacion_id,))
    fila = cursor.fetchone()
    if not fila:
        raise ValueError(
            f"La sede {ubicacion_id} no tiene un punto de emisión configurado."
        )
    return {"codigo_estab": fila[0], "pto_emi": fila[1], "direccion": fila[2]}


def _certificado(cursor):
    cursor.execute("""
        SELECT p12_cifrado, iv, password_cifrada, iv_password
        FROM certificados_firma WHERE activo = true ORDER BY id DESC LIMIT 1
    """)
    f = cursor.fetchone()
    if not f:
        raise ValueError("No hay un certificado activo cargado.")
    if not f[3]:
        raise ValueError(
            "El certificado guardado está incompleto (contraseña sin IV). "
            "Vuelve a subirlo desde Configuración."
        )
    p12 = descifrar(bytes(f[0]), bytes(f[1]))
    password = descifrar(bytes(f[2]), bytes(f[3])).decode()
    return p12, password


def _siguiente_secuencial(cursor, ubicacion_id, pto_emi, tipo_doc="01"):
    """Incremento atómico por serie (ubicación + punto de emisión + tipo)."""
    cursor.execute("""
        INSERT INTO secuenciales (ubicacion_id, pto_emi, tipo_doc, ultimo_numero)
        VALUES (%s, %s, %s, 1)
        ON CONFLICT (ubicacion_id, pto_emi, tipo_doc)
        DO UPDATE SET ultimo_numero = secuenciales.ultimo_numero + 1, updated_at = now()
        RETURNING ultimo_numero
    """, (ubicacion_id, pto_emi, tipo_doc))
    return cursor.fetchone()[0]


def _detalles_y_totales(cursor, pedido_id, iva_tarifa):
    """Devuelve (detalles, base, iva, importe) con precios SIN IVA.

    El total del pedido se toma como referencia: el IVA y los centavos por
    redondeo se ajustan para que el importe de la factura coincida exactamente
    con lo cobrado. Si el redondeo de una línea deja una diferencia, se corrige
    el precio unitario de una línea de cantidad 1; si no existe, se separa una
    unidad de una línea con cantidad mayor.
    """
    cursor.execute("SELECT total FROM pedidos WHERE id = %s", (pedido_id,))
    fila_pedido = cursor.fetchone()
    if not fila_pedido:
        raise ValueError("El pedido no existe.")

    cursor.execute("""
        SELECT d.producto_id, pr.nombre, d.nombre_variacion, d.cantidad, d.precio_unitario
        FROM detalles_pedido d
        LEFT JOIN productos pr ON pr.id = d.producto_id
        WHERE d.pedido_id = %s
        ORDER BY d.id
    """, (pedido_id,))
    filas = cursor.fetchall()
    if not filas:
        raise ValueError("El pedido no tiene productos.")

    cent = Decimal("0.01")

    def redondear(valor):
        return valor.quantize(cent, rounding=ROUND_HALF_UP)

    tarifa = Decimal(str(iva_tarifa))
    factor = Decimal("1") + tarifa / Decimal("100")
    total_pedido = redondear(Decimal(str(fila_pedido[0])))
    detalles = []

    for producto_id, nombre, variacion, cantidad, precio in filas:
        cantidad = int(cantidad)
        unit_sin = redondear(Decimal(str(precio)) / factor)
        total_linea = redondear(unit_sin * cantidad)
        detalles.append({
            "codigo": str(producto_id),
            "descripcion": (nombre or "Producto") + (f" {variacion}" if variacion else ""),
            "cantidad": cantidad,
            "precioUnitario": unit_sin,
            "total": total_linea,
            "ivaCodigo": "4",
            "ivaTarifa": iva_tarifa,
            "ivaValor": Decimal("0.00"),
        })

    base = redondear(sum((d["total"] for d in detalles), Decimal("0")))
    base_objetivo = redondear(total_pedido / factor)
    diferencia = redondear(base_objetivo - base)

    if diferencia != 0:
        # 1) Ajustar una línea de cantidad 1 (caso normal)
        candidato = next((d for d in detalles if d["cantidad"] == 1), None)
        if candidato is not None and redondear(candidato["precioUnitario"] + diferencia) > 0:
            candidato["precioUnitario"] = redondear(candidato["precioUnitario"] + diferencia)
            candidato["total"] = candidato["precioUnitario"]
        else:
            # 2) Si no hay línea de cantidad 1, separar una unidad de una línea
            indice = next((i for i, d in enumerate(detalles) if d["cantidad"] > 1), None)
            if indice is None:
                raise ValueError(
                    "No se pudo cuadrar el redondeo del IVA: el pedido no tiene "
                    "una línea con cantidad 1 para ajustar."
                )
            original = detalles[indice]
            unit_ajustada = redondear(original["precioUnitario"] + diferencia)
            if unit_ajustada <= 0:
                raise ValueError("No se pudo cuadrar el redondeo del IVA del pedido.")
            separada = {
                **original,
                "cantidad": 1,
                "precioUnitario": unit_ajustada,
                "total": unit_ajustada,
            }
            original["cantidad"] -= 1
            original["total"] = redondear(original["precioUnitario"] * original["cantidad"])
            detalles.insert(indice + 1, separada)

        base = redondear(sum((d["total"] for d in detalles), Decimal("0")))

    if base != base_objetivo:
        raise ValueError(
            "No se pudo cuadrar el total sin IVA de la factura con el total del pedido."
        )

    iva = redondear(total_pedido - base)
    for d in detalles:
        d["ivaValor"] = redondear(d["total"] * tarifa / Decimal("100"))
        d["precioUnitario"] = float(d["precioUnitario"])
        d["total"] = float(d["total"])
        d["ivaValor"] = float(d["ivaValor"])

    return detalles, float(base), float(iva), float(total_pedido)


def _pagos(cursor, pedido_id, importe, metodo_pedido=None):
    cursor.execute("""
        SELECT tipo, monto FROM transacciones
        WHERE pedido_id = %s ORDER BY id
    """, (pedido_id,))
    filas = cursor.fetchall()

    # Respaldo: pedidos antiguos en efectivo no registraban transacción
    if not filas:
        codigo = FORMA_PAGO.get((metodo_pedido or "").lower())
        if not codigo:
            raise ValueError(
                "El pedido no tiene pagos registrados y su método de pago "
                "no se puede mapear a una forma de pago del SRI."
            )
        return [{"formaPago": codigo, "total": round(importe, 2)}], True

    pagos = []
    for tipo, monto in filas:
        codigo = FORMA_PAGO.get((tipo or "").lower())
        if not codigo:
            raise ValueError(f"Método de pago sin código SRI: {tipo}")
        pagos.append({"formaPago": codigo, "total": round(float(monto), 2)})

    diferencia = round(importe - sum(p["total"] for p in pagos), 2)
    if abs(diferencia) >= 0.01:
        pagos[-1]["total"] = round(pagos[-1]["total"] + diferencia, 2)

    return pagos, False


def _comprador(tipo_identificacion, identificacion, nombre_factura, email):
    tipo = (tipo_identificacion or "consumidor_final").strip().lower()
    if tipo == "consumidor_final":
        return {
            "tipoId": "07",
            "identificacion": CONSUMIDOR_FINAL_ID,
            "razonSocial": "CONSUMIDOR FINAL",
        }
    if tipo not in TIPO_ID:
        raise ValueError("Tipo de identificación inválido.")
    if not identificacion or not nombre_factura:
        raise ValueError("Para facturar con datos necesitas identificación y nombre.")
    return {
        "tipoId": TIPO_ID[tipo],
        "identificacion": identificacion.strip(),
        "razonSocial": nombre_factura.strip(),
    }


def emitir_factura(pedido_id, tipo_identificacion="consumidor_final", identificacion=None,
                   nombre_factura=None, email=None, origen="pos"):
    if not SRI_CORE_URL:
        raise ValueError("SRI_CORE_URL no está configurado en el servidor.")

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        cursor.execute("""
            SELECT p.id, p.total, p.ubicacion_id, p.estado, p.metodo_pago
            FROM pedidos p WHERE p.id = %s
        """, (pedido_id,))
        pedido = cursor.fetchone()
        if not pedido:
            raise ValueError(f"El pedido #{pedido_id} no existe.")
        _, total_pedido, ubicacion_id, estado, metodo_pedido = pedido

        if (estado or "").lower() == "cancelado":
            raise ValueError("No se puede facturar un pedido cancelado.")

        cursor.execute("SELECT id, numero FROM facturas WHERE pedido_id = %s", (pedido_id,))
        ya = cursor.fetchone()
        if ya:
            raise ValueError(f"El pedido #{pedido_id} ya tiene factura {ya[1]}.")

        cfg = _config(cursor)
        punto = _punto_emision(cursor, ubicacion_id)
        p12, password = _certificado(cursor)
        detalles, base, iva, importe = _detalles_y_totales(cursor, pedido_id, cfg["iva_tarifa"])
        pagos, pago_inferido = _pagos(cursor, pedido_id, importe, metodo_pedido)
        comprador = _comprador(tipo_identificacion, identificacion, nombre_factura, email)
        secuencial = _siguiente_secuencial(cursor, ubicacion_id, punto["pto_emi"])
        conexion.commit()

        numero = f"{punto['codigo_estab']}-{punto['pto_emi']}-{secuencial:09d}"

        payload = {
            "p12Base64": base64.b64encode(p12).decode(),
            "p12Password": password,
            "ambiente": cfg["ambiente"],
            "fechaEmision": date.today().strftime("%d/%m/%Y"),
            "secuencial": f"{secuencial:09d}",
            "emisor": {
                "razonSocial": cfg["razon_social"],
                "nombreComercial": cfg["nombre_comercial"] or cfg["razon_social"],
                "ruc": cfg["ruc"],
                "estab": punto["codigo_estab"],
                "ptoEmi": punto["pto_emi"],
                "direccion": punto["direccion"],
                "obligado": "SI" if cfg["obligado_contab"] else "NO",
            },
            "comprador": comprador,
            "totalSinImpuestos": base,
            "totalDescuento": 0.00,
            "importeTotal": importe,
            "pagos": pagos,
            "impuestos": [{"codigoPorcentaje": "4", "baseImponible": base, "valor": iva}],
            "detalles": detalles,
        }

        respuesta = requests.post(
            f"{SRI_CORE_URL}/api/v1/factura", json=payload, timeout=TIMEOUT
        )

        try:
            datos = respuesta.json()
        except Exception:
            datos = {"success": False, "errores": [respuesta.text[:300]]}

        estado_sri = datos.get("estado") or ("AUTORIZADO" if datos.get("success") else "ERROR")

        cursor.execute("""
            INSERT INTO facturas
                (pedido_id, numero, tipo_identificacion, identificacion, nombre_factura,
                 email, subtotal, iva, total, estado, origen, clave_acceso,
                 numero_autorizacion, fecha_autorizacion, estado_sri, ambiente,
                 error_sri, xml_firmado)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            pedido_id, numero,
            comprador["tipoId"], comprador["identificacion"], comprador["razonSocial"],
            (email or ""), base, iva, importe,
            "EMITIDA" if datos.get("success") else "ERROR",
            origen,
            datos.get("claveAcceso"),
            datos.get("numeroAutorizacion"),
            datos.get("fechaAutorizacion"),
            estado_sri,
            cfg["ambiente"],
            None if datos.get("success") else str(datos.get("errores"))[:1000],
            datos.get("xmlFirmado"),
        ))
        factura_id = cursor.fetchone()[0]
        conexion.commit()

        return {
            "estado": "ok" if datos.get("success") else "error",
            "factura_id": factura_id,
            "pedido_id": pedido_id,
            "numero": numero,
            "serie": f"{punto['codigo_estab']}-{punto['pto_emi']}",
            "clave_acceso": datos.get("claveAcceso"),
            "estado_sri": estado_sri,
            "ambiente": cfg["ambiente"],
            "subtotal": base,
            "iva": iva,
            "total": importe,
            "total_pedido": float(total_pedido),
            "diferencia": round(importe - float(total_pedido), 2),
            "pago_inferido": pago_inferido,
            "errores": datos.get("errores"),
        }

    except ValueError:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise ValueError(f"Error al emitir la factura: {type(e).__name__}: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass
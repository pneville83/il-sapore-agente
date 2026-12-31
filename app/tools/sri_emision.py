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
import html
import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import psycopg2
import psycopg2.extras
import requests

from app.core.certificados import descifrar
from app.core.config import DATABASE_URL

SRI_CORE_URL = os.getenv("SRI_CORE_URL", "").rstrip("/")
TIMEOUT = 90

SRI_AUTORIZACION = {
    "1": "https://celcer.sri.gob.ec/comprobantes-electronicos-ws/AutorizacionComprobantesOffline",
    "2": "https://cel.sri.gob.ec/comprobantes-electronicos-ws/AutorizacionComprobantesOffline",
}
SRI_CONSULTA_TIMEOUT = 30
ECUADOR_TZ = timezone(timedelta(hours=-5))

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


def _tag_texto(texto, tag):
    match = re.search(fr"<{tag}>([\s\S]*?)</{tag}>", texto)
    return match.group(1).strip() if match else None


def _generar_clave_acceso(fecha_emision, ruc, ambiente, codigo_estab, pto_emi, secuencial,
                          codigo_numerico="12345678"):
    """Misma clave de 49 dígitos que genera el sri-core-service."""
    if isinstance(fecha_emision, datetime):
        fecha_emision = fecha_emision.date()
    if isinstance(fecha_emision, date):
        fecha_txt = fecha_emision.strftime("%d%m%Y")
    else:
        texto = str(fecha_emision).strip()
        if re.fullmatch(r"\d{2}/\d{2}/\d{4}", texto):
            fecha_txt = texto.replace("/", "")
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", texto):
            fecha_txt = date.fromisoformat(texto).strftime("%d%m%Y")
        elif re.fullmatch(r"\d{8}", texto):
            fecha_txt = texto
        else:
            raise ValueError(f"Fecha de emisión inválida para la clave de acceso: {fecha_emision}")

    base = (
        fecha_txt
        + "01"
        + str(ruc).zfill(13)
        + str(ambiente).zfill(1)
        + (str(codigo_estab) + str(pto_emi)).replace("-", "").zfill(6)
        + str(secuencial).zfill(9)
        + str(codigo_numerico).zfill(8)
        + "1"
    )
    if len(base) != 48:
        raise ValueError(f"La base de la clave de acceso debe tener 48 dígitos y tiene {len(base)}.")

    suma = 0
    factor = 2
    for caracter in reversed(base):
        suma += int(caracter) * factor
        factor = 2 if factor == 7 else factor + 1
    verificador = 11 - (suma % 11)
    if verificador == 11:
        verificador = 0
    if verificador == 10:
        verificador = 1
    return base + str(verificador)


def _fecha_emision_factura(fecha_db, clave_acceso):
    """Fecha original de emisión; se conserva al reintentar."""
    if clave_acceso and len(str(clave_acceso)) >= 8 and str(clave_acceso)[:8].isdigit():
        try:
            return datetime.strptime(str(clave_acceso)[:8], "%d%m%Y").date()
        except ValueError:
            pass
    if isinstance(fecha_db, datetime):
        fecha = fecha_db
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=timezone.utc)
        return fecha.astimezone(ECUADOR_TZ).date()
    if isinstance(fecha_db, date):
        return fecha_db
    raise ValueError("No se pudo determinar la fecha de emisión de la factura fallida.")


def _tipo_id_sri(valor):
    texto = str(valor or "").strip()
    return TIPO_ID.get(texto.lower(), texto)


def _extraer_errores_core(datos, respuesta):
    errores = datos.get("errores")
    if isinstance(errores, str):
        errores = [errores]
    elif not isinstance(errores, list):
        errores = []

    if datos.get("error"):
        errores.append(str(datos["error"]))

    if not errores and not datos.get("success"):
        try:
            texto = (respuesta.text or "").strip()
        except Exception:
            texto = ""
        codigo = getattr(respuesta, "status_code", "?")
        if texto:
            errores.append(f"HTTP {codigo}: {texto[:400]}")
        else:
            errores.append(f"HTTP {codigo} sin detalle")
    return errores


def _texto_errores(errores):
    if errores is None:
        return ""
    if isinstance(errores, str):
        return errores.strip()
    if isinstance(errores, (list, tuple)):
        partes = [str(e).strip() for e in errores if str(e).strip()]
        return " | ".join(partes)
    return str(errores).strip()


def _enviar_al_core(payload):
    try:
        respuesta = requests.post(
            f"{SRI_CORE_URL}/api/v1/factura", json=payload, timeout=TIMEOUT
        )
    except Exception as e:
        mensaje = f"Error de conexión con el servicio de facturación: {e}"
        return {"success": False, "error": mensaje}, [mensaje]
    try:
        datos = respuesta.json()
    except Exception:
        datos = {}
    if not isinstance(datos, dict):
        datos = {}
    errores = _extraer_errores_core(datos, respuesta)
    return datos, errores


def _consultar_autorizacion_sri(clave_acceso, ambiente):
    url = SRI_AUTORIZACION.get(str(ambiente), SRI_AUTORIZACION["2"])
    soap = (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:aut="http://ec.gob.sri.ws.autorizacion"><soapenv:Header/>'
        '<soapenv:Body><aut:autorizacionComprobante>'
        f"<claveAccesoComprobante>{clave_acceso}</claveAccesoComprobante>"
        "</aut:autorizacionComprobante></soapenv:Body></soapenv:Envelope>"
    )
    try:
        respuesta = requests.post(
            url,
            data=soap.encode("utf-8"),
            headers={"Content-Type": "text/xml;charset=UTF-8"},
            timeout=SRI_CONSULTA_TIMEOUT,
        )
    except Exception as e:
        raise ValueError(f"No se pudo consultar el SRI: {e}")
    if respuesta.status_code >= 400:
        raise ValueError(
            f"El SRI respondió HTTP {respuesta.status_code} al consultar la autorización."
        )
    texto = respuesta.text or ""
    bloque = _tag_texto(texto, "autorizacion") or ""
    xml = _tag_texto(bloque, "comprobante")
    if xml:
        xml = html.unescape(xml)
    return {
        "estado": _tag_texto(bloque, "estado"),
        "numero_autorizacion": _tag_texto(bloque, "numeroAutorizacion"),
        "fecha_autorizacion": _tag_texto(bloque, "fechaAutorizacion"),
        "xml": xml,
        "mensajes": re.findall(r"<mensaje>([\s\S]*?)</mensaje>", texto),
    }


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
        fecha_emision = date.today()
        clave_calculada = _generar_clave_acceso(
            fecha_emision, cfg["ruc"], cfg["ambiente"],
            punto["codigo_estab"], punto["pto_emi"], secuencial,
        )

        payload = {
            "p12Base64": base64.b64encode(p12).decode(),
            "p12Password": password,
            "ambiente": cfg["ambiente"],
            "fechaEmision": fecha_emision.strftime("%d/%m/%Y"),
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

        datos, errores = _enviar_al_core(payload)
        estado_sri = datos.get("estado") or ("AUTORIZADO" if datos.get("success") else "ERROR")
        clave_acceso = datos.get("claveAcceso") or clave_calculada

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
            clave_acceso,
            datos.get("numeroAutorizacion"),
            datos.get("fechaAutorizacion"),
            estado_sri,
            cfg["ambiente"],
            None if datos.get("success") else (_texto_errores(errores)[:1000] or None),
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
            "clave_acceso": clave_acceso,
            "estado_sri": estado_sri,
            "ambiente": cfg["ambiente"],
            "subtotal": base,
            "iva": iva,
            "total": importe,
            "total_pedido": float(total_pedido),
            "diferencia": round(importe - float(total_pedido), 2),
            "pago_inferido": pago_inferido,
            "errores": errores,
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


def reintentar_factura(factura_id):
    """Reintenta una factura que quedó en ERROR usando el mismo número y secuencial.

    Primero consulta el SRI con la clave de acceso:
      - Si ya está autorizada, recupera el XML y actualiza la factura.
      - Si no existe en el SRI, reenvía la misma factura (mismo número).
      - Si está en otro estado (en proceso, rechazada), no reenvía y avisa.
    """
    if not SRI_CORE_URL:
        raise ValueError("SRI_CORE_URL no está configurado en el servidor.")

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT f.pedido_id, f.numero, f.fecha, f.tipo_identificacion,
                   f.identificacion, f.nombre_factura, f.clave_acceso,
                   f.estado_sri, f.xml_firmado, f.subtotal, f.iva, f.total,
                   p.ubicacion_id, p.estado, p.total, p.metodo_pago
            FROM facturas f
            JOIN pedidos p ON p.id = f.pedido_id
            WHERE f.id = %s
        """, (factura_id,))
        fila = cursor.fetchone()
        if not fila:
            raise ValueError("La factura no existe.")
        (pedido_id, numero, fecha_factura, tipo_id, identificacion, nombre_factura,
         clave_guardada, estado_sri_guardado, xml_guardado, subtotal_guardado,
         iva_guardado, total_guardado, ubicacion_id, estado_pedido, total_pedido,
         metodo_pedido) = fila

        if (estado_sri_guardado or "").upper() == "AUTORIZADO" and xml_guardado:
            raise ValueError(f"La factura {numero} ya está autorizada.")
        if (estado_pedido or "").lower() == "cancelado":
            raise ValueError("No se puede reintentar la factura de un pedido cancelado.")

        partes = str(numero or "").split("-")
        if len(partes) != 3:
            raise ValueError(f"El número de factura {numero} no tiene el formato esperado.")
        codigo_estab, pto_emi, sec_txt = partes
        try:
            secuencial = int(sec_txt)
        except ValueError:
            raise ValueError(f"El secuencial de la factura {numero} no es válido.")

        cfg = _config(cursor)
        punto = _punto_emision(cursor, ubicacion_id)
        p12, password = _certificado(cursor)
        detalles, base, iva, importe = _detalles_y_totales(cursor, pedido_id, cfg["iva_tarifa"])
        pagos, pago_inferido = _pagos(cursor, pedido_id, importe, metodo_pedido)
        fecha_emision = _fecha_emision_factura(fecha_factura, clave_guardada)
        tipo_id_sri = _tipo_id_sri(tipo_id)
        comprador = {
            "tipoId": tipo_id_sri,
            "identificacion": (identificacion or "").strip(),
            "razonSocial": (nombre_factura or "").strip(),
        }
        if not comprador["identificacion"] or not comprador["razonSocial"]:
            raise ValueError("La factura no tiene los datos completos del comprador.")

        comparaciones = (
            (subtotal_guardado, base), (iva_guardado, iva),
            (total_guardado, importe), (total_pedido, importe),
        )
        if any(a is None or abs(float(a) - float(b)) > 0.005 for a, b in comparaciones):
            raise ValueError(
                "El pedido cambió después del intento fallido; no se puede reutilizar el mismo número."
            )

        clave_calculada = _generar_clave_acceso(
            fecha_emision, cfg["ruc"], cfg["ambiente"],
            codigo_estab, pto_emi, secuencial,
        )
        if clave_guardada and clave_guardada != clave_calculada:
            raise ValueError(
                "La clave guardada no coincide con el número y la fecha de la factura; "
                "no se puede reintentar automáticamente."
            )
        clave_acceso = clave_guardada or clave_calculada

        # Verificar primero si el SRI ya la tiene autorizada (por ejemplo, el fallo
        # pudo ser al consultar la autorización después de recibirla).
        try:
            consulta = _consultar_autorizacion_sri(clave_acceso, cfg["ambiente"])
        except ValueError as e:
            raise ValueError(f"No se pudo verificar la factura {numero} en el SRI: {e}")
        estado_actual = (consulta.get("estado") or "").upper()

        if estado_actual == "AUTORIZADO":
            if not consulta.get("xml"):
                raise ValueError(
                    "El SRI reporta la factura como autorizada, pero no devolvió el XML."
                )
            cursor.execute("""
                UPDATE facturas
                SET estado='EMITIDA', estado_sri='AUTORIZADO', clave_acceso=%s,
                    numero_autorizacion=%s, fecha_autorizacion=%s,
                    error_sri=NULL, xml_firmado=%s
                WHERE id=%s
            """, (
                clave_acceso,
                consulta.get("numero_autorizacion") or clave_acceso,
                consulta.get("fecha_autorizacion"),
                consulta["xml"],
                factura_id,
            ))
            conexion.commit()
            return {
                "estado": "ok",
                "recuperada": True,
                "factura_id": factura_id,
                "pedido_id": pedido_id,
                "numero": numero,
                "clave_acceso": clave_acceso,
                "estado_sri": "AUTORIZADO",
                "ambiente": cfg["ambiente"],
                "subtotal": base,
                "iva": iva,
                "total": importe,
                "total_pedido": float(total_pedido),
                "errores": [],
            }

        if estado_actual:
            raise ValueError(
                f"El SRI reporta la factura {numero} en estado {estado_actual}. No se reenvió."
            )

        payload = {
            "p12Base64": base64.b64encode(p12).decode(),
            "p12Password": password,
            "ambiente": cfg["ambiente"],
            "fechaEmision": fecha_emision.strftime("%d/%m/%Y"),
            "secuencial": f"{secuencial:09d}",
            "emisor": {
                "razonSocial": cfg["razon_social"],
                "nombreComercial": cfg["nombre_comercial"] or cfg["razon_social"],
                "ruc": cfg["ruc"],
                "estab": codigo_estab,
                "ptoEmi": pto_emi,
                "direccion": punto["direccion"] or cfg["direccion"],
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

        datos, errores = _enviar_al_core(payload)
        estado_sri = datos.get("estado") or ("AUTORIZADO" if datos.get("success") else "ERROR")
        clave_final = datos.get("claveAcceso") or clave_acceso

        if datos.get("success"):
            cursor.execute("""
                UPDATE facturas
                SET estado='EMITIDA', estado_sri=%s, clave_acceso=%s,
                    numero_autorizacion=%s, fecha_autorizacion=%s,
                    error_sri=NULL, xml_firmado=%s
                WHERE id=%s
            """, (
                estado_sri, clave_final,
                datos.get("numeroAutorizacion"), datos.get("fechaAutorizacion"),
                datos.get("xmlFirmado"), factura_id,
            ))
        else:
            cursor.execute("""
                UPDATE facturas
                SET estado='ERROR', estado_sri=%s,
                    clave_acceso=COALESCE(clave_acceso, %s),
                    error_sri=%s
                WHERE id=%s
            """, (estado_sri, clave_final, (_texto_errores(errores)[:1000] or None), factura_id))
        conexion.commit()

        return {
            "estado": "ok" if datos.get("success") else "error",
            "recuperada": False,
            "factura_id": factura_id,
            "pedido_id": pedido_id,
            "numero": numero,
            "clave_acceso": clave_final,
            "estado_sri": estado_sri,
            "ambiente": cfg["ambiente"],
            "subtotal": base,
            "iva": iva,
            "total": importe,
            "total_pedido": float(total_pedido),
            "pago_inferido": pago_inferido,
            "errores": errores,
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
        raise ValueError(f"Error al reintentar la factura: {type(e).__name__}: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass
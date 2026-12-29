# app/tools/ride.py
"""
Genera el RIDE (representación impresa) de una factura electrónica a partir
del XML autorizado que ya está guardado en la tabla facturas.

No consulta la base ni guarda archivos: recibe el XML y devuelve los bytes
del PDF. El endpoint que lo usa se encarga de los permisos y de obtener la
fecha/hora de autorización.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.pdfgen import canvas
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

INK = colors.HexColor("#1A1A1A")
BORDER = colors.HexColor("#2F2F2F")
GRAY = colors.HexColor("#555555")
LIGHT = colors.HexColor("#F2F2F2")
ROW_LIGHT = colors.HexColor("#FAFAFA")
GREEN = colors.HexColor("#1E7A3C")
RED = colors.HexColor("#B42318")
WHITE = colors.white

# Ecuador continental no cambia de hora; usar un offset fijo evita depender
# de que el contenedor tenga instalado el paquete tzdata.
ECUADOR_TZ = timezone(timedelta(hours=-5))
LOGO_PATH = Path(__file__).resolve().parents[1] / "assets" / "logo_ilsapore.png"

AMBIENTES = {"1": "PRUEBAS", "2": "PRODUCCIÓN"}
TIPOS_EMISION = {"1": "NORMAL", "2": "CONTINGENCIA"}
TIPOS_IDENTIFICACION = {
    "04": "RUC",
    "05": "CÉDULA",
    "06": "PASAPORTE",
    "07": "CONSUMIDOR FINAL",
    "08": "IDENTIFICACIÓN DEL EXTERIOR",
}
FORMAS_PAGO = {
    "01": "Efectivo",
    "16": "Tarjeta de débito",
    "17": "Dinero electrónico",
    "18": "Vales",
    "19": "Tarjeta de crédito",
    "20": "Transferencia",
    "21": "Endoso de títulos",
}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(node, name: str, default: str = "") -> str:
    for element in node.iter():
        if _local(element.tag) == name:
            value = (element.text or "").strip()
            if value:
                return value
    return default


def _elements(node, name: str):
    return [element for element in node.iter() if _local(element.tag) == name]


def _esc(value) -> str:
    return escape(str(value if value is not None else ""))


def _valor(value, default="-") -> str:
    value = str(value or "").strip()
    return value if value else default


def _impuesto_iva(node):
    impuestos = _elements(node, "impuesto")
    for impuesto in impuestos:
        if _text(impuesto, "codigo") == "2":
            return impuesto
    return impuestos[0] if impuestos else None


def _tarifa_label(valor: str) -> str:
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return "IVA"
    return f"IVA {numero:g}%"


def _fecha_autorizacion_ecuador(valor) -> str:
    if isinstance(valor, datetime):
        fecha = valor
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=timezone.utc)
        return fecha.astimezone(ECUADOR_TZ).strftime("%d/%m/%Y %H:%M:%S")
    return _valor(valor, "—")


def _estilo(nombre, size=8, leading=None, align=TA_LEFT, color=INK,
            font="Helvetica", after=0):
    return ParagraphStyle(
        nombre,
        fontName=font,
        fontSize=size,
        leading=leading or size + 2,
        alignment=align,
        textColor=color,
        spaceAfter=after,
    )


def _clave_lineas(valor: str, ancho: int = 25) -> str:
    valor = _esc(valor)
    return "<br/>".join(valor[i:i + ancho] for i in range(0, len(valor), ancho))


def _datos_xml(xml_firmado, fecha_autorizacion, estado_sri, numero_autorizacion):
    if isinstance(xml_firmado, bytes):
        xml_firmado = xml_firmado.decode("utf-8")
    root = ET.fromstring(xml_firmado)

    detalles = []
    for detalle in _elements(root, "detalle"):
        impuesto = _impuesto_iva(detalle)
        detalles.append({
            "codigo": _text(detalle, "codigoPrincipal"),
            "descripcion": _text(detalle, "descripcion"),
            "cantidad": _text(detalle, "cantidad"),
            "precio_unitario": _text(detalle, "precioUnitario"),
            "descuento": _text(detalle, "descuento", "0.00"),
            "total": _text(detalle, "precioTotalSinImpuesto"),
            "tarifa": _text(impuesto, "tarifa", "") if impuesto is not None else "",
            "iva": _text(impuesto, "valor", "0.00") if impuesto is not None else "0.00",
        })

    impuesto_resumen = None
    for impuesto in _elements(root, "totalImpuesto"):
        if _text(impuesto, "codigo") == "2":
            impuesto_resumen = impuesto
            break
    if impuesto_resumen is None:
        resumenes = _elements(root, "totalImpuesto")
        impuesto_resumen = resumenes[0] if resumenes else None

    clave = _text(root, "claveAcceso")
    numero_autorizacion = numero_autorizacion or clave
    tarifa = detalles[0]["tarifa"] if detalles else ""
    if not tarifa and impuesto_resumen is not None:
        tarifa = _text(impuesto_resumen, "tarifa", "")

    tipo_id = _text(root, "tipoIdentificacionComprador")
    tipo_id_label = TIPOS_IDENTIFICACION.get(tipo_id, tipo_id)

    info_adicional = []
    for campo in _elements(root, "campoAdicional"):
        nombre_campo = campo.get("nombre") or "Información"
        valor_campo = (campo.text or "").strip()
        if valor_campo:
            info_adicional.append((nombre_campo, valor_campo))

    return {
        "numero": f"{_text(root, 'estab')}-{_text(root, 'ptoEmi')}-{_text(root, 'secuencial')}",
        "fecha_emision": _text(root, "fechaEmision"),
        "fecha_autorizacion": _fecha_autorizacion_ecuador(fecha_autorizacion),
        "estado": (estado_sri or "AUTORIZADO").upper(),
        "numero_autorizacion": numero_autorizacion,
        "clave_acceso": clave,
        "ambiente": AMBIENTES.get(_text(root, "ambiente"), _text(root, "ambiente")),
        "tipo_emision": TIPOS_EMISION.get(_text(root, "tipoEmision"), _text(root, "tipoEmision")),
        "ruc": _text(root, "ruc"),
        "razon_social": _text(root, "razonSocial"),
        "nombre_comercial": _text(root, "nombreComercial"),
        "direccion_matriz": _text(root, "dirMatriz"),
        "direccion_establecimiento": _text(root, "dirEstablecimiento"),
        "obligado_contabilidad": _text(root, "obligadoContabilidad"),
        "tipo_identificacion": f"{tipo_id_label} ({tipo_id})" if tipo_id_label != tipo_id else tipo_id,
        "identificacion": _text(root, "identificacionComprador"),
        "razon_social_comprador": _text(root, "razonSocialComprador"),
        "moneda": _text(root, "moneda", "DÓLAR").replace("DOLAR", "DÓLAR"),
        "total_sin_impuestos": _text(root, "totalSinImpuestos", "0.00"),
        "total_descuento": _text(root, "totalDescuento", "0.00"),
        "propina": _text(root, "propina", "0.00"),
        "iva": _text(impuesto_resumen, "valor", "0.00") if impuesto_resumen is not None else "0.00",
        "importe_total": _text(root, "importeTotal", "0.00"),
        "tarifa": tarifa,
        "detalles": detalles,
        "pagos": [
            {
                "codigo": _text(pago, "formaPago"),
                "descripcion": FORMAS_PAGO.get(_text(pago, "formaPago"), _text(pago, "formaPago")),
                "total": _text(pago, "total"),
            }
            for pago in _elements(root, "pago")
        ],
        "info_adicional": info_adicional,
    }


def _pie_de_pagina(canvas_obj, doc):
    canvas_obj.saveState()
    canvas_obj.setStrokeColor(BORDER)
    canvas_obj.setLineWidth(0.5)
    canvas_obj.line(1.2 * cm, 1.25 * cm, A4[0] - 1.2 * cm, 1.25 * cm)
    canvas_obj.setFillColor(GRAY)
    canvas_obj.setFont("Helvetica", 7)
    canvas_obj.drawString(
        1.2 * cm,
        0.98 * cm,
        "Este documento es una representación impresa de un comprobante electrónico autorizado por el SRI. "
        "Verifique su autenticidad en www.sri.gob.ec con el número de autorización.",
    )
    canvas_obj.restoreState()


class _NumberedCanvas(canvas.Canvas):
    """Dibuja 'Página X de Y' al final, cuando ya se conoce el total de páginas."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        page_count = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.saveState()
            self.setFont("Helvetica", 7)
            self.setFillColor(GRAY)
            self.drawRightString(
                A4[0] - 1.2 * cm,
                0.62 * cm,
                f"Página {self._pageNumber} de {page_count}",
            )
            self.restoreState()
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)


def generar_ride_pdf(xml_firmado, fecha_autorizacion=None, estado_sri="AUTORIZADO",
                     numero_autorizacion=None) -> bytes:
    """Devuelve el RIDE en PDF a partir del XML autorizado."""
    datos = _datos_xml(xml_firmado, fecha_autorizacion, estado_sri, numero_autorizacion)

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=1.2 * cm,
        rightMargin=1.2 * cm,
        topMargin=1.0 * cm,
        bottomMargin=1.5 * cm,
    )

    style_value = _estilo("valor", 7.8, leading=9.5)
    style_label = _estilo("label", 6.8, leading=8, font="Helvetica-Bold")
    style_section = _estilo("seccion", 7.2, font="Helvetica-Bold")
    style_company = _estilo("company", 8.8, align=TA_CENTER, font="Helvetica-Bold")
    style_ruc = _estilo("ruc", 9.5, font="Helvetica-Bold")
    style_factura = _estilo("factura", 15, align=TA_CENTER, font="Helvetica-Bold")
    style_numero = _estilo("numero", 8.5, font="Helvetica-Bold")
    style_key = _estilo("key", 6.7, leading=8, font="Courier")
    style_small = _estilo("small", 7.3, leading=9)
    style_status = _estilo(
        "status", 7.3,
        color=GREEN if datos["estado"] == "AUTORIZADO" else RED,
        font="Helvetica-Bold",
    )

    # Logo
    if LOGO_PATH.exists():
        logo = Image(str(LOGO_PATH), width=3.4 * cm, height=3.4 * cm, mask="auto")
        logo.hAlign = "LEFT"
    else:
        logo = Paragraph("<b>IL SAPORE</b>", _estilo("logo_fallback", 16, align=TA_CENTER))

    # Caja del emisor
    emisor_data = [
        [Paragraph(f'<b>{_esc(_valor(datos["razon_social"]))}</b>', style_company), ""],
        [Paragraph("NOMBRE COMERCIAL", style_label), Paragraph(_esc(_valor(datos["nombre_comercial"])), style_value)],
        [Paragraph("DIR. MATRIZ", style_label), Paragraph(_esc(_valor(datos["direccion_matriz"])), style_value)],
        [Paragraph("DIR. SUCURSAL", style_label), Paragraph(_esc(_valor(datos["direccion_establecimiento"])), style_value)],
        [Paragraph("OBLIGADO A LLEVAR CONTABILIDAD", style_label), Paragraph(_esc(_valor(datos["obligado_contabilidad"])), style_value)],
    ]
    emisor = Table(emisor_data, colWidths=[5.2 * cm, 4.8 * cm])
    emisor.setStyle(TableStyle([
        ("SPAN", (0, 0), (1, 0)),
        ("BOX", (0, 0), (-1, -1), 0.8, INK),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    # Caja derecha: RUC, factura, autorización y clave
    clave_lineas = _clave_lineas(datos["clave_acceso"])
    derecha = [
        Paragraph(f'R.U.C.: {_esc(_valor(datos["ruc"]))}', style_ruc),
        Paragraph("F A C T U R A", style_factura),
        Paragraph(f'No.: {_esc(_valor(datos["numero"]))}', style_numero),
        Paragraph(_esc(datos["estado"]), style_status),
        Paragraph("Número de autorización:", style_label),
        Paragraph(_clave_lineas(datos["numero_autorizacion"]), style_key),
        Paragraph("Fecha y hora de autorización:", style_label),
        Paragraph(_esc(datos["fecha_autorizacion"]), style_small),
        Paragraph(f'<b>Ambiente:</b> {_esc(_valor(datos["ambiente"]))}', style_small),
        Paragraph(f'<b>Emisión:</b> {_esc(_valor(datos["tipo_emision"]))}', style_small),
        Paragraph("CLAVE DE ACCESO", style_label),
        Paragraph(clave_lineas, style_key),
    ]

    encabezado = Table([[ [logo, Spacer(1, 2), emisor], derecha ]],
                       colWidths=[10.4 * cm, 8.2 * cm])
    encabezado.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (0, 0), 0),
        ("RIGHTPADDING", (0, 0), (0, 0), 0),
        ("TOPPADDING", (0, 0), (0, 0), 0),
        ("BOTTOMPADDING", (0, 0), (0, 0), 0),
        ("LEFTPADDING", (1, 0), (1, 0), 8),
        ("RIGHTPADDING", (1, 0), (1, 0), 8),
        ("TOPPADDING", (1, 0), (1, 0), 8),
        ("BOTTOMPADDING", (1, 0), (1, 0), 8),
        ("BOX", (1, 0), (1, 0), 0.8, INK),
    ]))

    # Cliente
    cliente_data = [
        [
            Paragraph("RAZÓN SOCIAL / NOMBRES Y APELLIDOS", style_label),
            Paragraph(_esc(_valor(datos["razon_social_comprador"])), style_value),
            Paragraph("IDENTIFICACIÓN", style_label),
            Paragraph(_esc(_valor(datos["identificacion"])), style_value),
        ],
        [
            Paragraph("FECHA EMISIÓN", style_label),
            Paragraph(_esc(_valor(datos["fecha_emision"])), style_value),
            Paragraph("TIPO IDENTIFICACIÓN", style_label),
            Paragraph(_esc(_valor(datos["tipo_identificacion"])), style_value),
        ],
    ]
    cliente = Table(cliente_data, colWidths=[4.7 * cm, 5.9 * cm, 3.2 * cm, 4.8 * cm])
    cliente.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.8, INK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))

    # Detalle
    detalle_head = _estilo("detalle_head", 6.5, leading=7.5, font="Helvetica-Bold")
    detalle_body = _estilo("detalle_body", 7.6, leading=9)
    detalle_centro = _estilo("detalle_centro", 7.6, leading=9, align=TA_CENTER)
    detalle_derecha = _estilo("detalle_derecha", 7.6, leading=9, align=TA_RIGHT)
    encabezados = [
        ("CÓDIGO PRINCIPAL", TA_CENTER),
        ("CANT.", TA_CENTER),
        ("DESCRIPCIÓN", TA_LEFT),
        ("DETALLE", TA_LEFT),
        ("PRECIO UNITARIO", TA_RIGHT),
        ("DESCUENTO", TA_RIGHT),
        ("TOTAL", TA_RIGHT),
    ]
    filas_detalle = [[
        Paragraph(texto, _estilo(f"det_h_{i}", size=6.5, leading=7.5, align=alineacion,
                                 font="Helvetica-Bold"))
        for i, (texto, alineacion) in enumerate(encabezados)
    ]]
    for detalle in datos["detalles"]:
        filas_detalle.append([
            Paragraph(_esc(detalle["codigo"]), detalle_centro),
            Paragraph(_esc(detalle["cantidad"]), detalle_centro),
            Paragraph(_esc(detalle["descripcion"]), detalle_body),
            Paragraph("—", detalle_body),
            Paragraph(_esc(detalle["precio_unitario"]), detalle_derecha),
            Paragraph(_esc(detalle["descuento"]), detalle_derecha),
            Paragraph(_esc(detalle["total"]), detalle_derecha),
        ])
    detalle_tabla = Table(
        filas_detalle,
        colWidths=[2.0 * cm, 1.2 * cm, 6.2 * cm, 2.4 * cm, 2.2 * cm, 1.8 * cm, 2.8 * cm],
        repeatRows=1,
    )
    detalle_tabla.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.45, INK),
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    # Información adicional
    info_items = [Paragraph("INFORMACIÓN ADICIONAL", style_section)]
    for nombre_campo, valor_campo in datos["info_adicional"]:
        info_items.append(
            Paragraph(f"<b>{_esc(nombre_campo)}:</b> {_esc(valor_campo)}", style_value)
        )
    if len(info_items) == 1:
        info_items.append(Paragraph(
            "Sin información adicional registrada.",
            _estilo("info_vacio", 7.2, color=GRAY),
        ))
    info_box = Table([[item] for item in info_items], colWidths=[8.4 * cm])
    info_box.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.8, INK),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    # Resumen de valores
    tarifa_label = _tarifa_label(datos["tarifa"])
    resumen_data = [
        ["SUBTOTAL 15%", datos["total_sin_impuestos"]],
        ["SUBTOTAL 0%", "0.00"],
        ["SUBTOTAL NO OBJETO DE IVA", "0.00"],
        ["SUBTOTAL SIN IMPUESTOS", datos["total_sin_impuestos"]],
        ["SUBTOTAL EXENTO DE IVA", "0.00"],
        ["DESCUENTO", datos["total_descuento"]],
        ["ICE", "0.00"],
        [tarifa_label, datos["iva"]],
        ["ADICIONAL", "0.00"],
        ["PROPINA", datos["propina"]],
        ["VALOR TOTAL", datos["importe_total"]],
    ]
    resumen = Table(resumen_data, colWidths=[6.0 * cm, 3.6 * cm])
    resumen.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.45, INK),
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.2),
        ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("BACKGROUND", (0, -1), (-1, -1), LIGHT),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    totales = Table([[info_box, resumen]], colWidths=[8.4 * cm, 10.2 * cm])
    totales.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (0, 0), 0),
        ("BOTTOMPADDING", (0, 0), (0, 0), 0),
        ("LEFTPADDING", (1, 0), (1, 0), 6),
        ("RIGHTPADDING", (1, 0), (1, 0), 0),
        ("TOPPADDING", (1, 0), (1, 0), 0),
        ("BOTTOMPADDING", (1, 0), (1, 0), 0),
    ]))

    # Forma de pago
    pago_filas = []
    if datos["pagos"]:
        for pago in datos["pagos"]:
            pago_filas.append([
                Paragraph(f'{_esc(pago["codigo"])} - {_esc(pago["descripcion"])}', style_value),
                Paragraph(f'${_esc(pago["total"])}', _estilo("pago_total", 7.8, leading=9.5, align=TA_RIGHT)),
            ])
    else:
        pago_filas.append([Paragraph("—", style_value), Paragraph("—", style_value)])
    pago_tabla = Table(pago_filas, colWidths=[14.0 * cm, 4.6 * cm])
    pago_tabla.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    story = [
        encabezado,
        Spacer(1, 6),
        cliente,
        Spacer(1, 4),
        detalle_tabla,
        Spacer(1, 6),
        totales,
        Spacer(1, 6),
        Paragraph("FORMA DE PAGO:", style_section),
        pago_tabla,
    ]

    doc.build(
        story,
        onFirstPage=_pie_de_pagina,
        onLaterPages=_pie_de_pagina,
        canvasmaker=_NumberedCanvas,
    )
    return buffer.getvalue()

# app/api/pos.py
"""
Endpoints del POS (panel React).

Todos exigen el token firmado que devuelve POST /login (app/core/security.py).
Leen y escriben el MISMO esquema que usa el agente: un pedido hecho en el POS
y uno hecho por el bot deben ser indistinguibles.

Reglas de dinero:
  - transacciones = pagos de pedidos (tipo = método) + movimientos de
    liquidación (pedido_id NULL, cuenta='LIQUIDACION').
  - gastos = egresos del negocio o retiros personales.
  - Los gastos solo se pagan en efectivo o desde el banco.
  - Tarjeta y Pedidos Ya son canales: su dinero se usa al liquidar.
"""
import ast
from typing import List, Optional

import psycopg2
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel

from app.core.config import DATABASE_URL
from app.core.security import verificar_token
from app.tools.gastos import registrar_gasto
from app.tools.pedidos import crear_pedido_pos

router = APIRouter()


def _limpiar_error_sri(valor):
    """Convierte errores antiguos guardados como lista en texto legible."""
    if valor is None:
        return None
    texto = str(valor).strip()
    if not texto or texto.lower() in ("none", "null"):
        return None
    if texto.startswith("[") and texto.endswith("]"):
        try:
            datos = ast.literal_eval(texto)
        except Exception:
            return texto
        if isinstance(datos, (list, tuple)):
            partes = [str(x).strip() for x in datos if str(x).strip()]
            return " | ".join(partes) if partes else None
    return texto


# ============================================================
# AUTENTICACIÓN
# ============================================================

def usuario_actual(authorization: Optional[str] = Header(None)) -> dict:
    """Valida el token y devuelve id, username, rol y ubicacion_id."""
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()

    usuario_id = verificar_token(token)
    if not usuario_id:
        raise HTTPException(
            status_code=401,
            detail="Sesión inválida o expirada. Vuelve a iniciar sesión.",
        )

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute(
            "SELECT id, username, rol, ubicacion_id FROM usuarios WHERE id = %s",
            (usuario_id,),
        )
        fila = cursor.fetchone()
        if not fila:
            raise HTTPException(status_code=401, detail="Usuario no encontrado.")
        return {
            "id": fila[0],
            "username": fila[1],
            "rol": fila[2],
            "ubicacion_id": fila[3],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error validando la sesión: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


def ubicacion_permitida(usuario: dict, ubicacion_id: Optional[int]) -> int:
    """
    Superadmin: elige sede (por defecto la 1).
    Admin: atado a su sede; si pide otra, 403.
    """
    if usuario["rol"] == "superadmin":
        return int(ubicacion_id or 1)
    if usuario["ubicacion_id"] is None:
        raise HTTPException(status_code=403, detail="Tu usuario no tiene sede asignada.")
    if ubicacion_id and int(ubicacion_id) != int(usuario["ubicacion_id"]):
        raise HTTPException(status_code=403, detail="No puedes operar en otra sede.")
    return int(usuario["ubicacion_id"])


# ============================================================
# HELPERS DE DINERO
# ============================================================

def _saldos_caja(cursor, ubic):
    """
    Saldo por método: pagos + liquidaciones + aportes − gastos − compras.
    Los aportes son efectivo que entra a la caja (cambio inicial, refuerzo).
    """
    cursor.execute("""
        SELECT t.tipo, COALESCE(SUM(t.monto), 0)
        FROM transacciones t
        WHERE (%(ubic)s IS NULL OR t.ubicacion_id = %(ubic)s)
        GROUP BY t.tipo
    """, {"ubic": ubic})
    ingresos = dict(cursor.fetchall())

    cursor.execute("""
        SELECT metodo_pago, COALESCE(SUM(monto), 0)
        FROM gastos
        WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
        GROUP BY metodo_pago
    """, {"ubic": ubic})
    gastos = dict(cursor.fetchall())

    cursor.execute("""
        SELECT metodo_pago, COALESCE(SUM(monto), 0)
        FROM compras
        WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
        GROUP BY metodo_pago
    """, {"ubic": ubic})
    compras = dict(cursor.fetchall())

    cursor.execute("""
        SELECT COALESCE(SUM(monto), 0)
        FROM caja_aportes
        WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
    """, {"ubic": ubic})
    aportes = float(cursor.fetchone()[0])

    saldos = {
        metodo: round(
            float(ingresos.get(metodo, 0))
            - float(gastos.get(metodo, 0))
            - float(compras.get(metodo, 0)),
            2,
        )
        for metodo in ("efectivo", "transferencia", "tarjeta", "pedidosya")
    }

    saldos["efectivo"] = round(saldos["efectivo"] + aportes, 2)
    return saldos


# ============================================================
# PRODUCTOS
# ============================================================

_SQL_PRODUCTOS = """
    SELECT
        p.id,
        p.nombre,
        p.categoria,
        p.disponible,
        (
            SELECT pu.precio
            FROM precios_ubicacion pu
            WHERE pu.producto_id = p.id
              AND pu.variacion_id IS NULL
              AND pu.ubicacion_id = %(ubic)s
            LIMIT 1
        ) AS precio,
        (
            SELECT pu.costo
            FROM precios_ubicacion pu
            WHERE pu.producto_id = p.id
              AND pu.variacion_id IS NULL
              AND pu.ubicacion_id = %(ubic)s
            LIMIT 1
        ) AS costo,
        (
            SELECT json_agg(json_build_object(
                       'id', v.id,
                       'nombre_variacion', v.nombre_variacion,
                       'precio', pv.precio,
                       'costo', pv.costo
                   ) ORDER BY v.id)
            FROM variaciones_producto v
            JOIN precios_ubicacion pv
              ON pv.variacion_id = v.id
             AND pv.ubicacion_id = %(ubic)s
            WHERE v.producto_id = p.id
        ) AS variaciones
    FROM productos p
    WHERE {condicion_producto}
      AND EXISTS (
          SELECT 1 FROM precios_ubicacion pux
          WHERE pux.producto_id = p.id
            AND pux.ubicacion_id = %(ubic)s
            {condicion_precio}
      )
    ORDER BY p.categoria, p.nombre
"""


def _listar_productos(ubicacion_id: int, solo_disponibles: bool):
    if solo_disponibles:
        condicion_producto = "p.disponible = TRUE"
        condicion_precio = "AND pux.disponible = TRUE"
    else:
        condicion_producto = "TRUE"
        condicion_precio = ""

    sql = _SQL_PRODUCTOS.format(
        condicion_producto=condicion_producto,
        condicion_precio=condicion_precio,
    )

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute(sql, {"ubic": ubicacion_id})
        filas = cursor.fetchall()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al listar productos: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass

    resultado = []
    for pid, nombre, categoria, disponible, precio, costo, variaciones in filas:
        variaciones_limpias = []
        for v in (variaciones or []):
            variaciones_limpias.append({
                "id": v["id"],
                "nombre_variacion": v["nombre_variacion"],
                "precio": float(v["precio"]) if v["precio"] is not None else None,
                "costo": float(v["costo"]) if v.get("costo") is not None else None,
            })
        resultado.append({
            "id": pid,
            "nombre": nombre,
            "categoria": categoria,
            "disponible": disponible,
            "precio": float(precio) if precio is not None else None,
            "costo": float(costo) if costo is not None else None,
            "variaciones": variaciones_limpias,
        })
    return resultado


@router.get("/productos/disponibles")
def productos_disponibles(
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    ubic = ubicacion_permitida(usuario, ubicacion_id)
    return _listar_productos(ubic, solo_disponibles=True)


@router.get("/productos/todos")
def productos_todos(
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    ubic = ubicacion_permitida(usuario, ubicacion_id)
    return _listar_productos(ubic, solo_disponibles=False)


# ============================================================
# UBICACIONES
# ============================================================

@router.get("/ubicaciones")
def listar_ubicaciones(usuario: dict = Depends(usuario_actual)):
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        if usuario["rol"] == "superadmin":
            cursor.execute("SELECT id, nombre FROM ubicaciones ORDER BY id")
        else:
            cursor.execute(
                "SELECT id, nombre FROM ubicaciones WHERE id = %s",
                (usuario["ubicacion_id"],),
            )
        return [{"id": f[0], "nombre": f[1]} for f in cursor.fetchall()]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al listar ubicaciones: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


# ============================================================
# PEDIDOS
# ============================================================

class ItemPedido(BaseModel):
    producto_id: int
    cantidad: int = 1
    variacion_id: Optional[int] = None
    nombre_variacion: Optional[str] = None


class PagoPedido(BaseModel):
    forma_pago: str
    monto: float


class ClientePos(BaseModel):
    nombre: Optional[str] = None
    whatsapp: Optional[str] = None
    identificacion: Optional[str] = None


class PedidoPos(BaseModel):
    productos: List[ItemPedido]
    pagos: List[PagoPedido] = []
    direccion_mz: Optional[str] = None
    direccion_villa: Optional[str] = None
    etapa: Optional[str] = None
    observaciones: str = ""
    cliente: Optional[ClientePos] = None
    ubicacion_id: Optional[int] = None


@router.post("/pedidos")
def crear_pedido_pos_endpoint(body: PedidoPos, usuario: dict = Depends(usuario_actual)):
    ubic = ubicacion_permitida(usuario, body.ubicacion_id)

    resultado = crear_pedido_pos(
        items=[i.model_dump() for i in body.productos],
        pagos=[p.model_dump() for p in body.pagos],
        ubicacion_id=ubic,
        cliente_datos=body.cliente.model_dump() if body.cliente else None,
        direccion_mz=body.direccion_mz,
        direccion_villa=body.direccion_villa,
        etapa=body.etapa,
        observaciones=body.observaciones,
    )

    if resultado.get("estado") != "ok":
        raise HTTPException(
            status_code=400,
            detail=resultado.get("mensaje", "No se pudo crear el pedido."),
        )

    return resultado


# ============================================================
# REPORTES
# ============================================================

@router.get("/reportes/resumen")
def reporte_resumen(
    fecha: Optional[str] = None,
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """
    Resumen financiero del día para el POS.

    - Admin: siempre su sede.
    - Superadmin: la sede que pida; sin ubicacion_id devuelve todas juntas.
    - Los retiros personales NO reducen la ganancia del negocio.
    """
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        cursor.execute("""
            SELECT COALESCE(%s::date,
                   (CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)
        """, (fecha,))
        dia = cursor.fetchone()[0]

        params = {"ubic": ubic, "fecha": dia}

        cursor.execute("""
            SELECT COUNT(*), COALESCE(SUM(p.total), 0)
            FROM pedidos p
            WHERE (%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)
              AND (p.fecha AT TIME ZONE 'America/Guayaquil')::date = %(fecha)s
              AND COALESCE(p.estado, '') <> 'Cancelado'
        """, params)
        num_pedidos, total_vendido = cursor.fetchone()

        cursor.execute("""
            SELECT COALESCE(SUM(d.cantidad * pu.costo), 0)
            FROM pedidos p
            JOIN detalles_pedido d ON d.pedido_id = p.id
            JOIN precios_ubicacion pu
              ON pu.producto_id = d.producto_id
             AND pu.ubicacion_id = p.ubicacion_id
             AND (
                   (pu.variacion_id IS NULL AND d.variacion_id IS NULL)
                   OR pu.variacion_id = d.variacion_id
                 )
            WHERE (%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)
              AND (p.fecha AT TIME ZONE 'America/Guayaquil')::date = %(fecha)s
              AND COALESCE(p.estado, '') <> 'Cancelado'
        """, params)
        costo_productos = cursor.fetchone()[0]

        cursor.execute("""
            SELECT tipo, COALESCE(SUM(monto), 0)
            FROM gastos
            WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
              AND (fecha AT TIME ZONE 'America/Guayaquil')::date = %(fecha)s
            GROUP BY tipo
        """, params)
        gastos = dict(cursor.fetchall())
        gastos_negocio = gastos.get("negocio", 0)
        gastos_personal = gastos.get("personal", 0)

        cursor.execute("""
            SELECT COALESCE(SUM(monto), 0)
            FROM compras
            WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
              AND (fecha AT TIME ZONE 'America/Guayaquil')::date = %(fecha)s
        """, params)
        total_compras = cursor.fetchone()[0]

        cursor.execute("""
            SELECT t.tipo, COALESCE(SUM(t.monto), 0)
            FROM transacciones t
            JOIN pedidos p ON p.id = t.pedido_id
            WHERE (%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)
              AND (p.fecha AT TIME ZONE 'America/Guayaquil')::date = %(fecha)s
              AND COALESCE(p.estado, '') <> 'Cancelado'
            GROUP BY t.tipo
            ORDER BY t.tipo
        """, params)
        por_metodo = [
            {
                "tipo": tipo,
                "monto": float(monto),
                "es_caja": tipo in ("efectivo", "transferencia", "tarjeta"),
            }
            for tipo, monto in cursor.fetchall()
        ]

        venta = float(total_vendido)
        costo = float(costo_productos)
        bruta = venta - costo
        neta = bruta - float(gastos_negocio)

        return {
            "fecha": dia.isoformat(),
            "ubicacion_id": ubic,
            "todas_las_sedes": ubic is None,
            "ventas": {
                "pedidos": num_pedidos,
                "total": round(venta, 2),
                "ticket_promedio": round(venta / num_pedidos, 2) if num_pedidos else 0,
            },
            "costo_productos": round(costo, 2),
            "ganancia_bruta": round(bruta, 2),
            "gastos": {
                "negocio": float(gastos_negocio),
                "personal": float(gastos_personal),
            },
            "compras": float(total_compras),
            "ganancia_neta": round(neta, 2),
            "por_metodo": por_metodo,
            "caja_del_dia": round(
                sum(m["monto"] for m in por_metodo if m["es_caja"]), 2
            ),
            "por_cobrar_plataformas": round(
                sum(m["monto"] for m in por_metodo if not m["es_caja"]), 2
            ),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al generar el resumen: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.get("/reportes/periodo")
def reporte_periodo(
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """
    Reporte completo de un período: ventas, rentabilidad, gastos, retiros,
    caja por método y productos más vendidos.
    Sin fechas: del 1 del mes a hoy.
    """
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        cursor.execute("""
            SELECT COALESCE(%s::date, date_trunc('month',
                     (CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)::date),
                   COALESCE(%s::date,
                     (CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)
        """, (desde, hasta))
        d_desde, d_hasta = cursor.fetchone()

        if d_desde > d_hasta:
            raise HTTPException(status_code=400, detail="La fecha 'desde' es posterior a 'hasta'.")

        p = {"ubic": ubic, "desde": d_desde, "hasta": d_hasta}
        filtro_pedido = """
            (%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)
            AND (p.fecha AT TIME ZONE 'America/Guayaquil')::date BETWEEN %(desde)s AND %(hasta)s
            AND COALESCE(p.estado, '') <> 'Cancelado'
        """

        cursor.execute(f"""
            SELECT COUNT(*), COALESCE(SUM(p.total), 0)
            FROM pedidos p WHERE {filtro_pedido}
        """, p)
        num_pedidos, total_vendido = cursor.fetchone()

        cursor.execute(f"""
            SELECT COALESCE(SUM(d.cantidad * pu.costo), 0)
            FROM pedidos p
            JOIN detalles_pedido d ON d.pedido_id = p.id
            JOIN precios_ubicacion pu
              ON pu.producto_id = d.producto_id
             AND pu.ubicacion_id = p.ubicacion_id
             AND ((pu.variacion_id IS NULL AND d.variacion_id IS NULL)
                  OR pu.variacion_id = d.variacion_id)
            WHERE {filtro_pedido}
        """, p)
        costo_productos = cursor.fetchone()[0]

        cursor.execute("""
            SELECT tipo, COALESCE(SUM(monto), 0)
            FROM gastos
            WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
              AND (fecha AT TIME ZONE 'America/Guayaquil')::date BETWEEN %(desde)s AND %(hasta)s
            GROUP BY tipo
        """, p)
        gastos = dict(cursor.fetchall())

        cursor.execute("""
            SELECT COALESCE(SUM(monto), 0)
            FROM compras
            WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
              AND (fecha AT TIME ZONE 'America/Guayaquil')::date BETWEEN %(desde)s AND %(hasta)s
        """, p)
        total_compras = cursor.fetchone()[0]

        cursor.execute(f"""
            SELECT t.tipo, COALESCE(SUM(t.monto), 0)
            FROM transacciones t
            JOIN pedidos p ON p.id = t.pedido_id
            WHERE {filtro_pedido}
            GROUP BY t.tipo ORDER BY t.tipo
        """, p)
        por_metodo = [
            {"tipo": tipo, "monto": float(monto),
             "es_caja": tipo in ("efectivo", "transferencia", "tarjeta")}
            for tipo, monto in cursor.fetchall()
        ]

        cursor.execute(f"""
            SELECT pr.nombre,
                   COALESCE(d.nombre_variacion, '') AS variacion,
                   SUM(d.cantidad) AS cantidad,
                   SUM(d.cantidad * d.precio_unitario) AS ingresos,
                   SUM(d.cantidad * pu.costo) AS costo
            FROM pedidos p
            JOIN detalles_pedido d ON d.pedido_id = p.id
            JOIN productos pr ON pr.id = d.producto_id
            JOIN precios_ubicacion pu
              ON pu.producto_id = d.producto_id
             AND pu.ubicacion_id = p.ubicacion_id
             AND ((pu.variacion_id IS NULL AND d.variacion_id IS NULL)
                  OR pu.variacion_id = d.variacion_id)
            WHERE {filtro_pedido}
            GROUP BY pr.nombre, d.nombre_variacion
            ORDER BY ingresos DESC
            LIMIT 20
        """, p)
        productos = [
            {
                "nombre": n, "variacion": v, "cantidad": int(c),
                "ingresos": float(i), "costo": float(co),
                "ganancia": round(float(i) - float(co), 2),
            }
            for n, v, c, i, co in cursor.fetchall()
        ]

        cursor.execute(f"""
            SELECT x.dia, SUM(x.venta) AS venta, SUM(x.costo) AS costo
            FROM (
                SELECT p.id,
                       (p.fecha AT TIME ZONE 'America/Guayaquil')::date AS dia,
                       p.total AS venta,
                       COALESCE(SUM(d.cantidad * pu.costo), 0) AS costo
                FROM pedidos p
                LEFT JOIN detalles_pedido d ON d.pedido_id = p.id
                LEFT JOIN precios_ubicacion pu
                  ON pu.producto_id = d.producto_id
                 AND pu.ubicacion_id = p.ubicacion_id
                 AND ((pu.variacion_id IS NULL AND d.variacion_id IS NULL)
                      OR pu.variacion_id = d.variacion_id)
                WHERE {filtro_pedido}
                GROUP BY p.id, p.fecha, p.total
            ) x
            GROUP BY x.dia ORDER BY x.dia
        """, p)
        por_dia = [
            {"dia": dia.isoformat(), "ventas": float(ventas),
             "costo": float(costo), "ganancia": round(float(ventas) - float(costo), 2)}
            for dia, ventas, costo in cursor.fetchall()
        ]

        cursor.execute("""
            SELECT fecha, descripcion, monto, metodo_pago, tipo
            FROM gastos
            WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
              AND (fecha AT TIME ZONE 'America/Guayaquil')::date BETWEEN %(desde)s AND %(hasta)s
            ORDER BY fecha DESC LIMIT 50
        """, p)
        gastos_detalle = [
            {"fecha": f.isoformat(), "descripcion": d, "monto": float(m),
             "metodo_pago": mp, "tipo": t}
            for f, d, m, mp, t in cursor.fetchall()
        ]

        venta = float(total_vendido)
        costo = float(costo_productos)
        bruta = venta - costo
        g_negocio = float(gastos.get("negocio", 0))
        g_personal = float(gastos.get("personal", 0))
        neta = bruta - g_negocio

        return {
            "rango": {"desde": d_desde.isoformat(), "hasta": d_hasta.isoformat(), "ubicacion_id": ubic},
            "ventas": {
                "pedidos": num_pedidos,
                "total": round(venta, 2),
                "ticket_promedio": round(venta / num_pedidos, 2) if num_pedidos else 0,
            },
            "rentabilidad": {
                "costo_productos": round(costo, 2),
                "ganancia_bruta": round(bruta, 2),
                "margen_bruto_pct": round((bruta / venta) * 100, 1) if venta else 0,
                "gastos_negocio": round(g_negocio, 2),
                "compras": round(float(total_compras), 2),
                "ganancia_neta": round(neta, 2),
                "margen_neto_pct": round((neta / venta) * 100, 1) if venta else 0,
            },
            "retiros_personales": round(g_personal, 2),
            "caja": {
                "por_metodo": por_metodo,
                "caja_periodo": round(sum(m["monto"] for m in por_metodo if m["es_caja"]), 2),
                "por_cobrar_plataformas": round(
                    sum(m["monto"] for m in por_metodo if not m["es_caja"]), 2
                ),
            },
            "productos": productos,
            "por_dia": por_dia,
            "gastos_detalle": gastos_detalle,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al generar el reporte: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


# ============================================================
# GASTOS (solo efectivo o banco)
# ============================================================

class GastoPos(BaseModel):
    descripcion: str
    monto: float
    tipo: str = "negocio"
    metodo_pago: str = "efectivo"
    ubicacion_id: Optional[int] = None


_METODOS_GASTO = {
    "efectivo": "efectivo",
    "banco": "transferencia",
    "transferencia": "transferencia",
}


@router.post("/gastos")
def crear_gasto_pos(body: GastoPos, usuario: dict = Depends(usuario_actual)):
    """Registra un gasto del negocio o un retiro personal, validando la caja."""
    ubic = ubicacion_permitida(usuario, body.ubicacion_id)

    tipo = (body.tipo or "").strip().lower()
    if tipo not in ("negocio", "personal"):
        raise HTTPException(status_code=400, detail="El tipo debe ser 'negocio' o 'personal'.")
    if not body.descripcion.strip():
        raise HTTPException(status_code=400, detail="La descripción es obligatoria.")
    if body.monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor que cero.")

    metodo = _METODOS_GASTO.get((body.metodo_pago or "").strip().lower())
    if not metodo:
        raise HTTPException(
            status_code=400,
            detail="Un gasto solo puede pagarse en efectivo o desde el banco. "
                   "Tarjeta y Pedidos Ya se usan al liquidar.",
        )

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        disponible = _saldos_caja(cursor, ubic).get(metodo, 0)
        if float(body.monto) > disponible + 0.001:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No hay suficiente dinero en {metodo}. "
                    f"Disponible: ${disponible:.2f}, intentas sacar ${float(body.monto):.2f}."
                ),
            )
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass

    resultado = registrar_gasto(body.descripcion.strip(), body.monto, tipo, metodo, ubic)
    if isinstance(resultado, str):
        raise HTTPException(status_code=400, detail=resultado)
    return resultado


# ============================================================
# CAJA
# ============================================================

@router.get("/caja/saldos")
def saldos_caja(
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """
    Dinero por método.
    - disponible_para_gastar: efectivo + banco (lo que puedes usar hoy).
    - pendiente_de_liquidar: tarjeta + pedidosya (esperan liquidación).
    """
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        saldos = _saldos_caja(cursor, ubic)
        return {
            "ubicacion_id": ubic,
            "saldos": saldos,
            "disponible_para_gastar": round(saldos["efectivo"] + saldos["transferencia"], 2),
            "pendiente_de_liquidar": round(saldos["tarjeta"] + saldos["pedidosya"], 2),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al calcular la caja: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


# ============================================================
# LIQUIDACIONES (tarjeta / Pedidos Ya → banco)
# ============================================================

class LiquidacionPos(BaseModel):
    origen: str
    monto_bruto: float
    comisiones: float = 0
    devoluciones: float = 0
    banco_id: Optional[int] = None
    notas: Optional[str] = None
    ubicacion_id: Optional[int] = None


@router.post("/liquidaciones")
def crear_liquidacion(body: LiquidacionPos, usuario: dict = Depends(usuario_actual)):
    """
    Mueve dinero de un canal (tarjeta / Pedidos Ya) al banco.

    Registra tres cosas:
      1. salida del canal por el bruto (transacción negativa)
      2. entrada al banco por el bruto (transacción positiva)
      3. comisiones y devoluciones como gasto del negocio

    El neto que llega al banco es bruto − comisiones − devoluciones.
    """
    ubic = ubicacion_permitida(usuario, body.ubicacion_id)

    origen = (body.origen or "").strip().lower()
    if origen not in ("tarjeta", "pedidosya"):
        raise HTTPException(status_code=400, detail="El origen debe ser 'tarjeta' o 'pedidosya'.")

    bruto = round(float(body.monto_bruto), 2)
    comisiones = round(float(body.comisiones or 0), 2)
    devoluciones = round(float(body.devoluciones or 0), 2)

    if bruto <= 0:
        raise HTTPException(status_code=400, detail="El monto bruto debe ser mayor que cero.")
    if comisiones < 0 or devoluciones < 0:
        raise HTTPException(status_code=400, detail="Comisiones y devoluciones no pueden ser negativas.")
    if comisiones + devoluciones > bruto:
        raise HTTPException(status_code=400, detail="Comisiones y devoluciones no pueden superar el bruto.")

    neto = round(bruto - comisiones - devoluciones, 2)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        disponible = _saldos_caja(cursor, ubic).get(origen, 0)
        if bruto > disponible + 0.001:
            raise HTTPException(
                status_code=400,
                detail=f"No hay ${bruto:.2f} pendientes en {origen}. Disponible: ${disponible:.2f}.",
            )

        cursor.execute("""
            INSERT INTO liquidaciones
                (ubicacion_id, origen, monto_bruto, comisiones, devoluciones,
                 monto_neto, banco_id, notas)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, fecha
        """, (ubic, origen, bruto, comisiones, devoluciones, neto,
              body.banco_id, body.notas))
        liq_id, fecha = cursor.fetchone()

        cursor.execute("""
            INSERT INTO transacciones
                (tipo, monto, descripcion, cuenta, ubicacion_id, liquidacion_id)
            VALUES (%s, %s, %s, 'LIQUIDACION', %s, %s)
        """, (origen, -bruto, f"Liquidación #{liq_id} ({origen})", ubic, liq_id))

        cursor.execute("""
            INSERT INTO transacciones
                (tipo, monto, descripcion, cuenta, ubicacion_id, liquidacion_id)
            VALUES ('transferencia', %s, %s, 'LIQUIDACION', %s, %s)
        """, (bruto, f"Liquidación #{liq_id} al banco", ubic, liq_id))

        if comisiones + devoluciones > 0:
            cursor.execute("""
                INSERT INTO gastos
                    (descripcion, monto, tipo, metodo_pago, ubicacion_id)
                VALUES (%s, %s, 'negocio', 'transferencia', %s)
            """, (
                f"Comisiones/devoluciones liquidación #{liq_id} ({origen})",
                round(comisiones + devoluciones, 2),
                ubic,
            ))

        conexion.commit()

        return {
            "estado": "ok",
            "liquidacion_id": liq_id,
            "fecha": fecha.isoformat(),
            "origen": origen,
            "monto_bruto": bruto,
            "comisiones": comisiones,
            "devoluciones": devoluciones,
            "monto_neto": neto,
            "mensaje": f"Liquidación #{liq_id}: ${neto:.2f} al banco.",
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
        raise HTTPException(status_code=500, detail=f"Error al liquidar: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass
        
# ============================================================
# COMPRAS (insumos y mercadería)
# ============================================================

class CompraPos(BaseModel):
    proveedor: str
    descripcion: str = ""
    monto: float
    tipo: str = "negocio"
    metodo_pago: str = "efectivo"
    ubicacion_id: Optional[int] = None


@router.post("/compras")
def crear_compra_pos(body: CompraPos, usuario: dict = Depends(usuario_actual)):
    """
    Registra una compra de insumos. Resta de la caja pero NO de la ganancia:
    el costo se reconoce cuando ese insumo se vende.
    """
    ubic = ubicacion_permitida(usuario, body.ubicacion_id)

    if not body.proveedor.strip():
        raise HTTPException(status_code=400, detail="El proveedor es obligatorio.")

    tipo = (body.tipo or "").strip().lower()
    if tipo not in ("negocio", "personal"):
        raise HTTPException(status_code=400, detail="El tipo debe ser 'negocio' o 'personal'.")
    if body.monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor que cero.")

    metodo = _METODOS_GASTO.get((body.metodo_pago or "").strip().lower())
    if not metodo:
        raise HTTPException(
            status_code=400,
            detail="La compra solo puede pagarse en efectivo o desde el banco.",
        )

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        disponible = _saldos_caja(cursor, ubic).get(metodo, 0)
        if float(body.monto) > disponible + 0.001:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No hay suficiente dinero en {metodo}. "
                    f"Disponible: ${disponible:.2f}, necesitas ${float(body.monto):.2f}."
                ),
            )

        cursor.execute("""
            INSERT INTO compras
                (proveedor, descripcion, monto, tipo, metodo_pago, ubicacion_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, fecha
        """, (body.proveedor.strip(), body.descripcion.strip(), body.monto,
              tipo, metodo, ubic))
        compra_id, fecha = cursor.fetchone()
        conexion.commit()

        return {
            "estado": "ok",
            "compra_id": compra_id,
            "fecha": fecha.isoformat(),
            "proveedor": body.proveedor.strip(),
            "monto": float(body.monto),
            "tipo": tipo,
            "metodo_pago": metodo,
            "mensaje": f"Compra #{compra_id} registrada por ${float(body.monto):.2f}.",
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
        raise HTTPException(status_code=500, detail=f"Error al registrar la compra: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass      

# ============================================================
# APORTES DE EFECTIVO (fondo de caja / cambio)
# ============================================================

class AporteCaja(BaseModel):
    monto: float
    notas: Optional[str] = None
    ubicacion_id: Optional[int] = None


@router.post("/caja/aportes")
def crear_aporte(body: AporteCaja, usuario: dict = Depends(usuario_actual)):
    """
    Registra efectivo que ENTRA a la caja: cambio inicial o refuerzo.
    No es una venta, así que no afecta la ganancia ni la caja del día:
    solo aumenta el efectivo disponible para gastar.
    """
    ubic = ubicacion_permitida(usuario, body.ubicacion_id)

    monto = round(float(body.monto or 0), 2)
    if monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor que cero.")

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            INSERT INTO caja_aportes (ubicacion_id, monto, notas)
            VALUES (%s, %s, %s)
            RETURNING id, fecha
        """, (ubic, monto, body.notas))
        aporte_id, fecha = cursor.fetchone()
        conexion.commit()

        saldo_efectivo = _saldos_caja(cursor, ubic).get("efectivo", 0)

        return {
            "estado": "ok",
            "aporte_id": aporte_id,
            "fecha": fecha.isoformat(),
            "monto": monto,
            "efectivo_disponible": saldo_efectivo,
            "mensaje": f"Aporte #{aporte_id} registrado: ${monto:.2f}. Efectivo en caja: ${saldo_efectivo:.2f}.",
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
        raise HTTPException(status_code=500, detail=f"Error al registrar el aporte: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.get("/caja/aportes")
def listar_aportes(
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """Últimos aportes de efectivo (para mostrarlos en el panel)."""
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT id, fecha, monto, notas
            FROM caja_aportes
            WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
            ORDER BY fecha DESC LIMIT 20
        """, {"ubic": ubic})
        return [
            {"id": f[0], "fecha": f[1].isoformat(), "monto": float(f[2]), "notas": f[3]}
            for f in cursor.fetchall()
        ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al listar aportes: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass          
        
# ============================================================
# MOVIMIENTOS (historial con filtros reales)
# ============================================================

@router.get("/movimientos")
def listar_movimientos(
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    metodo: Optional[str] = None,
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """
    Historial de transacciones filtrable por fecha y método.
    `metodo` filtra por transacciones.tipo (efectivo, transferencia,
    tarjeta, pedidosya). Los movimientos de liquidación tienen
    pedido_id NULL y se incluyen igual.
    """
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        condiciones = ["(%(ubic)s IS NULL OR COALESCE(t.ubicacion_id, p.ubicacion_id) = %(ubic)s)"]
        params = {"ubic": ubic, "desde": desde, "hasta": hasta, "metodo": metodo}

        if desde:
            condiciones.append("(t.fecha AT TIME ZONE 'America/Guayaquil')::date >= %(desde)s::date")
        if hasta:
            condiciones.append("(t.fecha AT TIME ZONE 'America/Guayaquil')::date <= %(hasta)s::date")
        if metodo:
            condiciones.append("t.tipo = %(metodo)s")

        where = " AND ".join(condiciones)

        cursor.execute(f"""
            SELECT t.id, t.fecha, t.descripcion, t.cuenta, t.tipo, t.monto,
                   t.pedido_id, p.direccion_mz, p.direccion_villa, p.observaciones
            FROM transacciones t
            LEFT JOIN pedidos p ON p.id = t.pedido_id
            WHERE {where}
            ORDER BY t.fecha DESC
            LIMIT 200
        """, params)
        filas = cursor.fetchall()

        pedido_ids = sorted({f[6] for f in filas if f[6]})
        productos_por_pedido = {}
        if pedido_ids:
            cursor.execute("""
                SELECT d.pedido_id, d.cantidad, pr.nombre, d.nombre_variacion
                FROM detalles_pedido d
                LEFT JOIN productos pr ON pr.id = d.producto_id
                WHERE d.pedido_id = ANY(%s)
                ORDER BY d.id
            """, (pedido_ids,))
            for pedido_id, cantidad, nombre, variacion in cursor.fetchall():
                productos_por_pedido.setdefault(pedido_id, []).append({
                    "cantidad": cantidad,
                    "nombre": nombre,
                    "nombre_variacion": variacion,
                })

        return [
            {
                "id": f[0],
                "fecha": f[1].isoformat(),
                "descripcion": f[2],
                "cuenta": f[3],
                "tipo": f[4],
                "monto": float(f[5]),
                "pedido_id": f[6],
                "direccion_mz": f[7],
                "direccion_villa": f[8],
                "observaciones": f[9],
                "productos": productos_por_pedido.get(f[6], []),
            }
            for f in filas
        ]

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al listar movimientos: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass        
        
# ============================================================
# EMISIÓN AL SRI
# ============================================================

class EmitirFactura(BaseModel):
    tipo_identificacion: str = "consumidor_final"
    identificacion: Optional[str] = None
    nombre_factura: Optional[str] = None
    email: Optional[str] = None


@router.post("/facturas/{pedido_id}/emitir")
def emitir_factura_endpoint(
    pedido_id: int,
    body: EmitirFactura,
    usuario: dict = Depends(usuario_actual),
):
    """Factura un pedido contra el SRI (ambiente configurado)."""
    from app.tools.sri_emision import emitir_factura

    if usuario["rol"] != "superadmin":
        ubic = ubicacion_permitida(usuario, None)
        # validar que el pedido es de su sede
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        try:
            cursor.execute("SELECT ubicacion_id FROM pedidos WHERE id = %s", (pedido_id,))
            fila = cursor.fetchone()
            if fila and int(fila[0]) != int(ubic):
                raise HTTPException(status_code=403, detail="Ese pedido no pertenece a tu sede.")
        finally:
            cursor.close()
            conexion.close()

    try:
        resultado = emitir_factura(
            pedido_id,
            tipo_identificacion=body.tipo_identificacion,
            identificacion=body.identificacion,
            nombre_factura=body.nombre_factura,
            email=body.email,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if resultado.get("estado") != "ok":
        detalle = "; ".join(str(e) for e in (resultado.get("errores") or []))
        detalle = detalle or "No se pudo emitir la factura."
        raise HTTPException(
            status_code=502,
            detail=f"Factura {resultado.get('numero')} no autorizada: {detalle}",
        )
    return resultado


@router.post("/facturas/{factura_id}/reintentar")
def reintentar_factura_endpoint(
    factura_id: int,
    usuario: dict = Depends(usuario_actual),
):
    """Reintenta una factura que quedó en ERROR, con el mismo número."""
    from app.tools.sri_emision import reintentar_factura

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT p.ubicacion_id
            FROM facturas f
            JOIN pedidos p ON p.id = f.pedido_id
            WHERE f.id = %s
        """, (factura_id,))
        fila = cursor.fetchone()
        if not fila:
            raise HTTPException(status_code=404, detail="Factura no encontrada.")
        if usuario["rol"] != "superadmin":
            if usuario["ubicacion_id"] is None or int(usuario["ubicacion_id"]) != int(fila[0]):
                raise HTTPException(status_code=403, detail="No tienes acceso a esta factura.")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass

    try:
        resultado = reintentar_factura(factura_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al reintentar la factura: {e}")

    if resultado.get("estado") != "ok":
        detalle = "; ".join(str(e) for e in (resultado.get("errores") or []))
        detalle = detalle or "No se pudo reintentar la factura."
        raise HTTPException(
            status_code=502,
            detail=f"Factura {resultado.get('numero')} sigue en error: {detalle}",
        )
    return resultado
    
# ============================================================
# FACTURACIÓN (listado y emisión en lote)
# ============================================================

@router.get("/facturas/pendientes")
def facturas_pendientes(
    fecha: Optional[str] = None,
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    todas: bool = False,
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """
    Pedidos que todavía no tienen factura.

    - Sin parámetros: los de hoy.
    - Con desde/hasta: el rango (la factura saldrá con la fecha de hoy).
    - Con todas=true: todos los pendientes históricos.
    """
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        condiciones = [
            "(%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)",
            "NOT EXISTS (SELECT 1 FROM facturas f WHERE f.pedido_id = p.id)",
        ]
        params = {"ubic": ubic, "fecha": fecha, "desde": desde, "hasta": hasta}

        if not todas:
            if desde or hasta:
                condiciones.append(
                    "(p.fecha AT TIME ZONE 'America/Guayaquil')::date "
                    "BETWEEN COALESCE(%(desde)s::date, DATE '2000-01-01') "
                    "AND COALESCE(%(hasta)s::date, "
                    "(CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)"
                )
            else:
                condiciones.append(
                    "(p.fecha AT TIME ZONE 'America/Guayaquil')::date "
                    "= COALESCE(%(fecha)s::date, "
                    "(CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)"
                )

        where = " AND ".join(condiciones)

        cursor.execute(f"""
            SELECT p.id, p.fecha, p.total, p.metodo_pago,
                   c.nombre AS cliente, c.whatsapp
            FROM pedidos p
            LEFT JOIN clientes c ON c.id = p.cliente_id
            WHERE {where}
            ORDER BY p.fecha ASC
            LIMIT 300
        """, params)

        return [
            {
                "pedido_id": f[0],
                "fecha": f[1].isoformat(),
                "total": float(f[2]),
                "metodo_pago": f[3],
                "cliente": f[4],
                "whatsapp": f[5],
            }
            for f in cursor.fetchall()
        ]

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al listar pendientes de facturar: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


class FacturasLote(BaseModel):
    pedido_ids: List[int]


@router.post("/facturas/lote")
def facturar_lote(body: FacturasLote, usuario: dict = Depends(usuario_actual)):
    """
    Factura en bloque como consumidor final.
    Cada pedido se emite contra el SRI con la fecha de hoy.
    """
    from app.tools.sri_emision import emitir_factura

    ubic = None if usuario["rol"] == "superadmin" else usuario["ubicacion_id"]

    if not body.pedido_ids:
        raise HTTPException(status_code=400, detail="No seleccionaste ningún pedido.")

    resultados = []
    for pedido_id in body.pedido_ids:
        try:
            if ubic is not None:
                conexion = psycopg2.connect(DATABASE_URL)
                cursor = conexion.cursor()
                try:
                    cursor.execute("SELECT ubicacion_id FROM pedidos WHERE id = %s", (pedido_id,))
                    fila = cursor.fetchone()
                    if not fila or int(fila[0]) != int(ubic):
                        resultados.append({
                            "pedido_id": pedido_id, "estado": "error",
                            "error": "El pedido no pertenece a tu sede.",
                        })
                        continue
                finally:
                    cursor.close()
                    conexion.close()

            r = emitir_factura(pedido_id, tipo_identificacion="consumidor_final")
            error_factura = None
            if r.get("estado") != "ok":
                error_factura = "; ".join(str(e) for e in (r.get("errores") or [])) or None
            resultados.append({
                "pedido_id": pedido_id,
                "estado": r.get("estado"),
                "numero": r.get("numero"),
                "estado_sri": r.get("estado_sri"),
                "total": r.get("total"),
                "factura_id": r.get("factura_id"),
                "error": error_factura,
            })
        except ValueError as e:
            resultados.append({"pedido_id": pedido_id, "estado": "error", "error": str(e)})

    emitidas = sum(1 for r in resultados if r.get("estado") == "ok")
    return {
        "estado": "ok",
        "emitidas": emitidas,
        "resultados": resultados,
        "mensaje": f"{emitidas} de {len(body.pedido_ids)} facturas emitidas.",
    }


@router.get("/facturas")
def listar_facturas(
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """Facturas emitidas en un rango (por defecto, hoy)."""
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT f.id, f.numero, f.fecha, f.pedido_id, f.nombre_factura,
                   f.subtotal, f.iva, f.total, f.estado, f.estado_sri, f.ambiente, f.origen,
                   f.error_sri
            FROM facturas f
            JOIN pedidos p ON p.id = f.pedido_id
            WHERE (%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)
              AND (f.fecha AT TIME ZONE 'America/Guayaquil')::date
                  BETWEEN COALESCE(%(desde)s::date,
                    (CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)
                  AND COALESCE(%(hasta)s::date,
                    (CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)
            ORDER BY f.id DESC
            LIMIT 200
        """, {"desde": desde, "hasta": hasta, "ubic": ubic})

        return [
            {
                "id": f[0], "numero": f[1], "fecha": f[2].isoformat(),
                "pedido_id": f[3], "nombre_factura": f[4],
                "subtotal": float(f[5]), "iva": float(f[6]), "total": float(f[7]),
                "estado": f[8], "estado_sri": f[9], "ambiente": f[10], "origen": f[11],
                "error_sri": _limpiar_error_sri(f[12]),
            }
            for f in cursor.fetchall()
        ]

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al listar facturas: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass 
        
@router.get("/facturas/{factura_id}/ride")
def descargar_ride_factura(
    factura_id: int,
    usuario: dict = Depends(usuario_actual),
):
    """Genera y devuelve el RIDE PDF de una factura autorizada."""
    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT f.numero, f.xml_firmado, f.fecha_autorizacion, f.estado_sri,
                   f.numero_autorizacion, p.ubicacion_id
            FROM facturas f
            JOIN pedidos p ON p.id = f.pedido_id
            WHERE f.id = %s
        """, (factura_id,))
        fila = cursor.fetchone()
        if not fila:
            raise HTTPException(status_code=404, detail="Factura no encontrada.")

        numero, xml_firmado, fecha_autorizacion, estado_sri, numero_autorizacion, ubicacion_factura = fila

        if usuario["rol"] != "superadmin":
            if usuario["ubicacion_id"] is None or int(usuario["ubicacion_id"]) != int(ubicacion_factura):
                raise HTTPException(status_code=403, detail="No tienes acceso a esta factura.")

        if not xml_firmado:
            raise HTTPException(status_code=404, detail="La factura no tiene XML autorizado.")
        if not numero_autorizacion:
            raise HTTPException(status_code=404, detail="La factura no tiene número de autorización.")

        from app.tools.ride import generar_ride_pdf

        pdf = generar_ride_pdf(xml_firmado, fecha_autorizacion, estado_sri, numero_autorizacion)
        headers = {"Content-Disposition": f'inline; filename="RIDE-{numero}.pdf"'}
        return Response(content=pdf, media_type="application/pdf", headers=headers)

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al generar el RIDE: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


# ============================================================
# PRODUCTOS (crear / actualizar con precio y costo por sede)
# ============================================================

class ProductoVariacionIn(BaseModel):
    id: Optional[int] = None
    nombre_variacion: str
    precio: Optional[float] = None
    costo: Optional[float] = None


class ProductoIn(BaseModel):
    nombre: str
    categoria: str = "General"
    disponible: bool = True
    descripcion: Optional[str] = None
    precio: Optional[float] = None
    costo: Optional[float] = None
    variaciones: List[ProductoVariacionIn] = []
    ubicacion_id: Optional[int] = None


def _num_no_negativo(valor, campo):
    if valor is None:
        return None
    valor = round(float(valor), 2)
    if valor < 0:
        raise HTTPException(status_code=400, detail=f"El {campo} no puede ser negativo.")
    return valor


def _preparar_producto(body: ProductoIn):
    nombre = (body.nombre or "").strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="El nombre es obligatorio.")

    categoria = (body.categoria or "General").strip() or "General"
    precio = _num_no_negativo(body.precio, "precio")
    costo = 0.0 if body.costo is None else _num_no_negativo(body.costo, "costo")

    variaciones = []
    for v in body.variaciones:
        nombre_v = (v.nombre_variacion or "").strip()
        if not nombre_v:
            continue
        precio_v = _num_no_negativo(v.precio, "precio de la variación")
        if precio_v is None:
            raise HTTPException(
                status_code=400,
                detail=f"La variación '{nombre_v}' necesita un precio.",
            )
        costo_v = 0.0 if v.costo is None else _num_no_negativo(v.costo, "costo de la variación")
        variaciones.append({
            "id": v.id,
            "nombre": nombre_v,
            "precio": precio_v,
            "costo": costo_v,
        })

    if precio is None and not variaciones:
        raise HTTPException(
            status_code=400,
            detail="Indica un precio base o al menos una variación.",
        )

    return nombre, categoria, precio, costo, variaciones


def _upsert_precio_ubicacion(cursor, producto_id, variacion_id, ubicacion_id, precio, costo):
    if variacion_id is None:
        cursor.execute("""
            SELECT id FROM precios_ubicacion
            WHERE producto_id = %s AND variacion_id IS NULL AND ubicacion_id = %s
            ORDER BY id LIMIT 1
        """, (producto_id, ubicacion_id))
    else:
        cursor.execute("""
            SELECT id FROM precios_ubicacion
            WHERE variacion_id = %s AND ubicacion_id = %s
            ORDER BY id LIMIT 1
        """, (variacion_id, ubicacion_id))

    fila = cursor.fetchone()
    if fila:
        cursor.execute(
            "UPDATE precios_ubicacion SET precio = %s, costo = %s WHERE id = %s",
            (precio, costo, fila[0]),
        )
    else:
        cursor.execute("""
            INSERT INTO precios_ubicacion
                (producto_id, variacion_id, ubicacion_id, precio, costo, disponible)
            VALUES (%s, %s, %s, %s, %s, TRUE)
        """, (producto_id, variacion_id, ubicacion_id, precio, costo))


@router.post("/productos")
def crear_producto(body: ProductoIn, usuario: dict = Depends(usuario_actual)):
    if usuario["rol"] not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="No tienes permiso para gestionar productos.")

    ubic = ubicacion_permitida(usuario, body.ubicacion_id)
    nombre, categoria, precio, costo, variaciones = _preparar_producto(body)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        cursor.execute("""
            INSERT INTO productos (nombre, categoria, disponible, descripcion)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        """, (nombre, categoria, bool(body.disponible), body.descripcion))
        producto_id = cursor.fetchone()[0]

        if precio is not None:
            _upsert_precio_ubicacion(cursor, producto_id, None, ubic, precio, costo)

        for v in variaciones:
            cursor.execute("""
                INSERT INTO variaciones_producto (producto_id, nombre_variacion)
                VALUES (%s, %s)
                RETURNING id
            """, (producto_id, v["nombre"]))
            variacion_id = cursor.fetchone()[0]
            _upsert_precio_ubicacion(cursor, producto_id, variacion_id, ubic, v["precio"], v["costo"])

        conexion.commit()
        return {"estado": "ok", "producto_id": producto_id, "mensaje": "Producto creado."}

    except HTTPException:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al crear el producto: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass


@router.put("/productos/{producto_id}")
def actualizar_producto(producto_id: int, body: ProductoIn, usuario: dict = Depends(usuario_actual)):
    if usuario["rol"] not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="No tienes permiso para gestionar productos.")

    ubic = ubicacion_permitida(usuario, body.ubicacion_id)
    nombre, categoria, precio, costo, variaciones = _preparar_producto(body)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        cursor.execute("SELECT id FROM productos WHERE id = %s", (producto_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Producto no encontrado.")

        cursor.execute("""
            UPDATE productos
            SET nombre = %s, categoria = %s, disponible = %s, descripcion = %s
            WHERE id = %s
        """, (nombre, categoria, bool(body.disponible), body.descripcion, producto_id))

        if precio is not None:
            _upsert_precio_ubicacion(cursor, producto_id, None, ubic, precio, costo)
        else:
            cursor.execute("""
                DELETE FROM precios_ubicacion
                WHERE producto_id = %s AND variacion_id IS NULL AND ubicacion_id = %s
            """, (producto_id, ubic))

        cursor.execute(
            "SELECT id FROM variaciones_producto WHERE producto_id = %s",
            (producto_id,),
        )
        existentes = {f[0] for f in cursor.fetchall()}
        enviados = set()

        for v in variaciones:
            if v["id"] is not None:
                if v["id"] not in existentes:
                    raise HTTPException(status_code=400, detail="La variación no pertenece a este producto.")
                cursor.execute(
                    "UPDATE variaciones_producto SET nombre_variacion = %s WHERE id = %s",
                    (v["nombre"], v["id"]),
                )
                variacion_id = v["id"]
            else:
                cursor.execute("""
                    INSERT INTO variaciones_producto (producto_id, nombre_variacion)
                    VALUES (%s, %s)
                    RETURNING id
                """, (producto_id, v["nombre"]))
                variacion_id = cursor.fetchone()[0]

            _upsert_precio_ubicacion(cursor, producto_id, variacion_id, ubic, v["precio"], v["costo"])
            enviados.add(variacion_id)

        # Variaciones quitadas del formulario: se borran solo los precios de esta sede
        for viejo_id in existentes - enviados:
            cursor.execute("""
                DELETE FROM precios_ubicacion
                WHERE variacion_id = %s AND ubicacion_id = %s
            """, (viejo_id, ubic))

        conexion.commit()
        return {"estado": "ok", "producto_id": producto_id, "mensaje": "Producto actualizado."}

    except HTTPException:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise
    except Exception as e:
        if conexion:
            try: conexion.rollback()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Error al actualizar el producto: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass
        
                        
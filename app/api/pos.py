# app/api/pos.py
"""
Endpoints del POS (panel React).

Todos exigen el token firmado que devuelve POST /login (app/core/security.py).
Leen y escriben el MISMO esquema que el agente: un pedido hecho en el POS
y uno hecho por el bot deben ser indistinguibles.
"""
from typing import Optional

import psycopg2
from fastapi import APIRouter, Depends, Header, HTTPException

from app.core.config import DATABASE_URL
from app.core.security import verificar_token
from pydantic import BaseModel
from typing import List
from app.tools.pedidos import crear_pedido_pos
from app.tools.gastos import registrar_gasto

router = APIRouter()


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
            SELECT json_agg(json_build_object(
                       'id', v.id,
                       'nombre_variacion', v.nombre_variacion,
                       'precio', pv.precio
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
    for pid, nombre, categoria, disponible, precio, variaciones in filas:
        variaciones_limpias = []
        for v in (variaciones or []):
            variaciones_limpias.append({
                "id": v["id"],
                "nombre_variacion": v["nombre_variacion"],
                "precio": float(v["precio"]) if v["precio"] is not None else None,
            })
        resultado.append({
            "id": pid,
            "nombre": nombre,
            "categoria": categoria,
            "disponible": disponible,
            "precio": float(precio) if precio is not None else None,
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
        raise HTTPException(status_code=400, detail=resultado.get("mensaje", "No se pudo crear el pedido."))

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
    - Separar gastos de negocio de los personales: los personales NO
      reducen la ganancia del negocio (son retiros del dueño).
    """
    if usuario["rol"] == "superadmin":
        ubic = ubicacion_id          # None = todas las sedes
    else:
        ubic = ubicacion_permitida(usuario, ubicacion_id)

    conexion = None
    cursor = None
    try:
        conexion = psycopg2.connect(DATABASE_URL)
        cursor = conexion.cursor()

        # Fecha del día (zona Ecuador)
        cursor.execute("""
            SELECT COALESCE(%s::date,
                   (CURRENT_TIMESTAMP AT TIME ZONE 'America/Guayaquil')::date)
        """, (fecha,))
        dia = cursor.fetchone()[0]

        params = {"ubic": ubic, "fecha": dia}

        # 1. Ventas del día
        cursor.execute("""
            SELECT COUNT(*), COALESCE(SUM(p.total), 0)
            FROM pedidos p
            WHERE (%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)
              AND (p.fecha AT TIME ZONE 'America/Guayaquil')::date = %(fecha)s
              AND COALESCE(p.estado, '') <> 'Cancelado'
        """, params)
        num_pedidos, total_vendido = cursor.fetchone()

        # 2. Costo de los productos vendidos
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

        # 3. Gastos separados por tipo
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

        # 4. Compras
        cursor.execute("""
            SELECT COALESCE(SUM(monto), 0)
            FROM compras
            WHERE (%(ubic)s IS NULL OR ubicacion_id = %(ubic)s)
              AND (fecha AT TIME ZONE 'America/Guayaquil')::date = %(fecha)s
        """, params)
        total_compras = cursor.fetchone()[0]

        # 5. Cobros por método de pago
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
        neta = bruta - float(gastos_negocio) - float(total_compras)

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

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al generar el resumen: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass            

class GastoPos(BaseModel):
    descripcion: str
    monto: float
    tipo: str = "negocio"
    metodo_pago: str = "efectivo"
    ubicacion_id: Optional[int] = None


_METODOS_GASTO = {
    "efectivo": "efectivo",
    "transferencia": "transferencia",
    "tarjeta": "tarjeta",
    "pedidos ya": "pedidosya",
    "pedidosya": "pedidosya",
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

    metodo = _METODOS_GASTO.get((body.metodo_pago or "").strip().lower(), "efectivo")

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

def _saldos_caja(cursor, ubic):
    """Saldo por método: pagos recibidos − gastos − compras."""
    cursor.execute("""
        SELECT t.tipo, COALESCE(SUM(t.monto), 0)
        FROM transacciones t JOIN pedidos p ON p.id = t.pedido_id
        WHERE (%(ubic)s IS NULL OR p.ubicacion_id = %(ubic)s)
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

    return {
        metodo: round(
            float(ingresos.get(metodo, 0))
            - float(gastos.get(metodo, 0))
            - float(compras.get(metodo, 0)),
            2,
        )
        for metodo in ("efectivo", "transferencia", "tarjeta", "pedidosya")
    }


@router.get("/caja/saldos")
def saldos_caja(
    ubicacion_id: Optional[int] = None,
    usuario: dict = Depends(usuario_actual),
):
    """Cuánto dinero hay disponible por método de pago."""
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
            "total_en_caja": round(
                saldos["efectivo"] + saldos["transferencia"] + saldos["tarjeta"], 2
            ),
            "por_cobrar": saldos["pedidosya"],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al calcular la caja: {e}")
    finally:
        try:
            if cursor: cursor.close()
            if conexion: conexion.close()
        except Exception:
            pass  
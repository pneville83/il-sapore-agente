import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from app.core.config import validar_config
from app.api.routes import router
from app.api import pos 
from app.api import facturacion  
import asyncio

validar_config()

limiter = Limiter(key_func=get_remote_address, headers_enabled=True)

openapi_url = os.getenv("OPENAPI_URL", "/openapi.json")

app = FastAPI(
    title="Il Sapore Agente",
    openapi_url=openapi_url if openapi_url else None
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS configurable por variable de entorno
cors_origins_env = os.getenv("CORS_ORIGINS", "http://localhost:8501")
cors_origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

app.include_router(router)
app.include_router(pos.router, prefix="/api") 
app.include_router(facturacion.router, prefix="/api")

# ============================================================
# SCHEDULER INTERNO: conciliar pagos de Payphone
# ============================================================

async def _loop_payphone():
    await asyncio.sleep(20)
    while True:
        try:
            from app.tools.payphone_procesador import procesar_pendientes_payphone
            resultado = await asyncio.to_thread(procesar_pendientes_payphone)
            if (
                resultado.get("conciliadas")
                or resultado.get("rechazadas")
                or resultado.get("procesadas")
            ):
                print("Payphone scheduler:", resultado, flush=True)
        except Exception as e:
            print(f"Payphone scheduler error: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(60)


@app.on_event("startup")
async def iniciar_scheduler_payphone():
    asyncio.create_task(_loop_payphone())
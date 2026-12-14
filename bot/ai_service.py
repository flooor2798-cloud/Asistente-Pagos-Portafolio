"""Capa de IA: Gemini (Flash) con Function Calling sobre SheetsDatabase."""

# IMPORTANTE: este módulo NO usa `from __future__ import annotations`.
# Con eso los type hints quedan como texto ("str") y el SDK de Gemini falla
# al ejecutar las herramientas ("isinstance() arg 2 must be a type..."):
# la función nunca corre y el modelo recibe un error en su lugar.

import functools
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import httpx
from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from config import (
    NOMBRES_PROPIEDADES,
    PROPIEDAD_POR_DEFECTO,
    describir_propiedades,
    es_activa,
    resolver_propiedad,
)
from database import (
    TZ,
    EstadoPago,
    Gasto,
    GastoDuplicadoError,
    GastoNoEditableError,
    MontoDistintoError,
    PagoAmbiguoError,
    SheetsDatabase,
    iniciar_metricas,
    leer_metricas,
    _a_monto,  # Mismo criterio de montos que la planilla ("45.200", "45200,50"...)
)
from extractor import (
    ResultadoBoleta,
    ResultadoExtraccion,
    es_extraible,
    instrucciones_extraccion,
    validar,
)

logger = logging.getLogger(__name__)

# Servicios con una única boleta por mes: solo estos se validan como duplicados.
# Cualquier otro gasto (Pilates, etc.) puede repetirse libremente.
SERVICIOS_DE_BOLETA = frozenset(
    {"luz", "gas", "cable", "agua", "internet", "telefono", "municipal", "impuesto", "rentas"}
)

# Errores transitorios de la API (saturación, timeout del servidor).
CODIGOS_TRANSITORIOS = (500, 503, 504)
# 429 = cuota agotada (en el plan gratis es por día y por modelo: reintentar no sirve).
# 404 = el modelo no existe o no está habilitado para la API key.
CODIGOS_CAMBIO_MODELO = (*CODIGOS_TRANSITORIOS, 429, 404)

# [VELOCIDAD] Cada modelo se prueba UNA sola vez y, si falla, se pasa enseguida al siguiente.
# Antes el SDK reintentaba 3 veces con el mismo modelo caído (hasta 60 s perdidos por modelo,
# porque los cortes por tiempo se reintentan siempre). Los modelos de respaldo ya cumplen
# ese papel.
INTENTOS_POR_MODELO = 1
# Una respuesta normal tarda 2-5 s: si a los 15 s no llegó nada, el modelo está colgado.
# La lectura de boletas (imagen/PDF + JSON) es más lenta y conserva 20 s.
TIMEOUT_CHAT_SEGUNDOS = 15
TIMEOUT_EXTRACCION_SEGUNDOS = 20

# [TAREA 4] Pausa de modelos que fallan. Las métricas mostraron que cada mensaje perdía
# ~14 s esperando a un modelo que siempre daba 504 antes de pasar al respaldo. Ahora el
# modelo que falla se saltea un rato y se vuelve a probar solo cuando la pausa termina.
PAUSA_CUOTA_SEGUNDOS = 30 * 60  # 429: sin cuota (gratis = por día); no tiene sentido insistir
PAUSA_TRANSITORIO_SEGUNDOS = 5 * 60  # 500/503/504 o sin respuesta: saturación pasajera
PAUSA_NO_EXISTE_SEGUNDOS = 6 * 60 * 60  # 404: nombre de modelo mal o no habilitado

# [PARCHE 3] Expiración de sesiones: sin esto self._sesiones crecía sin límite.
SESION_TTL_SEGUNDOS = 30 * 60  # Inactividad tras la cual se descarta el historial
MAX_SESIONES = 100  # Tope de chats en memoria (se descarta el menos usado)

# [TARJETA 2] Corrección y borrado
# Formato de los IDs que genera el bot. Solo esos pueden ir en un botón de borrado
# (callback_data se valida con el mismo formato en bot.py).
PATRON_ID = re.compile(r"[0-9a-f]{10}")
MAX_RESULTADOS_BUSQUEDA = 10
MAX_BORRADOS_POR_TURNO = 3  # Un mensaje con botones por gasto: más sería confuso

TEXTO_ARCHIVO_PROCESADO = "[Archivo adjunto ya procesado en este turno]"
MSJ_NO_LEGIBLE = (
    "No pude leer bien el archivo 😕. ¿Me mandás una foto más nítida, "
    "derecha y con la boleta completa?"
)


class IANoDisponibleError(Exception):
    """Ningún modelo respondió. `hubo_escrituras` indica si alcanzó a tocar la planilla."""

    def __init__(
        self,
        hubo_escrituras: bool,
        por_cuota: bool = False,
        escrituras: list[str] | None = None,
    ) -> None:
        super().__init__("Gemini no disponible")
        self.hubo_escrituras = hubo_escrituras
        self.por_cuota = por_cuota  # Todos los modelos fallaron por cuota agotada (429)
        # Qué se guardó, en texto simple: el bot lo confirma sin depender de Gemini.
        self.escrituras = escrituras or []


def _es_de_boleta(servicio: str) -> bool:
    """Se compara el nombre base: "Agua - Cuota 1" sigue siendo un servicio de boleta."""
    return servicio.lower().split(" - cuota")[0].strip() in SERVICIOS_DE_BOLETA


def _fecha_ar(valor: object) -> str:
    """'2026-11-10' (o un date) -> '10/11/2026'. Vacío -> 'sin fecha'."""
    if isinstance(valor, date):
        return f"{valor:%d/%m/%Y}"
    texto = str(valor or "").strip()
    if not texto:
        return "sin fecha"
    try:
        return f"{date.fromisoformat(texto):%d/%m/%Y}"
    except ValueError:
        return texto  # Carga manual en otro formato: se muestra tal cual


def _parsear_mes(texto: str) -> str | None:
    """'10/2026', '10-2026' o '2026-10' -> '2026-10'. Vacío -> None. Inválido -> ValueError."""
    texto = (texto or "").strip()
    if not texto:
        return None
    if coincidencia := re.fullmatch(r"(\d{1,2})[/-](\d{4})", texto):
        mes, anio = int(coincidencia[1]), int(coincidencia[2])
    elif coincidencia := re.fullmatch(r"(\d{4})-(\d{1,2})", texto):
        anio, mes = int(coincidencia[1]), int(coincidencia[2])
    else:
        raise ValueError(f"Mes inválido: {texto}. Usá MM/AAAA.")
    if not 1 <= mes <= 12:
        raise ValueError(f"Mes inválido: {texto}. Usá MM/AAAA.")
    return f"{anio:04d}-{mes:02d}"


# Columnas que se informan al corregir, con su nombre en lenguaje simple.
_CAMPOS_CORRECCION = (
    ("Propiedad", "propiedad"),
    ("Servicio/Gasto", "servicio"),
    ("Monto", "monto"),
    ("Vencimiento", "vencimiento"),
    ("Estado", "estado"),
)


def _describir_cambios(antes: dict, despues: dict) -> list[str]:
    """['monto $40.000 → $45.200', 'vencimiento 10/11/2026 → 12/11/2026']"""
    cambios = []
    for columna, nombre in _CAMPOS_CORRECCION:
        viejo, nuevo = antes[columna], despues[columna]
        if columna == "Monto":
            if _a_monto(viejo) == _a_monto(nuevo):
                continue
            viejo, nuevo = _monto_ar(_a_monto(viejo) or viejo), _monto_ar(nuevo)
        elif str(viejo).strip() == str(nuevo).strip():
            continue
        elif columna == "Vencimiento":
            viejo, nuevo = _fecha_ar(viejo), _fecha_ar(nuevo)
        cambios.append(f"{nombre} {viejo} → {nuevo}")
    return cambios


def _monto_ar(monto: object) -> str:
    """45200 -> '$45.200'; 45200.5 -> '$45.200,50'."""
    try:
        valor = float(monto)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return f"${monto}"
    texto = f"{valor:,.0f}" if valor.is_integer() else f"{valor:,.2f}"
    return "$" + texto.replace(",", "X").replace(".", ",").replace("X", ".")


def _error_inactiva(nombre: str) -> dict:
    """La propiedad ya no se usa: no se registran ni se mueven gastos a ella."""
    return {
        "ok": False,
        "propiedad_inactiva": True,
        "mensaje": f"La propiedad '{nombre}' ya no se usa: no se anotó nada.",
        "opciones": list(NOMBRES_PROPIEDADES),
    }


@dataclass(frozen=True)
class Adjunto:
    """Archivo recibido por Telegram listo para enviar a Gemini."""

    datos: bytes
    mime_type: str
    file_id: str


@dataclass(frozen=True)
class RespuestaAsistente:
    """Lo que el bot tiene que mostrar después de un mensaje."""

    texto: str
    # [TARJETA 2] Gastos que la IA pidió borrar (filas completas de la planilla). El bot
    # muestra un mensaje con botones por cada uno: la IA nunca borra por su cuenta.
    borrados_pedidos: tuple[dict, ...] = ()


@dataclass
class _Sesion:
    """Historial de conversación de un chat de Telegram."""

    historial: list[types.Content] = field(default_factory=list)
    turnos: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    ultimo_uso: float = field(default_factory=time.monotonic)  # [PARCHE 3]
    # [TARJETA 2] Avisos del sistema para el próximo mensaje (ej. "se borró X con el botón").
    avisos: list[str] = field(default_factory=list)


def _parsear_fecha(texto: str) -> date | None:
    """Acepta DD/MM/AAAA o AAAA-MM-DD. Vacío -> None. Inválido -> ValueError."""
    texto = (texto or "").strip()
    if not texto:
        return None
    for formato in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    raise ValueError(f"Fecha inválida: {texto}")


def _como_funcion(metodo: Callable[..., dict]) -> Callable[..., dict]:
    @functools.wraps(metodo)  # Conserva nombre, docstring y firma para Gemini
    def funcion(*args: Any, **kwargs: Any) -> dict:
        return metodo(*args, **kwargs)

    return funcion


def _sin_archivos(historial: list[types.Content]) -> list[types.Content]:
    """Reemplaza imágenes/PDF/audios ya procesados por un texto corto, para no
    reenviarlos (ni pagarlos en tokens) en cada mensaje siguiente."""
    limpio = []
    for contenido in historial:
        partes = [
            types.Part.from_text(text=TEXTO_ARCHIVO_PROCESADO) if parte.inline_data else parte
            for parte in (contenido.parts or [])
        ]
        limpio.append(types.Content(role=contenido.role, parts=partes))
    return limpio


class HerramientasPagos:
    """Funciones expuestas a Gemini. Los docstrings y type hints son
    lo que el modelo lee para decidir cuándo y cómo llamarlas."""

    def __init__(self, base_datos: SheetsDatabase) -> None:
        self._db = base_datos
        # Las funciones corren en el mismo hilo que la llamada a Gemini,
        # así que un contador por hilo indica si ese turno escribió en la planilla.
        self._local = threading.local()

    def como_funciones(self) -> list[Callable[..., dict]]:
        """Herramientas como funciones sueltas para el SDK.

        El SDK hace deepcopy de la config en cada llamada: con métodos ligados
        copiaba también SheetsDatabase (cliente gspread, credenciales) cada vez.
        Las funciones se copian por referencia, así que no hay copia."""
        return [
            _como_funcion(metodo)
            for metodo in (
                self.registrar_gasto,
                self.consultar_pendientes,
                self.marcar_pagado,
                self.buscar_gastos,  # [TARJETA 2]
                self.corregir_gasto,
                self.eliminar_gasto,
            )
        ]

    def reiniciar_turno(self) -> None:
        """Al empezar cada turno: limpia lo escrito y los borrados pedidos (de este hilo)."""
        self._local.escrituras = []
        self._local.borrados = []

    @property
    def borrados_pedidos(self) -> tuple[dict, ...]:
        """[TARJETA 2] Gastos que eliminar_gasto dejó esperando confirmación en este turno."""
        return tuple(getattr(self._local, "borrados", []))

    @property
    def hubo_escrituras(self) -> bool:
        return bool(self.detalle_escrituras)

    @property
    def detalle_escrituras(self) -> list[str]:
        """Descripción de lo escrito en la planilla en este turno (este hilo)."""
        return list(getattr(self._local, "escrituras", []))

    def _contar_escritura(self, detalle: str) -> None:
        if not hasattr(self._local, "escrituras"):
            self._local.escrituras = []
        self._local.escrituras.append(detalle)

    def registrar_gasto(
        self,
        propiedad: str,
        servicio: str,
        monto: float,
        vencimiento: str,
        estado: str,
        comprobante: str,
    ) -> dict:
        """Registra una factura, boleta o gasto nuevo en la planilla.

        Args:
            propiedad: Nombre, dirección o número de cliente de una de las propiedades.
                Vacío si es un gasto general (Farmacia, Gimnasio, Celulares, Seguros...)
                y no se mencionó propiedad: se asigna a la propiedad principal.
            servicio: Servicio o concepto, por ejemplo Luz, Gas, Cable, Agua, Pilates.
            monto: Importe en pesos argentinos, sin símbolos.
            vencimiento: Fecha de vencimiento en formato DD/MM/AAAA. Vacío si no tiene.
            estado: "Pendiente" o "Pagado".
            comprobante: ID de archivo de Telegram del comprobante, o vacío si no hay.
        """
        servicio = servicio.strip().title()
        es_de_boleta = _es_de_boleta(servicio)

        propiedad_asumida = False
        if not propiedad.strip():
            if es_de_boleta:  # Luz/Gas/Cable existen en varias propiedades: hay que preguntar.
                return {
                    "ok": False,
                    "error": f"Falta la propiedad del servicio {servicio}.",
                    "opciones": list(NOMBRES_PROPIEDADES),
                }
            propiedad, propiedad_asumida = PROPIEDAD_POR_DEFECTO, True

        nombre = resolver_propiedad(propiedad)
        if nombre is None:
            return {
                "ok": False,
                "error": f"No reconozco la propiedad '{propiedad}'.",
                "opciones": list(NOMBRES_PROPIEDADES),
            }
        if not es_activa(nombre):
            return _error_inactiva(nombre)
        try:
            fecha = _parsear_fecha(vencimiento)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        estado_enum = (
            EstadoPago.PAGADO if estado.strip().lower().startswith("pag") else EstadoPago.PENDIENTE
        )

        gasto = Gasto(
            propiedad=nombre,
            servicio=servicio,
            monto=float(monto),
            vencimiento=fecha,
            estado=estado_enum,
            url_comprobante=comprobante or "",
        )
        try:
            if es_de_boleta:
                # [MEJORA 2] Verificación + inserción atómicas: dos chats que mandan la misma
                # boleta a la vez ya no pueden pasar ambos el control de duplicado.
                id_transaccion = self._db.insertar_si_no_existe(gasto)
                if id_transaccion is None:
                    return {
                        "ok": False,
                        "duplicado": True,
                        "mensaje": f"Ya hay un {servicio} de {nombre} cargado para ese mes.",
                    }
            else:
                id_transaccion = self._db.insert_gasto(gasto)
        except Exception:  # noqa: BLE001 - el error se le informa al modelo
            logger.exception("Error al registrar gasto")
            return {"ok": False, "error": "No se pudo acceder a la planilla."}

        estado_txt = "pagado" if estado_enum is EstadoPago.PAGADO else "pendiente"
        venc_txt = f", vence {fecha:%d/%m}" if fecha else ""
        self._contar_escritura(
            f"{servicio} de {nombre} — {_monto_ar(monto)}{venc_txt} ({estado_txt})"
        )
        respuesta = {
            "ok": True,
            "id_transaccion": id_transaccion,
            "propiedad": nombre,
            "propiedad_asumida": propiedad_asumida,
            "estado": estado_enum.value,
        }
        if fecha is None and es_de_boleta and estado_enum is EstadoPago.PENDIENTE:
            respuesta["falta_vencimiento"] = True  # [TAREA 3] El modelo pregunta la fecha
        return respuesta

    def consultar_pendientes(self, propiedad: str) -> dict:
        """Lista los pagos pendientes. Usar cuando preguntan qué falta pagar.

        Args:
            propiedad: Propiedad a consultar, o "todas" para ver todas.
        """
        nombre = None
        if propiedad.strip().lower() not in ("", "todas", "todo", "todos"):
            nombre = resolver_propiedad(propiedad)
            if nombre is None:
                return {"ok": False, "error": f"No reconozco la propiedad '{propiedad}'."}
        try:
            pendientes = self._db.consultar_pendientes(nombre)
        except Exception:  # noqa: BLE001
            logger.exception("Error al consultar pendientes")
            return {"ok": False, "error": "No se pudo acceder a la planilla."}
        return {"ok": True, "propiedad": nombre or "todas", "pendientes": pendientes}

    def marcar_pagado(
        self,
        id_transaccion: str,
        servicio: str,
        propiedad: str,
        monto: float,
        comprobante: str,
    ) -> dict:
        """Marca como pagado un gasto pendiente. Usar cuando mandan un
        comprobante (Ualá, Mercado Pago, banco) o avisan que ya se pagó.

        Args:
            id_transaccion: ID del gasto si se conoce, o vacío.
            servicio: Servicio pagado (Luz, Gas, Cable, Farmacia...), o vacío si se usa el ID.
            propiedad: Propiedad si se mencionó o figura en el comprobante; si no, vacío
                (se busca el servicio en todas las propiedades).
            monto: Importe pagado en pesos si lo dijeron o figura en el comprobante; 0 si no.
                Solo se marca un pendiente por ese mismo importe.
            comprobante: ID de archivo de Telegram del comprobante, o vacío.
        """
        servicio_limpio = (servicio or "").strip().title()
        if not id_transaccion and not servicio_limpio:
            return {"ok": False, "error": "Necesito el ID o el servicio pagado."}

        nombre = None
        if (propiedad or "").strip():
            nombre = resolver_propiedad(propiedad)
            if nombre is None:
                return {
                    "ok": False,
                    "error": f"No reconozco la propiedad '{propiedad}'.",
                    "opciones": list(NOMBRES_PROPIEDADES),
                }
        try:
            fila = self._db.marcar_pagado(
                id_transaccion=id_transaccion or None,
                propiedad=nombre,
                servicio=servicio_limpio or None,
                url_comprobante=comprobante or "",
                monto=_a_monto(monto),
            )
        except MontoDistintoError as exc:
            # No se escribió nada: hay que preguntar si es ese pendiente o un pago distinto.
            pendientes = [
                {
                    "id_transaccion": c["ID_Transaccion"],
                    "propiedad": c["Propiedad"],
                    "servicio": c["Servicio/Gasto"],
                    "monto": _monto_ar(_a_monto(c["Monto"]) or c["Monto"]),
                    "vencimiento": _fecha_ar(c["Vencimiento"]),
                }
                for c in exc.candidatos
            ]
            return {
                "ok": False,
                "monto_distinto": True,
                "monto_informado": _monto_ar(exc.monto),
                "pendientes": pendientes,
                "mensaje": "Hay pendientes de ese servicio, pero por otro monto. No se marcó nada.",
            }
        except PagoAmbiguoError as exc:
            # No se escribió nada: el modelo debe preguntar de qué propiedad es.
            return {
                "ok": False,
                "ambiguo": True,
                "mensaje": str(exc),
                "opciones": sorted({str(c["Propiedad"]) for c in exc.candidatos}),
            }
        except Exception:  # noqa: BLE001
            logger.exception("Error al marcar pagado")
            return {"ok": False, "error": "No se pudo acceder a la planilla."}
        if fila is None:
            try:
                previo = self._db.buscar_pagado_reciente(
                    id_transaccion=id_transaccion or None,
                    propiedad=nombre,
                    servicio=servicio_limpio or None,
                )
            except Exception:  # noqa: BLE001 - ante la duda, no se registra nada nuevo
                logger.exception("Error al buscar pagos previos")
                return {"ok": False, "error": "No se pudo acceder a la planilla."}
            if previo is not None:
                # Probable aviso repetido: el modelo debe preguntar antes de registrar otro.
                return {
                    "ok": False,
                    "ya_pagado": True,
                    "mensaje": (
                        f"{previo['Servicio/Gasto']} de {previo['Propiedad']} por "
                        f"{_monto_ar(previo['Monto'])} ya figura como pagado este mes."
                    ),
                }
            # Único caso en que corresponde registrar el pago como gasto nuevo.
            return {
                "ok": False,
                "sin_pendiente": True,
                "mensaje": "No hay ningún pendiente de ese servicio en la planilla.",
            }
        self._contar_escritura(
            f"{fila['Servicio/Gasto']} de {fila['Propiedad']} — "
            f"{_monto_ar(fila['Monto'])} marcado como pagado"
        )
        return {"ok": True, "pagado": fila}

    # ---------- [TARJETA 2] Búsqueda, corrección y borrado ----------
    def buscar_gastos(self, servicio: str, propiedad: str, mes: str, estado: str) -> dict:
        """Busca gastos ya cargados (pendientes y pagados) para obtener su id_transaccion.
        Usar antes de corregir_gasto o eliminar_gasto si el ID no está en la conversación.

        Args:
            servicio: Servicio o concepto (Luz, Gas, Pilates...), o vacío para todos.
            propiedad: Una de las propiedades, o vacío para todas.
            mes: Mes del vencimiento como MM/AAAA (ej. 10/2026), o vacío para cualquier mes.
            estado: "Pendiente", "Pagado" o vacío para ambos.
        """
        nombre = None
        if (propiedad or "").strip():
            nombre = resolver_propiedad(propiedad)
            if nombre is None:
                return {
                    "ok": False,
                    "error": f"No reconozco la propiedad '{propiedad}'.",
                    "opciones": list(NOMBRES_PROPIEDADES),
                }
        try:
            periodo = _parsear_mes(mes)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        estado_txt = (estado or "").strip().lower()
        filtro_estado = (
            EstadoPago.PAGADO.value if estado_txt.startswith("pag")
            else EstadoPago.PENDIENTE.value if estado_txt else None
        )
        try:
            gastos = self._db.buscar_gastos(
                servicio=(servicio or "").strip() or None,
                propiedad=nombre,
                mes=periodo,
                estado=filtro_estado,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Error al buscar gastos")
            return {"ok": False, "error": "No se pudo acceder a la planilla."}
        resultado: dict = {
            "ok": True,
            "cantidad": len(gastos),
            "gastos": [
                {
                    "id_transaccion": g["id"],
                    "propiedad": g["propiedad"],
                    "servicio": g["servicio"],
                    "monto": g["monto"],
                    "vencimiento": f"{g['vencimiento']:%d/%m/%Y}" if g["vencimiento"] else "",
                    "estado": g["estado"],
                }
                for g in gastos[:MAX_RESULTADOS_BUSQUEDA]
            ],
        }
        if len(gastos) > MAX_RESULTADOS_BUSQUEDA:
            resultado["hay_mas"] = True  # Conviene pedir más datos (mes, propiedad...)
        if not gastos:
            resultado["mensaje"] = (
                "No hay gastos así en la planilla del mes. Los de meses ya cerrados "
                "no se pueden corregir ni borrar desde el chat."
            )
        return resultado

    def corregir_gasto(
        self,
        id_transaccion: str,
        propiedad: str,
        servicio: str,
        monto: str,
        vencimiento: str,
        estado: str,
    ) -> dict:
        """Corrige un gasto YA cargado: un monto o una fecha mal anotados, la propiedad o el
        servicio equivocados, o un pago marcado por error. Pasá SOLO los datos que cambian;
        los demás, vacíos.

        Args:
            id_transaccion: ID del gasto (lo devuelven registrar_gasto, marcar_pagado,
                consultar_pendientes y buscar_gastos).
            propiedad: Nueva propiedad (una de la lista), o vacío si no cambia.
            servicio: Nuevo servicio o concepto, o vacío si no cambia.
            monto: Nuevo importe en pesos, como número sin símbolos, o vacío si no cambia.
            vencimiento: Nueva fecha de vencimiento DD/MM/AAAA, o vacío si no cambia.
            estado: "Pendiente" (no estaba pagado) o "Pagado", o vacío si no cambia.
        """
        id_transaccion = (id_transaccion or "").strip()
        if not id_transaccion:
            return {"ok": False, "error": "Falta el id_transaccion: buscalo con buscar_gastos."}

        cambios: dict[str, object] = {}
        if (propiedad or "").strip():
            nombre = resolver_propiedad(propiedad)
            if nombre is None:
                return {
                    "ok": False,
                    "error": f"No reconozco la propiedad '{propiedad}'.",
                    "opciones": list(NOMBRES_PROPIEDADES),
                }
            if not es_activa(nombre):
                return _error_inactiva(nombre)
            cambios["propiedad"] = nombre
        if (servicio or "").strip():
            cambios["servicio"] = servicio.strip().title()
        if str(monto or "").strip():
            valor = _a_monto(str(monto))
            if valor is None or valor <= 0:
                return {"ok": False, "error": f"Monto inválido: {monto}. Debe ser mayor a 0."}
            cambios["monto"] = valor
        if (vencimiento or "").strip():
            try:
                cambios["vencimiento"] = _parsear_fecha(vencimiento)
            except ValueError as exc:
                return {"ok": False, "error": f"{exc}. Usá DD/MM/AAAA."}
        if (estado or "").strip():
            estado_txt = estado.strip().lower()
            if estado_txt.startswith("pag"):
                cambios["estado"] = EstadoPago.PAGADO
            elif estado_txt.startswith(("pend", "venc", "no")):
                cambios["estado"] = EstadoPago.PENDIENTE
            else:
                return {"ok": False, "error": 'Estado inválido: usá "Pendiente" o "Pagado".'}
        if not cambios:
            return {"ok": False, "error": "No indicaste ningún dato para corregir."}

        try:
            antes, despues = self._db.modificar_gasto(
                id_transaccion, cambios, es_de_boleta=_es_de_boleta
            )
        except GastoNoEditableError as exc:
            return self._error_no_editable(exc)
        except GastoDuplicadoError as exc:
            # No se escribió nada.
            return {"ok": False, "duplicado": True, "mensaje": str(exc)}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001
            logger.exception("Error al corregir gasto")
            return {"ok": False, "error": "No se pudo acceder a la planilla."}

        cambios_txt = _describir_cambios(antes, despues)
        if not cambios_txt:
            return {"ok": True, "sin_cambios": True, "mensaje": "Ya tenía esos datos."}
        gasto = f"{antes['Servicio/Gasto']} de {antes['Propiedad']}"
        self._contar_escritura(f"{gasto} corregido: {'; '.join(cambios_txt)}")
        return {"ok": True, "gasto": gasto, "cambios": cambios_txt}

    def eliminar_gasto(self, id_transaccion: str) -> dict:
        """Pide borrar un gasto cargado por error (repetido o que no correspondía).
        NO lo borra: el sistema le manda a la persona un mensaje con botones para que
        confirme. No usar para pagos: si algo se pagó, usá marcar_pagado.

        Args:
            id_transaccion: ID del gasto a borrar.
        """
        id_transaccion = (id_transaccion or "").strip()
        if not id_transaccion:
            return {"ok": False, "error": "Falta el id_transaccion: buscalo con buscar_gastos."}
        try:
            fila = self._db.obtener_gasto_editable(id_transaccion)
        except GastoNoEditableError as exc:
            return self._error_no_editable(exc)
        except Exception:  # noqa: BLE001
            logger.exception("Error al buscar el gasto a borrar")
            return {"ok": False, "error": "No se pudo acceder a la planilla."}
        if not PATRON_ID.fullmatch(id_transaccion):
            return {
                "ok": False,
                "error": "Ese gasto fue cargado a mano: hay que borrarlo en la planilla.",
            }

        if not hasattr(self._local, "borrados"):
            self._local.borrados = []
        pedidos: list[dict] = self._local.borrados
        gasto = f"{fila['Servicio/Gasto']} de {fila['Propiedad']} por {_monto_ar(fila['Monto'])}"
        if all(p["ID_Transaccion"] != fila["ID_Transaccion"] for p in pedidos):
            if len(pedidos) >= MAX_BORRADOS_POR_TURNO:
                return {
                    "ok": False,
                    "error": "Ya hay varios borrados esperando confirmación: de a pocos.",
                }
            pedidos.append(fila)
        return {
            "ok": True,
            "pendiente_confirmacion": True,
            "gasto": gasto,
            "mensaje": "Todavía NO está borrado: la persona tiene que confirmar con el botón.",
        }

    @staticmethod
    def _error_no_editable(exc: GastoNoEditableError) -> dict:
        respuesta = {"ok": False, "motivo": exc.motivo, "mensaje": str(exc)}
        if exc.motivo == "no_existe":
            respuesta["sugerencia"] = "Buscá el ID correcto con buscar_gastos."
        elif exc.motivo == "id_repetido":
            respuesta["sugerencia"] = "Hay que revisarlo a mano en la planilla."
        return respuesta


class AsistenteGemini:
    """Mantiene un historial por chat de Telegram y llama a Gemini con
    reintentos y modelos de respaldo ante saturación (503/429)."""

    def __init__(
        self,
        api_key: str,
        modelos: tuple[str, ...],
        herramientas: HerramientasPagos,
        max_turnos: int = 10,
        timeout_segundos: int = TIMEOUT_EXTRACCION_SEGUNDOS,
        ttl_sesion_segundos: float = SESION_TTL_SEGUNDOS,
        max_sesiones: int = MAX_SESIONES,
        url_base: str | None = None,  # Solo para pruebas con un servidor falso
    ) -> None:
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                base_url=url_base,
                timeout=timeout_segundos * 1000,  # milisegundos
                retry_options=types.HttpRetryOptions(attempts=INTENTOS_POR_MODELO),
            ),
        )
        self._modelos = modelos
        self._herramientas = herramientas
        self._funciones = herramientas.como_funciones()
        self._max_turnos = max_turnos
        # [PARCHE 3] Ordenado del menos al más recientemente usado (LRU + TTL deslizante).
        self._sesiones: OrderedDict[int, _Sesion] = OrderedDict()
        self._lock_sesiones = threading.Lock()
        self._local_metricas = threading.local()  # [TAREA 4] Por hilo = por mensaje
        # [TAREA 4] modelo -> momento (time.monotonic) hasta el que se saltea
        self._pausados: dict[str, float] = {}
        self._lock_pausas = threading.Lock()
        self._ttl_sesion = ttl_sesion_segundos
        self._max_sesiones = max_sesiones

    def procesar(
        self, chat_id: int, texto: str, adjunto: Adjunto | None = None
    ) -> RespuestaAsistente:
        """Envía el mensaje (y el archivo, si hay) y devuelve la respuesta final, con los
        borrados que haya que confirmar. El SDK ejecuta las funciones que Gemini elija."""
        inicio = time.perf_counter()
        iniciar_metricas()  # [TAREA 4] Cuenta las llamadas a Sheets de este mensaje
        try:
            return self._procesar(chat_id, texto, adjunto, inicio)
        finally:
            self._registrar_metricas(inicio, adjunto)

    def _registrar_metricas(self, inicio: float, adjunto: Adjunto | None) -> None:
        """[TAREA 4] Una línea por mensaje: dónde se fue el tiempo (Sheets vs. Gemini)."""
        total = time.perf_counter() - inicio
        m = leer_metricas()
        extraccion = getattr(self._local_metricas, "seg_extraccion", 0.0)
        sheets = m.get("seg_lecturas", 0.0) + m.get("seg_escrituras", 0.0)
        logger.info(
            "Métricas: total %.1fs | tipo %s | extracción %.1fs | Sheets %d lecturas %.1fs + "
            "%d escrituras %.1fs | Gemini y resto %.1fs",
            total,
            adjunto.mime_type if adjunto else "texto",
            extraccion,
            m.get("lecturas", 0),
            m.get("seg_lecturas", 0.0),
            m.get("escrituras", 0),
            m.get("seg_escrituras", 0.0),
            max(total - extraccion - sheets, 0.0),
        )

    def _procesar(
        self, chat_id: int, texto: str, adjunto: Adjunto | None, inicio: float
    ) -> RespuestaAsistente:
        self._local_metricas.seg_extraccion = 0.0
        partes: list[types.Part] = []
        if adjunto and es_extraible(adjunto.mime_type):
            # Imagen/PDF: primero lectura estructurada + validación; el asistente
            # recibe solo los datos limpios, nunca la imagen.
            t0 = time.perf_counter()
            resultados = self._extraer(adjunto)
            self._local_metricas.seg_extraccion = time.perf_counter() - t0
            if not resultados:
                return MSJ_NO_LEGIBLE
            bloque = self._texto_extraccion(resultados)
            logger.info("Extracción: %s", bloque.replace("\n", " | "))
            texto = f"{texto}\n{bloque}"
        elif adjunto:  # Audio: va directo al asistente.
            partes.append(types.Part.from_bytes(data=adjunto.datos, mime_type=adjunto.mime_type))

        sesion = self._obtener_sesion(chat_id)
        with sesion.lock:  # Un mensaje a la vez por chat: evita mezclar historiales.
            if sesion.turnos >= self._max_turnos:
                sesion.historial, sesion.turnos = [], 0
            with self._lock_sesiones:  # [TARJETA 2] Lo que pasó con los botones
                avisos, sesion.avisos = sesion.avisos, []
            if avisos:
                texto = "\n".join(f"[Aviso del sistema: {a}]" for a in avisos) + "\n" + texto
            partes.append(types.Part.from_text(text=texto))
            mensaje = types.Content(role="user", parts=partes)

            contenidos = [*sesion.historial, mensaje]
            respuesta = self._generar(contenidos)

            nuevo_historial = list(respuesta.automatic_function_calling_history or contenidos)
            if respuesta.candidates and respuesta.candidates[0].content:
                nuevo_historial.append(respuesta.candidates[0].content)
            sesion.historial = _sin_archivos(nuevo_historial)
            sesion.turnos += 1

        return RespuestaAsistente(
            texto=(respuesta.text or "").strip() or "Listo.",
            borrados_pedidos=self._herramientas.borrados_pedidos,
        )

    def registrar_aviso(self, chat_id: int, aviso: str) -> None:
        """[TARJETA 2] Deja un aviso para el próximo mensaje del chat (ej. que se confirmó
        un borrado con el botón), así el modelo sabe qué pasó. Si la sesión ya expiró no
        hace falta: el modelo tampoco recuerda el pedido. No bloquea: no espera a Gemini."""
        with self._lock_sesiones:
            sesion = self._sesiones.get(chat_id)
            if sesion is not None:
                sesion.avisos.append(aviso)

    def _extraer(self, adjunto: Adjunto) -> list[ResultadoExtraccion] | None:
        """Etapa 1: Gemini lee el archivo con response_schema (JSON estricto).
        Etapa 2: validar() controla cada cuota en Python. None si no se pudo leer."""
        contenidos = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_bytes(data=adjunto.datos, mime_type=adjunto.mime_type),
                    types.Part.from_text(text="Extraé los datos de este documento."),
                ],
            )
        ]
        respuesta = self._generar(contenidos, crear_config=self._config_extraccion)
        try:
            boleta = respuesta.parsed
            if not isinstance(boleta, ResultadoBoleta):
                boleta = ResultadoBoleta.model_validate_json(respuesta.text or "")
        except ValidationError:
            logger.warning("Gemini devolvió un JSON inválido: %s", (respuesta.text or "")[:300])
            return None
        if not boleta.cuotas:
            logger.warning("Gemini devolvió una lista de cuotas vacía.")
            return None
        # [PARCHE 1] Una boleta común trae 1 cuota; una bimestral, 2 (o más).
        return [validar(cuota) for cuota in boleta.cuotas]

    @staticmethod
    def _texto_extraccion(resultados: list[ResultadoExtraccion]) -> str:
        """Une los bloques de cada cuota para el asistente conversacional."""
        if len(resultados) == 1:
            return resultados[0].como_texto()
        total = len(resultados)
        bloques = [
            f"[BOLETA EN {total} CUOTAS — registrá CADA cuota por separado con registrar_gasto, "
            "con su propio monto y vencimiento]"
        ]
        bloques += [
            f"[CUOTA {n} DE {total}]\n{resultado.como_texto()}"
            for n, resultado in enumerate(resultados, start=1)
        ]
        return "\n".join(bloques)

    def _generar(
        self,
        contenidos: list[types.Content],
        crear_config: Callable[[str], types.GenerateContentConfig] | None = None,
    ) -> types.GenerateContentResponse:
        """Prueba cada modelo en orden. Si uno ya escribió en la planilla y después
        falla, NO se pasa al siguiente para no duplicar registros."""
        crear_config = crear_config or self._config
        self._herramientas.reiniciar_turno()
        codigos: list[int] = []
        inicio_total = time.monotonic()
        for modelo in self._orden_modelos():
            inicio = time.monotonic()
            try:
                respuesta = self._client.models.generate_content(
                    model=modelo, contents=contenidos, config=crear_config(modelo)
                )
            except errors.APIError as exc:
                if exc.code not in CODIGOS_CAMBIO_MODELO:
                    raise
                codigos.append(exc.code)
                self._pausar(modelo, exc.code)
                logger.warning(
                    "%s respondió %s tras %.1fs (%s); probando el siguiente modelo.",
                    modelo, exc.code, time.monotonic() - inicio, str(exc.message)[:200],
                )
                if self._herramientas.hubo_escrituras:
                    break
                continue
            except httpx.TransportError as exc:
                # Timeout o corte de red. No es APIError: sin esto
                # salía como error genérico y el bot pedía reenviar algo ya guardado.
                codigos.append(0)
                self._pausar(modelo, 0)
                logger.warning(
                    "%s sin respuesta tras %.1fs (%r); probando el siguiente modelo.",
                    modelo, time.monotonic() - inicio, exc,
                )
                if self._herramientas.hubo_escrituras:
                    break
                continue
            self._despausar(modelo)
            total = time.monotonic() - inicio_total
            logger.info(
                "Respuesta de %s en %.1fs (espera total %.1fs, %s modelo(s) probado(s))",
                modelo, time.monotonic() - inicio, total, len(codigos) + 1,
            )
            return respuesta
        logger.warning(
            "Ningún modelo respondió tras %.1fs (códigos: %s).",
            time.monotonic() - inicio_total, codigos,
        )
        raise IANoDisponibleError(
            self._herramientas.hubo_escrituras,
            por_cuota=bool(codigos) and all(c == 429 for c in codigos),
            escrituras=self._herramientas.detalle_escrituras,
        )

    # ---------- [TAREA 4] Pausa de modelos que fallan ----------
    def _orden_modelos(self) -> list[str]:
        """Modelos en el orden configurado, con los pausados al final (ordenados por cuál
        se libera antes). Nunca se descarta ninguno: si todos están pausados igual se
        prueban, así el bot no deja de responder por una pausa."""
        ahora = time.monotonic()
        with self._lock_pausas:
            pausas = {m: hasta for m, hasta in self._pausados.items() if hasta > ahora}
            self._pausados = pausas  # Limpia las pausas vencidas
        disponibles = [m for m in self._modelos if m not in pausas]
        salteados = sorted((m for m in self._modelos if m in pausas), key=pausas.__getitem__)
        if salteados and disponibles:
            logger.info(
                "Salteo por ahora: %s",
                ", ".join(f"{m} ({(pausas[m] - ahora) / 60:.0f} min)" for m in salteados),
            )
        return disponibles + salteados

    def _pausar(self, modelo: str, codigo: int) -> None:
        if codigo == 429:
            segundos = PAUSA_CUOTA_SEGUNDOS
        elif codigo == 404:
            segundos = PAUSA_NO_EXISTE_SEGUNDOS
        else:  # 500/503/504 o sin respuesta (0)
            segundos = PAUSA_TRANSITORIO_SEGUNDOS
        with self._lock_pausas:
            self._pausados[modelo] = time.monotonic() + segundos
        logger.info("%s pausado %d min (código %s).", modelo, segundos // 60, codigo)

    def _despausar(self, modelo: str) -> None:
        with self._lock_pausas:
            self._pausados.pop(modelo, None)

    def verificar_modelos(self) -> None:
        """Al arrancar: prueba cada modelo en paralelo (rápido, sin reintentos) y descarta
        los que dan 404. Un 503/timeout es transitorio y el modelo se conserva."""
        with ThreadPoolExecutor(max_workers=len(self._modelos)) as pool:
            resultados = list(pool.map(self._modelo_responde, self._modelos))
        utilizables = tuple(m for m, ok in zip(self._modelos, resultados) if ok)

        if len(utilizables) < len(self._modelos):
            self._loguear_modelos_flash()  # Ayuda a elegir el nombre correcto para el .env
        if not utilizables:
            logger.error("Ningún modelo configurado está disponible. Revisá GEMINI_MODEL.")
            return
        self._modelos = utilizables
        logger.info("Modelos Gemini en uso (en orden): %s", ", ".join(utilizables))

    def _modelo_responde(self, modelo: str) -> bool:
        """Prueba mínima de 15 s como máximo y sin reintentos."""
        try:
            self._client.models.generate_content(
                model=modelo,
                contents="Respondé solo: ok",
                config=types.GenerateContentConfig(
                    max_output_tokens=16,
                    thinking_config=self._pensamiento(modelo),
                    http_options=types.HttpOptions(
                        timeout=15_000, retry_options=types.HttpRetryOptions(attempts=1)
                    ),
                ),
            )
        except errors.APIError as exc:
            if exc.code == 404:
                logger.warning("%s no se puede usar (404): %s", modelo, str(exc.message)[:200])
                return False
            logger.warning("Prueba de %s dio %s; se conserva igual.", modelo, exc.code)
        except Exception:  # noqa: BLE001
            logger.warning("No pude probar %s a tiempo; se conserva igual.", modelo)
        return True

    def _loguear_modelos_flash(self) -> None:
        try:
            flash = sorted(
                (m.name or "").removeprefix("models/")
                for m in self._client.models.list()
                if "flash" in (m.name or "")
            )
            logger.info("Modelos Flash que lista tu API key: %s", ", ".join(flash))
        except Exception:  # noqa: BLE001
            pass

    def _obtener_sesion(self, chat_id: int) -> _Sesion:
        """[PARCHE 3] Devuelve la sesión del chat renovando su TTL. Antes, descarta las
        sesiones inactivas y, si se supera MAX_SESIONES, las menos usadas."""
        ahora = time.monotonic()
        with self._lock_sesiones:
            self._purgar_sesiones(ahora)
            sesion = self._sesiones.pop(chat_id, None)
            if sesion is None:
                sesion = _Sesion()
            sesion.ultimo_uso = ahora
            self._sesiones[chat_id] = sesion  # Al final = la más reciente
            while len(self._sesiones) > self._max_sesiones:
                descartado, _ = self._sesiones.popitem(last=False)
                logger.info("Sesión del chat %s descartada por límite de memoria.", descartado)
            return sesion

    def _purgar_sesiones(self, ahora: float) -> None:
        """Elimina desde el inicio (las más viejas) hasta la primera sesión vigente.
        Se llama con self._lock_sesiones tomado."""
        while self._sesiones:
            chat_id, sesion = next(iter(self._sesiones.items()))
            if ahora - sesion.ultimo_uso < self._ttl_sesion:
                break
            del self._sesiones[chat_id]
            logger.info("Sesión del chat %s expirada por inactividad.", chat_id)

    def _config(self, modelo: str) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            system_instruction=self._instrucciones(),
            tools=self._funciones,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                maximum_remote_calls=5
            ),
            thinking_config=self._pensamiento(modelo),
            temperature=0.2,
            http_options=types.HttpOptions(timeout=TIMEOUT_CHAT_SEGUNDOS * 1000),
        )

    def _config_extraccion(self, modelo: str) -> types.GenerateContentConfig:
        """Sin herramientas y con salida JSON obligatoria según ResultadoBoleta."""
        return types.GenerateContentConfig(
            system_instruction=instrucciones_extraccion(),
            response_mime_type="application/json",
            response_schema=ResultadoBoleta,  # [PARCHE 1] Wrapper con la lista de cuotas
            thinking_config=self._pensamiento(modelo),
            temperature=0.0,
        )

    @staticmethod
    def _pensamiento(modelo: str) -> types.ThinkingConfig | None:
        """Cada familia acepta un parámetro distinto; uno equivocado da error 400.
        - 2.5: thinking_budget (0 = sin razonamiento extra, más rápido).
        - 2.0 y anteriores: no razonan, no se envía nada.
        - 3.x y alias "latest": thinking_level (LOW es el mínimo común)."""
        if modelo.startswith("gemini-2.5"):
            return types.ThinkingConfig(thinking_budget=0)
        if modelo.startswith(("gemini-2.0", "gemini-1.")):
            return None
        return types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)

    @staticmethod
    def _instrucciones() -> str:
        return f"""Sos el asistente de pagos de una familia. Hoy es {datetime.now(TZ).date():%d/%m/%Y}.
Hablás en español rioplatense, con frases cortas, claras y amables: quien te escribe es una persona mayor.

Propiedades (usá siempre el nombre entre comillas):
{describir_propiedades()}

Reglas:
- Las fotos y PDFs ya fueron leídos por el sistema: te llegan como un bloque [DATOS EXTRAÍDOS DEL ARCHIVO]. Usá esos valores EXACTAMENTE (propiedad, servicio, monto, vencimiento); no los recalcules ni los cambies.
- Si el bloque trae [PROBLEMAS], NO guardes nada: preguntale a la persona solo por esos datos, con palabras simples.
- tipo_documento "factura": llamá a registrar_gasto con estado "Pendiente". Si no trae vencimiento, guardala igual con el vencimiento vacío (no preguntes antes de guardar).
- tipo_documento "comprobante_pago", o te dicen que algo ya se pagó: llamá directo a marcar_pagado con el servicio, el monto si lo dijeron o figura (si no, 0) y la propiedad solo si la dijeron o figura (si no, vacía). No preguntes la propiedad antes.
  - Si responde "monto_distinto": NO se marcó nada. Contale qué pendiente hay (servicio, monto y vencimiento) y preguntá si pagó ESE o si es un pago distinto.
    - Si es ese pendiente: marcar_pagado con su id_transaccion y monto 0. Si además pagó otro importe, corregí el monto con corregir_gasto.
    - Si es un pago distinto: registrar_gasto en estado "Pagado" con el monto que dijo.
  - Si responde "ambiguo": preguntá de cuál de las "opciones" es y volvé a llamar a marcar_pagado con esa propiedad.
  - Si responde "ya_pagado": contale que eso ya figura pagado (con el monto) y preguntá si es OTRO pago distinto. Solo si confirma que es otro, usá registrar_gasto en estado "Pagado".
  - SOLO si responde "sin_pendiente": registralo con registrar_gasto en estado "Pagado".
  - Ante cualquier otro error, NO registres nada nuevo: avisá el problema con palabras simples.
- Gastos generales o personales (Farmacia, Gimnasio, Celulares, Seguros, suscripciones y similares): si no mencionan otra propiedad, son de "{PROPIEDAD_POR_DEFECTO}". NO preguntes la propiedad: llamá a registrar_gasto con propiedad vacía. Ej: "anotá 25000 de gimnasio".
- Si una función responde "propiedad_inactiva": explicá con cariño y en pocas palabras que esa propiedad ya no se usa en el sistema y que no se anotó nada; preguntá si el gasto es de otra propiedad.
- Servicios de boleta (Luz, Gas, Cable, Agua...) sin propiedad clara: preguntá de cuál es, porque varias propiedades los tienen.
- Si preguntan qué falta pagar: consultar_pendientes.
- Pasá el "ID de archivo" del mensaje en el parámetro comprobante cuando exista.
- Fechas en DD/MM/AAAA. Montos como número.
- Si un dato es dudoso o ilegible, preguntá antes de guardar. Nunca inventes montos ni fechas.
- Si la función informa duplicado, avisalo y no insistas.
- Si registrar_gasto responde "falta_vencimiento": confirmá que quedó anotado y preguntá cuándo vence. Si te dice la fecha, usá corregir_gasto con ese id_transaccion pasando SOLO el vencimiento. Si no la sabe, está bien: decile que el sistema se lo va a recordar una vez por semana.
- Para CORREGIR algo ya anotado (monto, fecha, servicio, propiedad, o "no lo pagué, me equivoqué"): corregir_gasto con el id_transaccion, pasando SOLO los datos que cambian y el resto vacío. Si te dicen que algo ya se pagó, eso NO es una corrección: usá marcar_pagado.
- El id_transaccion lo devuelven registrar_gasto, marcar_pagado, consultar_pendientes y buscar_gastos. Usá el de esta conversación; si no lo tenés, buscalo con buscar_gastos (servicio, propiedad, mes). Si aparece más de uno, preguntá cuál con datos simples (monto, fecha). Nunca adivines ni inventes un ID.
- Nunca le muestres el id_transaccion a la persona.
- Para BORRAR algo cargado por error (repetido o que no correspondía): eliminar_gasto. Eso NO borra: el sistema le manda a la persona un mensaje con botones. Decile que confirme con el botón; nunca digas que ya está borrado.
- Si responde motivo "mes_cerrado": explicá que ese gasto ya está archivado en un mes cerrado y no se puede cambiar desde acá.
- Los [Aviso del sistema] te cuentan lo que la persona confirmó o canceló con los botones.
- Confirmá siempre lo que hiciste en una o dos líneas, con montos como $25.000. Usá los datos que devuelve la función (el monto de la fila que se marcó), no los que escribió la persona."""

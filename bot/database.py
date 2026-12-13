"""Capa de acceso a datos: Google Sheets como única base de datos (gspread)."""
from __future__ import annotations

import functools
import json
import logging
import math
import os
import random
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from typing import ClassVar, ParamSpec, TypeVar
from zoneinfo import ZoneInfo

import gspread
import requests
from google.auth.exceptions import RefreshError, TransportError
from gspread.exceptions import APIError, SpreadsheetNotFound, WorksheetNotFound
from gspread.urls import DRIVE_FILES_API_V3_URL
from gspread.utils import (
    DateTimeOption,
    ValueInputOption,
    ValueRenderOption,
    rowcol_to_a1,
)

logger = logging.getLogger(__name__)

P = ParamSpec("P")
T = TypeVar("T")

# ---------- [MEJORA 1] Reintentos ante fallas transitorias de Google ----------
INTENTOS_SHEETS = 4  # 1 intento + 3 reintentos
ESPERA_BASE_SEGUNDOS = 1.0  # 1 s, 2 s, 4 s (+ jitter aleatorio)
ESPERA_MAXIMA_SEGUNDOS = 8.0
TIMEOUT_SHEETS_SEGUNDOS = 20  # Sin timeout, una conexión colgada bloqueaba para siempre
CODIGOS_TRANSITORIOS = frozenset({408, 429, 500, 502, 503, 504})
ERRORES_DE_RED: tuple[type[Exception], ...] = (
    requests.exceptions.ConnectionError,  # Micro-cortes, conexión reseteada
    requests.exceptions.Timeout,
    TransportError,  # Red caída al renovar el token de Google
)


_estado_reintento = threading.local()  # Marca por hilo: "ya estoy dentro de un reintento"


def _es_transitorio(exc: Exception) -> bool:
    """True si vale la pena reintentar (errores de permisos o datos fallan de inmediato)."""
    if isinstance(exc, APIError):
        return exc.code in CODIGOS_TRANSITORIOS
    return isinstance(exc, ERRORES_DE_RED)


def reintentar_red(funcion: Callable[P, T]) -> Callable[P, T]:
    """Decorador: reintenta con backoff exponencial + jitter ante errores transitorios.
    Agotados los intentos (o ante un error no transitorio) relanza la excepción original."""

    @functools.wraps(funcion)
    def envoltura(*args: P.args, **kwargs: P.kwargs) -> T:
        # Si ya hay un reintento externo en este hilo, no se anida otro: evita que un método
        # decorado que llama a otro decorado multiplique los intentos (4 x 4 = 16).
        if getattr(_estado_reintento, "activo", False):
            return funcion(*args, **kwargs)

        _estado_reintento.activo = True
        try:
            for intento in range(1, INTENTOS_SHEETS + 1):
                try:
                    return funcion(*args, **kwargs)
                except Exception as exc:
                    if intento == INTENTOS_SHEETS or not _es_transitorio(exc):
                        raise
                    espera = min(
                        ESPERA_BASE_SEGUNDOS * 2 ** (intento - 1), ESPERA_MAXIMA_SEGUNDOS
                    )
                    espera += random.uniform(0, espera / 2)  # Evita reintentos sincronizados
                    logger.warning(
                        "Google Sheets falló en %s (intento %s/%s: %r); reintento en %.1f s.",
                        funcion.__name__, intento, INTENTOS_SHEETS, exc, espera,
                    )
                    time.sleep(espera)
            raise AssertionError("Inalcanzable: el último intento relanza la excepción")
        finally:
            _estado_reintento.activo = False

    return envoltura

TZ = ZoneInfo("America/Argentina/Buenos_Aires")
SPREADSHEET_NAME = "Control_Gastos_Familiar"



# ---------- [TAREA 4] Métricas de acceso a Sheets por mensaje ----------
# Cada mensaje se procesa entero en un mismo hilo (asyncio.to_thread), así que un
# contador por hilo mide exactamente las llamadas a Google de ESE mensaje.
_metricas = threading.local()


def iniciar_metricas() -> None:
    """Pone en cero los contadores del hilo actual (al empezar a procesar un mensaje)."""
    _metricas.datos = {"lecturas": 0, "seg_lecturas": 0.0, "escrituras": 0, "seg_escrituras": 0.0}


def leer_metricas() -> dict:
    """Contadores del hilo actual. Vacío si no se llamó a iniciar_metricas()."""
    return dict(getattr(_metricas, "datos", {}))


def _medido(tipo: str, funcion: Callable[P, T]) -> Callable[P, T]:
    """Envuelve una llamada a Google y suma su duración a 'lecturas' o 'escrituras'."""

    @functools.wraps(funcion)
    def envuelta(*args: P.args, **kwargs: P.kwargs) -> T:
        inicio = time.perf_counter()
        try:
            return funcion(*args, **kwargs)
        finally:
            datos = getattr(_metricas, "datos", None)
            if datos is not None:
                datos[tipo] += 1
                datos[f"seg_{tipo}"] += time.perf_counter() - inicio

    return envuelta


class Hoja:
    """Nombres de las pestañas de la planilla."""

    MES_ACTUAL = "Gastos_Mes_Actual"
    HISTORICO = "Registro_Historico"  # Reservada para análisis futuro (Power BI)


COLUMNAS_GASTO = [
    "ID_Transaccion", "Fecha_Carga", "Propiedad", "Servicio/Gasto",
    "Monto", "Vencimiento", "Estado", "URL_Comprobante",
]
# [PARCHE 4] Índices de columna para leer filas como listas (get_all_values).
COL_ID = COLUMNAS_GASTO.index("ID_Transaccion")
COL_FECHA_CARGA = COLUMNAS_GASTO.index("Fecha_Carga")
COL_PROPIEDAD = COLUMNAS_GASTO.index("Propiedad")
COL_SERVICIO = COLUMNAS_GASTO.index("Servicio/Gasto")
COL_MONTO = COLUMNAS_GASTO.index("Monto")
COL_VENCIMIENTO = COLUMNAS_GASTO.index("Vencimiento")
COL_ESTADO = COLUMNAS_GASTO.index("Estado")
COL_URL = COLUMNAS_GASTO.index("URL_Comprobante")

# [TARJETA 1B] El histórico agrega al final cuándo se archivó cada fila (útil para Power BI).
COLUMNAS_HISTORICO = [*COLUMNAS_GASTO, "Fecha_Cierre"]

ESQUEMA: dict[str, list[str]] = {
    Hoja.MES_ACTUAL: COLUMNAS_GASTO,
    Hoja.HISTORICO: COLUMNAS_HISTORICO,
}


class EstadoPago(str, Enum):
    PENDIENTE = "Pendiente"
    PAGADO = "Pagado"
    VENCIDO = "Vencido"


# Solo estas filas cuentan como "por pagar". Antes se usaba "!= Pagado", y cualquier
# fila basura (ej. un autocompletado de Sheets) aparecía como pendiente.
ESTADOS_POR_PAGAR = frozenset({EstadoPago.PENDIENTE.value, EstadoPago.VENCIDO.value})


class PagoAmbiguoError(Exception):
    """Hay varios pendientes del mismo servicio en distintas propiedades: hay que preguntar."""

    def __init__(self, candidatos: list[dict]) -> None:
        self.candidatos = candidatos
        props = ", ".join(sorted({str(c["Propiedad"]) for c in candidatos}))
        super().__init__(f"Hay pendientes de ese servicio en: {props}")


# Diferencia máxima (en pesos) para considerar que dos montos son el mismo (redondeos).
TOLERANCIA_MONTO = 1.0


class MontoDistintoError(Exception):
    """Hay pendientes de ese servicio, pero ninguno por el monto informado.
    No se escribe nada: hay que preguntar si es ese pendiente o un pago distinto."""

    def __init__(self, monto: float, candidatos: list[dict]) -> None:
        self.monto = monto
        self.candidatos = candidatos
        super().__init__(f"Ningún pendiente de ese servicio es por {monto}")


# ---------- [TARJETA 2] Corrección y borrado ----------
# Campo -> columna. ID, Fecha_Carga y URL_Comprobante nunca se modifican desde el chat.
CAMPOS_MODIFICABLES: dict[str, int] = {
    "propiedad": COL_PROPIEDAD,
    "servicio": COL_SERVICIO,
    "monto": COL_MONTO,
    "vencimiento": COL_VENCIMIENTO,
    "estado": COL_ESTADO,
}
ESTADOS_CORREGIBLES = frozenset({EstadoPago.PENDIENTE, EstadoPago.PAGADO})


class GastoNoEditableError(Exception):
    """El gasto no se puede modificar ni borrar. No se escribió nada.

    motivo:
    - "no_existe": el ID no está en ninguna hoja.
    - "mes_cerrado": el ID ya está en Registro_Historico (archivado con /cerrar_mes).
    - "id_repetido": hay más de una fila con ese ID (carga manual): no se adivina cuál."""

    MENSAJES: ClassVar[dict[str, str]] = {
        "no_existe": "No encontré ese gasto en la planilla.",
        "mes_cerrado": "Ese gasto pertenece a un mes cerrado: ya está en el histórico.",
        "id_repetido": "Hay más de una fila con ese código en la planilla.",
    }

    def __init__(self, motivo: str, id_transaccion: str) -> None:
        self.motivo = motivo
        self.id_transaccion = id_transaccion
        super().__init__(self.MENSAJES.get(motivo, motivo))


class GastoDuplicadoError(Exception):
    """La corrección dejaría dos boletas del mismo servicio y propiedad en el mes."""

    def __init__(self, existente: dict) -> None:
        self.existente = existente
        super().__init__(
            f"Ya hay un {existente['Servicio/Gasto']} de {existente['Propiedad']} en ese mes."
        )


@dataclass
class Gasto:
    """Una fila de gasto lista para persistir."""

    propiedad: str
    servicio: str
    monto: float
    vencimiento: date | None = None
    estado: EstadoPago = EstadoPago.PENDIENTE
    url_comprobante: str = ""
    id_transaccion: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    fecha_carga: datetime = field(default_factory=lambda: datetime.now(TZ))

    def to_row(self) -> list:
        return [
            self.id_transaccion,
            self.fecha_carga.strftime("%Y-%m-%d %H:%M"),
            self.propiedad,
            self.servicio,
            float(self.monto),
            self.vencimiento.isoformat() if self.vencimiento else "",
            EstadoPago(self.estado).value,
            self.url_comprobante,
        ]


def _normalizar(texto: object) -> str:
    """Minúsculas, sin acentos ni espacios extra: 'Casa  Centro' == 'casa centro'."""
    sin_acentos = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode()
    return " ".join(sin_acentos.casefold().split())


def _parsear_fecha_celda(valor: object, avisar: bool = False) -> date | None:
    """Fecha de una celda (AAAA-MM-DD, o DD/MM/AAAA si alguien la editó a mano).
    None si está vacía o no se entiende."""
    texto = str(valor or "").strip()
    for formato in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    if texto and avisar:
        logger.warning("Vencimiento ilegible en la planilla: %r", texto)
    return None


def _parsear_vencimiento(valor: object) -> date | None:
    """Fecha de la celda Vencimiento; avisa en el log si no se entiende."""
    return _parsear_fecha_celda(valor, avisar=True)


def _periodo_de_fila(fila: list) -> str:
    """[TARJETA 1A] Período 'YYYY-MM' de una fila: por Vencimiento o, si no tiene,
    por Fecha_Carga. Vacío si ninguna de las dos se entiende."""
    fecha = _parsear_fecha_celda(fila[COL_VENCIMIENTO])
    if fecha is None:
        partes = str(fila[COL_FECHA_CARGA] or "").split()
        fecha = _parsear_fecha_celda(partes[0]) if partes else None
    return f"{fecha:%Y-%m}" if fecha else ""


_PATRON_MILES = re.compile(r"^-?\d{1,3}(\.\d{3})+$")


def _a_monto(valor: object) -> float | None:
    """[TARJETA 1A] Monto de una celda como float, tolerante a cargas manuales:
    45200 / "45200.5" / "45.200" / "$ 45.200,50". None si no se entiende."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        numero = float(valor)
    else:
        texto = re.sub(r"[\s$ ]", "", str(valor or ""))
        if not texto:
            return None
        if "," in texto:  # Formato argentino: 45.200,50
            texto = texto.replace(".", "").replace(",", ".")
        elif _PATRON_MILES.match(texto):  # "45.200" = cuarenta y cinco mil doscientos
            texto = texto.replace(".", "")
        try:
            numero = float(texto)
        except ValueError:
            return None
    return numero if math.isfinite(numero) else None


@dataclass(frozen=True)
class ResumenMes:
    """[TARJETA 1A] Estado de un mes, calculado sin escribir en la planilla."""

    periodo: str  # 'YYYY-MM'
    totales_pagados: dict[str, float]  # Propiedad -> total pagado en el período
    cantidad_pagados: int
    pendientes: list[dict]  # Del período y atrasados de meses anteriores
    montos_ilegibles: int  # Filas cuyo monto no se pudo sumar

    @property
    def total_pagado(self) -> float:
        return sum(self.totales_pagados.values())

    @property
    def total_pendiente(self) -> float:
        return sum(p["monto"] for p in self.pendientes if p["monto"] is not None)


@dataclass(frozen=True)
class ResultadoCierre:
    """[TARJETA 1B] Qué hizo cerrar_mes()."""

    periodo: str  # 'YYYY-MM': se archiva lo pagado hasta este mes inclusive
    copiados: int
    total_copiado: float
    ya_archivados: int  # Estaban en el histórico por un cierre anterior
    sin_id: int  # Filas cargadas a mano sin ID: no se pueden archivar sin riesgo de duplicar


@dataclass(frozen=True)
class ResultadoLimpieza:
    """[TARJETA 1C] Qué hizo limpiar_archivados()."""

    periodo: str  # 'YYYY-MM': se limpia lo pagado hasta este mes inclusive
    borradas: int
    total_borrado: float
    sin_archivar: int  # Pagadas con ID pero no están en el histórico: falta /cerrar_mes
    modificadas: int  # Cambiaron después del cierre: no se borran para no perder el cambio
    sin_id: int = 0  # Cargadas a mano sin ID: nunca se archivan ni se borran solas


def _mismo_valor(columna: int, a: object, b: object) -> bool:
    """Compara dos celdas: los montos como número ("45.200" == 45200.0), el resto como texto."""
    if columna == COL_MONTO:
        return _a_monto(a) == _a_monto(b)
    return str(a).strip() == str(b).strip()


def _misma_fila(actual: list, archivada: list) -> bool:
    """True si la fila del mes coincide con su copia del histórico (las 8 columnas)."""
    return all(
        _mismo_valor(columna, actual[columna], archivada[columna])
        for columna in range(len(COLUMNAS_GASTO))
    )


def _rangos_descendentes(filas: list[int]) -> list[tuple[int, int]]:
    """[TARJETA 1C] Agrupa n° de fila (base 1) en rangos contiguos, de abajo hacia arriba.
    Devuelve (inicio, fin) en base 0 con fin exclusivo, como pide deleteDimension.
    [9, 3, 4, 5] -> [(8, 9), (2, 5)]"""
    rangos: list[tuple[int, int]] = []
    for n in sorted(set(filas), reverse=True):
        if rangos and rangos[-1][0] == n:  # n es justo la fila anterior al rango abierto
            rangos[-1] = (n - 1, rangos[-1][1])
        else:
            rangos.append((n - 1, n))
    return rangos


def _clave_mes(mes: date | str | None) -> str:
    """Devuelve el período como 'YYYY-MM'."""
    if mes is None:
        mes = datetime.now(TZ).date()
    return mes.strftime("%Y-%m") if isinstance(mes, date) else str(mes)[:7]


class SheetsDatabase:
    """Repositorio sobre Google Sheets.

    Credenciales (en orden de prioridad):
      1. Variable de entorno GOOGLE_CREDENTIALS_JSON con el contenido del JSON (nube).
      2. Archivo credentials.json (local).
    Si existe SPREADSHEET_ID, abre por ID (más robusto); si no, por nombre.
    """

    SCOPES = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    def __init__(
        self,
        spreadsheet_name: str = SPREADSHEET_NAME,
        credentials_path: str = "credentials.json",
    ) -> None:
        self._spreadsheet_name = spreadsheet_name
        self._credentials_path = credentials_path
        self._client: gspread.Client | None = None
        self._spreadsheet: gspread.Spreadsheet | None = None
        self._worksheets: dict[str, gspread.Worksheet] = {}
        # [MEJORA 2] Serializa verificación + escritura entre TODOS los chats del proceso.
        # Reentrante: insertar_si_no_existe() toma el lock y llama a insert_gasto(), que también.
        self._lock_escritura = threading.RLock()

    # ---------- Conexión ----------
    def connect(self) -> gspread.Spreadsheet:
        if self._spreadsheet is not None:
            return self._spreadsheet

        client = self._client = self._build_client()
        spreadsheet_id = os.getenv("SPREADSHEET_ID")
        try:
            self._spreadsheet = (
                client.open_by_key(spreadsheet_id)
                if spreadsheet_id
                else client.open(self._spreadsheet_name)
            )
        except SpreadsheetNotFound as exc:
            raise ConnectionError(
                f"No se encontró la planilla '{self._spreadsheet_name}'. "
                "¿La compartiste como Editor con el email de la service account?"
            ) from exc

        logger.info("Conectado a la planilla '%s'", self._spreadsheet.title)
        return self._spreadsheet

    def _build_client(self) -> gspread.Client:
        # [MEJORA 1] Cliente HTTP estándar: los reintentos los maneja @reintentar_red.
        # BackOffHTTPClient (marcado "not production ready" por gspread) reintentaba sin
        # tope ante un 5xx persistente (esperas de 128 s para siempre) y no cubría cortes de red.
        raw_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
        if raw_json:
            client = gspread.service_account_from_dict(json.loads(raw_json), scopes=self.SCOPES)
        else:
            client = gspread.service_account(filename=self._credentials_path, scopes=self.SCOPES)
        client.set_timeout(TIMEOUT_SHEETS_SEGUNDOS)
        return client

    # ---------- [MEJORA 3] Fail-fast ----------
    def verificar_acceso(self) -> None:
        """Prueba liviana al arrancar: credenciales válidas, planilla existente y permiso
        de edición. Lanza una excepción con un mensaje claro si algo falla."""
        try:
            spreadsheet = reintentar_red(self.connect)()
        except RefreshError as exc:
            raise RuntimeError(
                "Google rechazó las credenciales (clave vencida o revocada, o service account "
                "eliminada). Generá un credentials.json nuevo."
            ) from exc
        except APIError as exc:
            raise RuntimeError(
                f"Google Sheets rechazó el acceso a la planilla (código {exc.code}). "
                "Revisá que esté compartida como Editor con la service account."
            ) from exc

        try:
            puede_editar = self._puede_editar(spreadsheet.id)
        except Exception as exc:  # noqa: BLE001 - ej. Drive API deshabilitada: no es bloqueante
            logger.warning("No pude verificar el permiso de edición (%r); se continúa.", exc)
            return
        if not puede_editar:
            raise PermissionError(
                f"La planilla '{spreadsheet.title}' está compartida SOLO LECTURA con la service "
                "account: compartila como Editor."
            )
        logger.info("Acceso a Google Sheets verificado (lectura y escritura).")

    @reintentar_red
    def _puede_editar(self, spreadsheet_id: str) -> bool:
        """Consulta liviana a Drive: solo el campo capabilities.canEdit."""
        if self._client is None:
            raise RuntimeError("Cliente de Google no inicializado: llamá a connect() antes.")
        respuesta = self._client.http_client.request(
            "get",
            f"{DRIVE_FILES_API_V3_URL}/{spreadsheet_id}",
            params={"fields": "capabilities/canEdit", "supportsAllDrives": True},
        )
        return bool(respuesta.json()["capabilities"]["canEdit"])

    # ---------- Estructura ----------
    @reintentar_red
    def initialize_sheets(self) -> None:
        """Crea las pestañas faltantes y escribe encabezados en las vacías.
        Seguro de reintentar: cada intento vuelve a listar las pestañas y solo escribe
        lo que falta, así que un corte a mitad de camino no duplica nada."""
        spreadsheet = self.connect()
        existentes = {ws.title: ws for ws in spreadsheet.worksheets()}

        for titulo, columnas in ESQUEMA.items():
            ws = existentes.get(titulo)
            if ws is None:
                ws = spreadsheet.add_worksheet(title=titulo, rows=1000, cols=len(columnas))
                logger.info("Pestaña creada: %s", titulo)

            encabezado = ws.row_values(1)
            if not encabezado:
                ws.update(range_name="A1", values=[columnas])
                ws.freeze(rows=1)
            elif encabezado[0].strip() != columnas[0]:
                # La fila 1 tiene DATOS (se borró el encabezado a mano): sin esto, la
                # lectura descarta esa fila como si fuera el encabezado y queda invisible.
                # Seguro de reintentar: el reintento vuelve a leer la fila 1 y ya la ve bien.
                ws.insert_row(columnas, index=1, value_input_option=ValueInputOption.raw)
                ws.freeze(rows=1)
                logger.warning("Faltaba el encabezado en '%s': se reinsertó en la fila 1.", titulo)
            elif encabezado != columnas and encabezado == columnas[: len(encabezado)]:
                # [TARJETA 1B] Columnas nuevas al final (ej. Fecha_Cierre): se agregan sin
                # tocar los datos. Seguro de reintentar: reescribe el mismo encabezado.
                if ws.col_count < len(columnas):
                    ws.add_cols(len(columnas) - ws.col_count)
                ws.update(
                    range_name="A1", values=[columnas], value_input_option=ValueInputOption.raw
                )
                logger.info("Encabezado de '%s' ampliado: %s", titulo, columnas[len(encabezado):])
            elif encabezado != columnas:
                logger.warning("Encabezados inesperados en '%s': %s", titulo, encabezado)

            self._worksheets[titulo] = ws

    @reintentar_red
    def _get_worksheet(self, titulo: str) -> gspread.Worksheet:
        """Pestaña desde la caché; solo toca la red la primera vez (con reintentos)."""
        if titulo not in self._worksheets:
            try:
                self._worksheets[titulo] = self.connect().worksheet(titulo)
            except WorksheetNotFound as exc:
                raise RuntimeError(
                    f"Falta la pestaña '{titulo}'. Ejecutá initialize_sheets()."
                ) from exc
        return self._worksheets[titulo]

    # ---------- Escritura ----------
    def insert_gasto(self, gasto: Gasto, hoja: str = Hoja.MES_ACTUAL) -> str:
        """Agrega una fila y devuelve su ID_Transaccion. Con reintentos idempotentes."""
        ws = self._get_worksheet(hoja)
        primer_intento = True

        @reintentar_red
        def agregar() -> None:
            nonlocal primer_intento
            # [MEJORA 1] Si el intento anterior se cortó DESPUÉS de que Google guardó la
            # fila (se perdió solo la respuesta), reintentar a ciegas la duplicaría.
            if not primer_intento and gasto.id_transaccion in ws.col_values(COL_ID + 1):
                logger.info("Gasto %s ya estaba guardado; no se reinserta.", gasto.id_transaccion)
                return
            primer_intento = False
            _medido("escrituras", ws.append_row)(
                gasto.to_row(), value_input_option=ValueInputOption.raw, table_range="A1"
            )

        with self._lock_escritura:
            agregar()
        logger.info("Gasto %s insertado en %s", gasto.id_transaccion, hoja)
        return gasto.id_transaccion

    def insertar_si_no_existe(self, gasto: Gasto, hoja: str = Hoja.MES_ACTUAL) -> str | None:
        """[MEJORA 2] Verificación de duplicado + inserción ATÓMICAS entre chats.
        Devuelve el ID insertado, o None si ya había una boleta de ese servicio en el mes."""
        with self._lock_escritura:
            if self.buscar_boleta_del_mes(gasto.propiedad, gasto.servicio, gasto.vencimiento, hoja):
                return None
            # [TARJETA 1C] Las boletas de meses ya limpiados viven solo en el histórico: si
            # llega una de un mes pasado, también se busca ahí. Las del mes actual o futuras
            # nunca se limpian, así que no gastan esa lectura extra.
            if (
                hoja == Hoja.MES_ACTUAL
                and _clave_mes(gasto.vencimiento) < _clave_mes(None)
                and self.buscar_boleta_del_mes(
                    gasto.propiedad, gasto.servicio, gasto.vencimiento, Hoja.HISTORICO
                )
            ):
                return None
            return self.insert_gasto(gasto, hoja)

    # ---------- Lectura ----------
    def _leer_filas_numeradas(self, hoja: str) -> list[tuple[int, list[str | int | float]]]:
        """[PARCHE 4] Filas de datos como (n° de fila en Sheets, valores), completadas
        hasta el ancho de COLUMNAS_GASTO. Mucho más liviano que get_all_records().

        Solo se salta la fila 1 si de verdad es el encabezado, y se omiten las filas
        vacías intermedias. Montos sin formato y fechas como texto."""
        ancho = len(COLUMNAS_GASTO)
        # La pestaña se obtiene afuera: _get_worksheet ya reintenta por su cuenta, y anidar
        # dos decoradores multiplicaría los intentos (4 x 4) ante una caída prolongada.
        ws = self._get_worksheet(hoja)

        @reintentar_red  # [MEJORA 1]
        def leer() -> list[list[str | int | float]]:
            return _medido("lecturas", ws.get_all_values)(
                value_render_option=ValueRenderOption.unformatted,
                date_time_render_option=DateTimeOption.formatted_string,
            )

        filas: list[tuple[int, list[str | int | float]]] = []
        for n, fila in enumerate(leer(), start=1):
            if n == 1 and fila and str(fila[0]).strip() == COLUMNAS_GASTO[0]:
                continue  # Encabezado
            if not any(str(celda).strip() for celda in fila):
                continue  # Fila vacía intermedia
            filas.append((n, fila + [""] * (ancho - len(fila))))
        return filas

    def _leer_filas_gasto(self, hoja: str) -> list[list[str | int | float]]:
        """Igual que _leer_filas_numeradas pero sin el número de fila."""
        return [fila for _, fila in self._leer_filas_numeradas(hoja)]

    def buscar_boleta_del_mes(
        self,
        propiedad: str,
        servicio: str,
        mes: date | str | None = None,
        hoja: str = Hoja.MES_ACTUAL,
        excluir_id: str | None = None,
    ) -> dict | None:
        """Devuelve la fila existente para Propiedad+Servicio en el mes, o None.

        El período se toma del Vencimiento; si está vacío, de Fecha_Carga.
        `mes` acepta un date o 'YYYY-MM' (por defecto, el mes actual).
        `excluir_id`: [TARJETA 2] al corregir un gasto, no compararlo consigo mismo.
        """
        objetivo = _clave_mes(mes)
        prop, serv = _normalizar(propiedad), _normalizar(servicio)

        for fila in self._leer_filas_gasto(hoja):
            if excluir_id and str(fila[COL_ID]).strip() == excluir_id:
                continue
            periodo = str(fila[COL_VENCIMIENTO] or fila[COL_FECHA_CARGA] or "")[:7]
            if (
                periodo == objetivo
                and _normalizar(fila[COL_PROPIEDAD]) == prop
                and _normalizar(fila[COL_SERVICIO]) == serv
            ):
                return dict(zip(COLUMNAS_GASTO, fila))  # Mismo formato que antes
        return None

    def existe_boleta(self, propiedad: str, servicio: str, mes: date | str | None = None) -> bool:
        return self.buscar_boleta_del_mes(propiedad, servicio, mes) is not None

    def consultar_pendientes(
        self, propiedad: str | None = None, hoja: str = Hoja.MES_ACTUAL
    ) -> list[dict]:
        """Gastos no pagados, opcionalmente filtrados por propiedad."""
        prop = _normalizar(propiedad) if propiedad else None
        hoy = datetime.now(TZ).date().isoformat()
        pendientes: list[dict] = []
        for fila in self._leer_filas_gasto(hoja):
            if fila[COL_ESTADO] not in ESTADOS_POR_PAGAR:
                continue  # Pagado, o fila basura sin estado válido
            if prop and _normalizar(fila[COL_PROPIEDAD]) != prop:
                continue
            venc = str(fila[COL_VENCIMIENTO])
            pendientes.append(
                {
                    "id": fila[COL_ID],
                    "propiedad": fila[COL_PROPIEDAD],
                    "servicio": fila[COL_SERVICIO],
                    "monto": fila[COL_MONTO],
                    "vencimiento": venc,
                    "vencido": bool(venc) and venc < hoy,
                }
            )
        return pendientes

    @reintentar_red
    def obtener_vencimientos_proximos(
        self, dias_aviso: int = 3, hoja: str = Hoja.MES_ACTUAL
    ) -> list[dict]:
        """Gastos en estado Pendiente que vencen hoy, ya vencieron o vencen en los próximos
        `dias_aviso` días. Ordenados del más atrasado al más lejano.

        Cada elemento: id, propiedad, servicio, monto, vencimiento (AAAA-MM-DD),
        dias_restantes (negativo = días de atraso) y vencido. Solo lee: no toma el lock."""
        hoy = datetime.now(TZ).date()
        limite = hoy + timedelta(days=dias_aviso)
        resultado: list[tuple[date, dict]] = []

        for fila in self._leer_filas_gasto(hoja):  # Misma lectura optimizada de siempre
            if fila[COL_ESTADO] not in ESTADOS_POR_PAGAR:
                continue
            fecha = _parsear_vencimiento(fila[COL_VENCIMIENTO])
            if fecha is None or fecha > limite:
                continue  # Sin vencimiento legible o todavía lejos
            resultado.append(
                (
                    fecha,
                    {
                        "id": fila[COL_ID],
                        "propiedad": fila[COL_PROPIEDAD],
                        "servicio": fila[COL_SERVICIO],
                        "monto": fila[COL_MONTO],
                        "vencimiento": fecha.isoformat(),
                        "dias_restantes": (fecha - hoy).days,
                        "vencido": fecha < hoy,
                    },
                )
            )
        resultado.sort(key=lambda par: par[0])
        return [gasto for _, gasto in resultado]

    # ---------- [TAREA 3] Pendientes sin fecha de vencimiento ----------
    @reintentar_red
    def obtener_pendientes_sin_vencimiento(self, hoja: str = Hoja.MES_ACTUAL) -> list[dict]:
        """Gastos por pagar SIN fecha de vencimiento legible. El aviso diario no los puede
        incluir (no se sabe cuándo vencen) y quedarían olvidados: se recuerdan aparte.

        Cada elemento: id, propiedad, servicio, monto y dias_cargado (días desde Fecha_Carga,
        None si no se entiende). Ordenados del más viejo al más nuevo. Solo lee: sin lock."""
        hoy = datetime.now(TZ).date()
        resultado: list[tuple[date, dict]] = []

        for fila in self._leer_filas_gasto(hoja):
            if fila[COL_ESTADO] not in ESTADOS_POR_PAGAR:
                continue
            if _parsear_vencimiento(fila[COL_VENCIMIENTO]) is not None:
                continue  # Tiene fecha: lo cubre el aviso diario
            partes = str(fila[COL_FECHA_CARGA] or "").split()
            cargado = _parsear_fecha_celda(partes[0]) if partes else None
            resultado.append(
                (
                    cargado or hoy,
                    {
                        "id": fila[COL_ID],
                        "propiedad": fila[COL_PROPIEDAD],
                        "servicio": fila[COL_SERVICIO],
                        "monto": fila[COL_MONTO],
                        "dias_cargado": (hoy - cargado).days if cargado else None,
                    },
                )
            )
        resultado.sort(key=lambda par: par[0])
        return [gasto for _, gasto in resultado]

    # ---------- [TARJETA 1A] Resumen mensual (solo lectura) ----------
    def obtener_resumen_mes(
        self, mes: date | str | None = None, hoja: str = Hoja.MES_ACTUAL
    ) -> ResumenMes:
        """Totales pagados por propiedad en el período y lo que falta pagar
        (del período y atrasado de meses anteriores). Solo lee: no toma el lock."""
        objetivo = _clave_mes(mes)
        hoy = datetime.now(TZ).date()
        totales: dict[str, float] = {}
        nombres: dict[str, str] = {}  # 'casa centro' -> 'casa centro' (primera forma vista)
        cantidad_pagados = ilegibles = 0
        pendientes: list[dict] = []

        for fila in self._leer_filas_gasto(hoja):  # Una sola lectura de la hoja
            estado = str(fila[COL_ESTADO]).strip()
            periodo = _periodo_de_fila(fila)
            monto = _a_monto(fila[COL_MONTO])

            if estado == EstadoPago.PAGADO.value:
                if periodo != objetivo:
                    continue
                cantidad_pagados += 1
                if monto is None:
                    ilegibles += 1
                    continue
                nombre = str(fila[COL_PROPIEDAD]).strip() or "Sin propiedad"
                clave = _normalizar(nombre)
                nombres.setdefault(clave, nombre)
                totales[clave] = totales.get(clave, 0.0) + monto
            elif estado in ESTADOS_POR_PAGAR:
                if periodo > objetivo:
                    continue  # Boleta de un mes posterior: no corresponde a este resumen
                if monto is None:
                    ilegibles += 1
                vencimiento = _parsear_vencimiento(fila[COL_VENCIMIENTO])
                pendientes.append(
                    {
                        "id": fila[COL_ID],
                        "propiedad": fila[COL_PROPIEDAD],
                        "servicio": fila[COL_SERVICIO],
                        "monto": monto,
                        "vencimiento": vencimiento,
                        "periodo": periodo,
                        "vencido": vencimiento is not None and vencimiento < hoy,
                    }
                )

        pendientes.sort(key=lambda p: p["vencimiento"] or date.max)
        return ResumenMes(
            periodo=objetivo,
            totales_pagados={nombres[c]: total for c, total in totales.items()},
            cantidad_pagados=cantidad_pagados,
            pendientes=pendientes,
            montos_ilegibles=ilegibles,
        )

    # ---------- [TARJETA 1B] Cierre de mes sin borrado ----------
    def cerrar_mes(self, mes: date | str | None = None) -> ResultadoCierre:
        """Copia a Registro_Historico lo pagado hasta `mes` inclusive. NO borra nada.

        Idempotente: compara por ID_Transaccion con lo que ya está en el histórico, así que
        repetir el cierre (o un reintento por corte de red) nunca duplica filas.
        Las filas sin ID (cargadas a mano) se informan y no se copian."""
        objetivo = _clave_mes(mes)
        ancho = len(COLUMNAS_GASTO)
        historico = self._get_worksheet(Hoja.HISTORICO)

        @reintentar_red
        def ids_archivados() -> set[str]:
            return {str(v).strip() for v in historico.col_values(COL_ID + 1)}

        with self._lock_escritura:  # Dos cierres simultáneos no pueden copiar lo mismo
            candidatas: dict[str, list] = {}  # ID -> fila (sin repetidos, en orden)
            sin_id = 0
            for fila in self._leer_filas_gasto(Hoja.MES_ACTUAL):
                if str(fila[COL_ESTADO]).strip() != EstadoPago.PAGADO.value:
                    continue
                periodo = _periodo_de_fila(fila)
                if not periodo or periodo > objetivo:
                    continue
                id_transaccion = str(fila[COL_ID]).strip()
                if not id_transaccion:
                    sin_id += 1
                    continue
                candidatas.setdefault(id_transaccion, fila)

            ya_estaban = ids_archivados() if candidatas else set()
            nuevas = [i for i in candidatas if i not in ya_estaban]
            fecha_cierre = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
            primer_intento = True

            @reintentar_red
            def copiar() -> None:
                nonlocal primer_intento
                faltantes = nuevas
                # Si el intento anterior se cortó DESPUÉS de que Google guardó las filas,
                # se vuelve a mirar el histórico para no copiarlas otra vez.
                if not primer_intento:
                    presentes = {str(v).strip() for v in historico.col_values(COL_ID + 1)}
                    faltantes = [i for i in nuevas if i not in presentes]
                primer_intento = False
                if not faltantes:
                    return
                historico.append_rows(
                    [[*candidatas[i][:ancho], fecha_cierre] for i in faltantes],
                    value_input_option=ValueInputOption.raw,  # Fechas siguen siendo texto
                    table_range="A1",
                )

            if nuevas:
                copiar()

        total = sum(_a_monto(candidatas[i][COL_MONTO]) or 0.0 for i in nuevas)
        logger.info(
            "Cierre hasta %s: %s copiadas, %s ya archivadas, %s sin ID.",
            objetivo, len(nuevas), len(candidatas) - len(nuevas), sin_id,
        )
        return ResultadoCierre(
            periodo=objetivo,
            copiados=len(nuevas),
            total_copiado=total,
            ya_archivados=len(candidatas) - len(nuevas),
            sin_id=sin_id,
        )

    # ---------- [TARJETA 1C] Limpieza de la hoja actual ----------
    def limpiar_archivados(self, mes: date | str | None = None) -> ResultadoLimpieza:
        """Borra de Gastos_Mes_Actual las filas PAGADAS hasta `mes` inclusive que ya están
        en Registro_Historico con los mismos datos. Solo meses anteriores al actual.

        Garantías:
        - Nunca borra algo que no esté archivado tal cual (ni pendientes, ni filas sin ID,
          ni filas editadas después del cierre).
        - Un único batch_update: Google aplica todos los borrados o ninguno.
        - Reintento seguro: cada intento vuelve a calcular qué borrar a partir de los datos
          (no de números de fila viejos), así que un reintento tras una respuesta perdida
          no borra filas equivocadas."""
        objetivo = _clave_mes(mes)
        if objetivo >= _clave_mes(None):
            # El mes en curso sigue recibiendo pagos y lo usan buscar_pagado_reciente y la
            # detección de duplicados: limpiarlo haría perder esas validaciones.
            raise ValueError(f"Solo se pueden limpiar meses anteriores al actual ({objetivo}).")

        hoja = self._get_worksheet(Hoja.MES_ACTUAL)
        self._get_worksheet(Hoja.HISTORICO)  # Falla temprano y claro si no existe

        with self._lock_escritura:
            archivadas: dict[str, list] = {}
            for fila in self._leer_filas_gasto(Hoja.HISTORICO):
                archivadas.setdefault(str(fila[COL_ID]).strip(), fila)

            def calcular() -> tuple[list[int], float, int, int, int, int]:
                """(filas a borrar, total, sin archivar, modificadas, sin ID, última fila)."""
                borrar: list[int] = []
                total = 0.0
                sin_archivar = modificadas = sin_id = ultima = 0
                for n, fila in self._leer_filas_numeradas(Hoja.MES_ACTUAL):
                    ultima = n
                    if n == 1 or str(fila[COL_ESTADO]).strip() != EstadoPago.PAGADO.value:
                        continue
                    periodo = _periodo_de_fila(fila)
                    if not periodo or periodo > objetivo:
                        continue
                    id_transaccion = str(fila[COL_ID]).strip()
                    copia = archivadas.get(id_transaccion) if id_transaccion else None
                    if not id_transaccion:
                        sin_id += 1
                    elif copia is None:
                        sin_archivar += 1
                    elif not _misma_fila(fila, copia):
                        modificadas += 1
                    else:
                        borrar.append(n)
                        total += _a_monto(fila[COL_MONTO]) or 0.0
                return borrar, total, sin_archivar, modificadas, sin_id, ultima

            plan, total, sin_archivar, modificadas, sin_id, _ = calcular()
            primer_intento = True

            @reintentar_red
            def borrar() -> None:
                nonlocal primer_intento
                filas, ultima = plan, 0
                if not primer_intento:  # El intento anterior pudo haberse aplicado
                    filas, *_, ultima = calcular()
                primer_intento = False
                if not filas:
                    return
                self._asegurar_fila_libre(hoja, len(filas), ultima)
                self.connect().batch_update(
                    {
                        "requests": [
                            {
                                "deleteDimension": {
                                    "range": {
                                        "sheetId": hoja.id,
                                        "dimension": "ROWS",
                                        "startIndex": inicio,
                                        "endIndex": fin,
                                    }
                                }
                            }
                            for inicio, fin in _rangos_descendentes(filas)
                        ]
                    }
                )

            if plan:
                borrar()

        logger.info(
            "Limpieza hasta %s: %s borradas, %s sin archivar, %s modificadas, %s sin ID.",
            objetivo, len(plan), sin_archivar, modificadas, sin_id,
        )
        return ResultadoLimpieza(
            periodo=objetivo,
            borradas=len(plan),
            total_borrado=total,
            sin_archivar=sin_archivar,
            modificadas=modificadas,
            sin_id=sin_id,
        )

    def _asegurar_fila_libre(self, hoja: gspread.Worksheet, a_borrar: int, ultima: int) -> None:
        """Sheets rechaza borrar TODAS las filas no congeladas. Si el borrado dejaría la
        grilla solo con el encabezado, se agrega una fila vacía al final antes."""
        filas_grilla = max(hoja.row_count, ultima)
        try:
            metadatos = self.connect().fetch_sheet_metadata()
            for propiedades in (s["properties"] for s in metadatos.get("sheets", [])):
                if propiedades.get("sheetId") == hoja.id:
                    filas_grilla = propiedades["gridProperties"]["rowCount"]
                    break
        except Exception:  # noqa: BLE001 - se usa el valor en caché, que es conservador
            logger.warning("No pude leer el tamaño de la hoja; uso el valor en caché.")
        if filas_grilla - a_borrar <= 1:  # 1 = la fila congelada del encabezado
            hoja.add_rows(1)

    def buscar_pagado_reciente(
        self,
        id_transaccion: str | None = None,
        propiedad: str | None = None,
        servicio: str | None = None,
        hoja: str = Hoja.MES_ACTUAL,
    ) -> dict | None:
        """Gasto YA pagado que coincide: por ID (cualquier fecha) o por servicio
        (+ propiedad si se conoce) cargado o con vencimiento en el mes actual.
        Sirve para no registrar dos veces el mismo pago. None si no hay."""
        mes = _clave_mes(None)
        prop = _normalizar(propiedad) if propiedad else None
        serv = _normalizar(servicio) if servicio else None
        for fila in reversed(self._leer_filas_gasto(hoja)):  # El más reciente primero
            if fila[COL_ESTADO] != EstadoPago.PAGADO.value:
                continue
            if id_transaccion:
                coincide = fila[COL_ID] == id_transaccion
            else:
                coincide = (
                    _normalizar(fila[COL_SERVICIO]) == serv
                    and (prop is None or _normalizar(fila[COL_PROPIEDAD]) == prop)
                    and mes in (str(fila[COL_VENCIMIENTO])[:7], str(fila[COL_FECHA_CARGA])[:7])
                )
            if coincide:
                return dict(zip(COLUMNAS_GASTO, fila))
        return None

    def marcar_pagado(
        self,
        id_transaccion: str | None = None,
        propiedad: str | None = None,
        servicio: str | None = None,
        url_comprobante: str = "",
        hoja: str = Hoja.MES_ACTUAL,
        monto: float | None = None,
    ) -> dict | None:
        """Marca como Pagado un pendiente. None si no hay ninguno que coincida.

        Busca por ID, o por servicio (+ propiedad si se conoce). Sin propiedad:
        si el servicio está pendiente en UNA sola propiedad, marca ese; si está en
        varias, lanza PagoAmbiguoError (no se escribe nada y hay que preguntar).

        Si se informa `monto` (> 0), solo se marcan pendientes por ese monto. Si hay
        pendientes del servicio pero ninguno coincide, lanza MontoDistintoError sin
        escribir nada (puede ser otro pago, o la boleta se pagó por otro importe)."""
        if not id_transaccion and not servicio:
            raise ValueError("Se necesita el ID o el servicio.")
        ws = self._get_worksheet(hoja)
        prop = _normalizar(propiedad) if propiedad else None
        serv = _normalizar(servicio) if servicio else None

        # [MEJORA 2] Bajo el lock: dos comprobantes simultáneos no marcan la misma fila.
        with self._lock_escritura:
            candidatos: list[tuple[int, list]] = []
            for n, fila in self._leer_filas_numeradas(hoja):
                if fila[COL_ESTADO] not in ESTADOS_POR_PAGAR:
                    continue
                if id_transaccion:
                    coincide = fila[COL_ID] == id_transaccion
                else:
                    coincide = _normalizar(fila[COL_SERVICIO]) == serv and (
                        prop is None or _normalizar(fila[COL_PROPIEDAD]) == prop
                    )
                if coincide:
                    candidatos.append((n, fila))

            if not candidatos:
                return None
            if monto is not None and monto > 0:
                mismo_monto = [
                    (n, f) for n, f in candidatos
                    if (valor := _a_monto(f[COL_MONTO])) is not None
                    and abs(valor - monto) <= TOLERANCIA_MONTO
                ]
                if not mismo_monto:
                    raise MontoDistintoError(
                        monto, [dict(zip(COLUMNAS_GASTO, f)) for _, f in candidatos]
                    )
                # El monto también resuelve la ambigüedad entre propiedades si coincide uno solo.
                candidatos = mismo_monto
            propiedades = {_normalizar(f[COL_PROPIEDAD]) for _, f in candidatos}
            if not id_transaccion and prop is None and len(propiedades) > 1:
                raise PagoAmbiguoError([dict(zip(COLUMNAS_GASTO, f)) for _, f in candidatos])

            # El más antiguo primero: si hay dos meses del mismo servicio, se paga el viejo.
            n, fila = min(
                candidatos,
                key=lambda c: _parsear_vencimiento(c[1][COL_VENCIMIENTO]) or date.max,
            )
            # Escribir los mismos valores es idempotente: se puede reintentar sin riesgo.
            reintentar_red(_medido("escrituras", ws.update))(
                range_name=f"G{n}:H{n}",
                values=[[EstadoPago.PAGADO.value, url_comprobante or fila[COL_URL]]],
                value_input_option=ValueInputOption.raw,
            )
            logger.info("Gasto %s marcado como pagado (fila %s)", fila[COL_ID], n)
            return dict(zip(COLUMNAS_GASTO, fila)) | {"Estado": EstadoPago.PAGADO.value}

    # ---------- [TARJETA 2] Búsqueda, corrección y borrado por ID ----------
    def buscar_gastos(
        self,
        servicio: str | None = None,
        propiedad: str | None = None,
        mes: str | None = None,
        estado: str | None = None,
    ) -> list[dict]:
        """Gastos de Gastos_Mes_Actual (pendientes y pagados) que coinciden, del más
        reciente al más viejo. Sirve para recuperar el ID cuando la IA ya no lo tiene.
        - servicio: coincidencia parcial ("agua" encuentra "Agua - Cuota 1").
        - mes: 'YYYY-MM' (por Vencimiento o, si no tiene, por Fecha_Carga).
        - estado: "Pendiente" incluye también los Vencidos.
        Las filas sin ID (carga manual) no aparecen: no se pueden corregir desde el chat.
        Solo lee: no toma el lock."""
        serv = _normalizar(servicio) if servicio else None
        prop = _normalizar(propiedad) if propiedad else None
        objetivo = _clave_mes(mes) if mes else None
        estados = (
            ESTADOS_POR_PAGAR if estado in ESTADOS_POR_PAGAR else {estado} if estado else None
        )
        resultado: list[dict] = []
        for fila in reversed(self._leer_filas_gasto(Hoja.MES_ACTUAL)):
            id_transaccion = str(fila[COL_ID]).strip()
            if not id_transaccion:
                continue
            if serv and serv not in _normalizar(fila[COL_SERVICIO]):
                continue
            if prop and _normalizar(fila[COL_PROPIEDAD]) != prop:
                continue
            if objetivo and _periodo_de_fila(fila) != objetivo:
                continue
            if estados and str(fila[COL_ESTADO]).strip() not in estados:
                continue
            resultado.append(
                {
                    "id": id_transaccion,
                    "propiedad": str(fila[COL_PROPIEDAD]),
                    "servicio": str(fila[COL_SERVICIO]),
                    "monto": _a_monto(fila[COL_MONTO]),
                    "vencimiento": _parsear_fecha_celda(fila[COL_VENCIMIENTO]),
                    "estado": str(fila[COL_ESTADO]),
                }
            )
        return resultado

    def obtener_gasto_editable(self, id_transaccion: str) -> dict:
        """Fila del gasto si se puede corregir o borrar; si no, GastoNoEditableError.
        Solo lee (la validación definitiva se repite bajo el lock al escribir)."""
        _, fila = self._ubicar_editable(id_transaccion)
        return dict(zip(COLUMNAS_GASTO, fila))

    def modificar_gasto(
        self,
        id_transaccion: str,
        cambios: dict[str, object],
        es_de_boleta: Callable[[str], bool] | None = None,
    ) -> tuple[dict, dict]:
        """Corrige campos de un gasto de Gastos_Mes_Actual. Devuelve (antes, después).

        - cambios: {campo: valor} con campos de CAMPOS_MODIFICABLES. Tipos: monto float > 0,
          vencimiento date, estado EstadoPago (Pendiente o Pagado), propiedad/servicio texto.
        - es_de_boleta: si se pasa y el servicio resultante es de boleta, y cambió la
          combinación propiedad + servicio + mes, se verifica que no quede duplicada
          (GastoDuplicadoError, sin escribir nada).
        - Solo se escriben las celdas que cambian, en un único pedido. El reintento vuelve a
          ubicar la fila por ID: nunca usa un número de fila viejo."""
        valores = self._valores_a_escribir(cambios)
        id_transaccion = str(id_transaccion or "").strip()
        hoja = self._get_worksheet(Hoja.MES_ACTUAL)
        self._get_worksheet(Hoja.HISTORICO)  # Falla temprano y claro si no existe

        with self._lock_escritura:
            n, fila = self._ubicar_editable(id_transaccion)
            nueva = list(fila)
            for columna, valor in valores.items():
                nueva[columna] = valor
            antes, despues = dict(zip(COLUMNAS_GASTO, fila)), dict(zip(COLUMNAS_GASTO, nueva))
            a_escribir = {
                c: v for c, v in valores.items() if not _mismo_valor(c, fila[c], v)
            }
            if not a_escribir:
                return antes, despues
            if es_de_boleta is not None and es_de_boleta(str(nueva[COL_SERVICIO])):
                self._verificar_duplicado(id_transaccion, fila, nueva)

            primer_intento = True

            @reintentar_red
            def escribir() -> None:
                nonlocal primer_intento
                numero = n
                if not primer_intento:  # Otra fila pudo haberse movido: se vuelve a buscar
                    numero, _ = self._ubicar_editable(id_transaccion)
                primer_intento = False
                # Escribir los mismos valores es idempotente: seguro de reintentar.
                _medido("escrituras", hoja.batch_update)(
                    [
                        {"range": rowcol_to_a1(numero, columna + 1), "values": [[valor]]}
                        for columna, valor in sorted(a_escribir.items())
                    ],
                    value_input_option=ValueInputOption.raw,
                )

            escribir()

        logger.info(
            "Gasto %s corregido: %s",
            id_transaccion,
            {COLUMNAS_GASTO[c]: (fila[c], v) for c, v in a_escribir.items()},
        )
        return antes, despues

    def borrar_gasto(self, id_transaccion: str) -> dict:
        """Borra la fila del gasto en Gastos_Mes_Actual y la devuelve. Nunca toca el histórico.

        Bajo el lock: ubica la fila por ID justo antes de borrar. Si un reintento ya no la
        encuentra, el intento anterior la había borrado (respuesta perdida): no borra otra."""
        id_transaccion = str(id_transaccion or "").strip()
        hoja = self._get_worksheet(Hoja.MES_ACTUAL)
        self._get_worksheet(Hoja.HISTORICO)

        with self._lock_escritura:
            n, fila = self._ubicar_editable(id_transaccion)
            primer_intento = True

            @reintentar_red
            def borrar() -> None:
                nonlocal primer_intento
                numero = n
                if not primer_intento:
                    try:
                        numero, _ = self._ubicar_editable(id_transaccion)
                    except GastoNoEditableError as exc:
                        if exc.motivo == "no_existe":
                            return  # Ya se había borrado
                        raise
                primer_intento = False
                self._asegurar_fila_libre(hoja, 1, numero)
                self.connect().batch_update(
                    {
                        "requests": [
                            {
                                "deleteDimension": {
                                    "range": {
                                        "sheetId": hoja.id,
                                        "dimension": "ROWS",
                                        "startIndex": numero - 1,
                                        "endIndex": numero,
                                    }
                                }
                            }
                        ]
                    }
                )

            borrar()

        borrado = dict(zip(COLUMNAS_GASTO, fila))
        # La fila completa queda en el log por si hubiera que recuperarla a mano.
        logger.info("Gasto %s borrado (fila %s): %s", id_transaccion, n, borrado)
        return borrado

    def _ubicar_editable(self, id_transaccion: str) -> tuple[int, list]:
        """(n° de fila, valores) del gasto en Gastos_Mes_Actual, o GastoNoEditableError.
        Si el ID ya está en el histórico se rechaza aunque siga en la hoja del mes
        (cerrado pero no limpiado): cambiarlo dejaría el histórico desactualizado."""
        id_transaccion = str(id_transaccion or "").strip()
        if not id_transaccion:
            raise GastoNoEditableError("no_existe", id_transaccion)
        coincidencias = [
            (n, fila)
            for n, fila in self._leer_filas_numeradas(Hoja.MES_ACTUAL)
            if str(fila[COL_ID]).strip() == id_transaccion
        ]
        if len(coincidencias) > 1:
            raise GastoNoEditableError("id_repetido", id_transaccion)
        if id_transaccion in self._ids_archivados():
            raise GastoNoEditableError("mes_cerrado", id_transaccion)
        if not coincidencias:
            raise GastoNoEditableError("no_existe", id_transaccion)
        return coincidencias[0]

    def _ids_archivados(self) -> set[str]:
        """IDs presentes en Registro_Historico (lee solo la columna A)."""
        historico = self._get_worksheet(Hoja.HISTORICO)
        return {
            str(v).strip()
            for v in reintentar_red(_medido("lecturas", historico.col_values))(COL_ID + 1)
        }

    def _verificar_duplicado(self, id_transaccion: str, fila: list, nueva: list) -> None:
        """GastoDuplicadoError si la corrección choca con otra boleta del mismo mes.
        Solo se controla si cambió propiedad, servicio o mes: corregir el monto de una
        fila nunca falla por un duplicado que ya existía antes."""

        def clave(valores: list) -> tuple[str, str, str]:
            return (
                _normalizar(valores[COL_PROPIEDAD]),
                _normalizar(valores[COL_SERVICIO]),
                _periodo_de_fila(valores),
            )

        periodo = _periodo_de_fila(nueva)
        if not periodo or clave(nueva) == clave(fila):
            return
        propiedad, servicio = str(nueva[COL_PROPIEDAD]), str(nueva[COL_SERVICIO])
        existente = self.buscar_boleta_del_mes(
            propiedad, servicio, periodo, excluir_id=id_transaccion
        )
        if existente is None and periodo < _clave_mes(None):  # Igual que insertar_si_no_existe
            existente = self.buscar_boleta_del_mes(
                propiedad, servicio, periodo, Hoja.HISTORICO, excluir_id=id_transaccion
            )
        if existente is not None:
            raise GastoDuplicadoError(existente)

    @staticmethod
    def _valores_a_escribir(cambios: dict[str, object]) -> dict[int, str | float]:
        """Valida tipo y valor de cada cambio y lo convierte a lo que va en la celda.
        ValueError ante campos no permitidos o valores inválidos."""
        if not cambios:
            raise ValueError("No hay cambios para aplicar.")
        valores: dict[int, str | float] = {}
        for campo, valor in cambios.items():
            if campo not in CAMPOS_MODIFICABLES:
                raise ValueError(f"El campo '{campo}' no se puede modificar.")
            if campo == "monto":
                if (
                    isinstance(valor, bool)
                    or not isinstance(valor, (int, float))
                    or not math.isfinite(valor)
                    or valor <= 0
                ):
                    raise ValueError(f"Monto inválido: {valor!r}")
                celda: str | float = float(valor)
            elif campo == "vencimiento":
                if type(valor) is not date:  # Un datetime (subclase de date) no vale
                    raise ValueError(f"Vencimiento inválido: {valor!r}")
                celda = valor.isoformat()  # Texto AAAA-MM-DD, como el resto de la hoja
            elif campo == "estado":
                try:
                    estado = EstadoPago(valor)
                except ValueError as exc:
                    raise ValueError(f"Estado inválido: {valor!r}") from exc
                if estado not in ESTADOS_CORREGIBLES:
                    raise ValueError(f"Estado no permitido: {estado.value}")
                celda = estado.value
            else:
                celda = str(valor).strip() if isinstance(valor, str) else ""
                if not celda:
                    raise ValueError(f"El campo '{campo}' no puede quedar vacío.")
            valores[CAMPOS_MODIFICABLES[campo]] = celda
        return valores

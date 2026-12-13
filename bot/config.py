"""Configuración global y diccionario de propiedades del Asistente Familiar de Pagos.

Las propiedades (direcciones y números de cliente) NO están en el código: son datos
privados. Se cargan, en este orden, desde:
  1. La variable de entorno PROPIEDADES_JSON (nube: Render).
  2. El archivo propiedades.json junto a este módulo (local, ignorado por git).
  3. propiedades.example.json: datos FICTICIOS para la demo del repositorio.
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

CARPETA = Path(__file__).resolve().parent
ARCHIVO_PROPIEDADES = CARPETA / "propiedades.json"
ARCHIVO_EJEMPLO = CARPETA / "propiedades.example.json"


@dataclass(frozen=True)
class Propiedad:
    """Una propiedad familiar con sus números de cliente por servicio.

    `activa=False`: la propiedad ya no se usa. Sus gastos viejos siguen en la planilla
    (historial), se pueden consultar y pagar, pero no se registran gastos nuevos."""

    nombre: str
    direccion: str
    cuentas: dict[str, str]
    alias: tuple[str, ...] = ()
    activa: bool = True


def _leer_propiedades() -> tuple[Propiedad, ...]:
    """Lee la lista de propiedades (ver docstring del módulo). Fail-fast si es inválida."""
    texto, origen = os.getenv("PROPIEDADES_JSON", "").strip(), "PROPIEDADES_JSON"
    if not texto:
        archivo = ARCHIVO_PROPIEDADES if ARCHIVO_PROPIEDADES.exists() else ARCHIVO_EJEMPLO
        if archivo is ARCHIVO_EJEMPLO:
            logger.warning(
                "No hay PROPIEDADES_JSON ni propiedades.json: se usan las propiedades "
                "FICTICIAS de %s (modo demo).", ARCHIVO_EJEMPLO.name,
            )
        texto, origen = archivo.read_text(encoding="utf-8"), archivo.name
    try:
        datos = json.loads(texto)
        propiedades = tuple(
            Propiedad(
                nombre=str(p["nombre"]).strip(),
                direccion=str(p.get("direccion", "")).strip(),
                cuentas={str(k): str(v) for k, v in p.get("cuentas", {}).items()},
                alias=tuple(str(a).strip().lower() for a in p.get("alias", [])),
                activa=bool(p.get("activa", True)),
            )
            for p in datos
        )
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RuntimeError(f"Propiedades inválidas en {origen}: {exc}") from exc

    nombres = [p.nombre for p in propiedades]
    if not any(p.activa for p in propiedades):
        raise RuntimeError(f"{origen} no tiene ninguna propiedad activa.")
    if len(set(nombres)) != len(nombres) or not all(nombres):
        raise RuntimeError(f"{origen}: los nombres de propiedad deben ser únicos y no vacíos.")
    return propiedades


PROPIEDADES: tuple[Propiedad, ...] = _leer_propiedades()

# Solo las activas se ofrecen como opción y se describen al modelo.
NOMBRES_PROPIEDADES: tuple[str, ...] = tuple(p.nombre for p in PROPIEDADES if p.activa)
PROPIEDADES_INACTIVAS: frozenset[str] = frozenset(
    p.nombre for p in PROPIEDADES if not p.activa
)
# Gastos generales (Farmacia, Gimnasio...) sin propiedad mencionada van a esta.
PROPIEDAD_POR_DEFECTO: str = os.getenv("PROPIEDAD_POR_DEFECTO", "").strip() or NOMBRES_PROPIEDADES[0]
if PROPIEDAD_POR_DEFECTO not in NOMBRES_PROPIEDADES:
    raise RuntimeError(
        f"PROPIEDAD_POR_DEFECTO={PROPIEDAD_POR_DEFECTO!r} no es una propiedad activa."
    )


def es_activa(nombre: str | None) -> bool:
    """False si la propiedad ya no se usa (no se registran gastos nuevos en ella)."""
    return nombre is not None and nombre not in PROPIEDADES_INACTIVAS


def _normalizar(texto: str) -> str:
    """Pasa a minúsculas y quita tildes y espacios repetidos."""
    sin_tildes = unicodedata.normalize("NFKD", texto or "")
    sin_tildes = "".join(c for c in sin_tildes if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", sin_tildes.lower()).strip()


def _solo_digitos(texto: str) -> str:
    return re.sub(r"\D", "", texto or "")


def resolver_propiedad(texto: str) -> str | None:
    """Devuelve el nombre canónico de la propiedad a partir de un nombre,
    una dirección o un número de cliente. None si no hay coincidencia."""
    normalizado = _normalizar(texto)
    if not normalizado:
        return None

    # 1) Número de cliente exacto (útil cuando Gemini lee la boleta).
    digitos = _solo_digitos(normalizado)
    if digitos:
        for propiedad in PROPIEDADES:
            if any(_solo_digitos(nro) == digitos for nro in propiedad.cuentas.values()):
                return propiedad.nombre

    # 2) Alias / nombre / dirección; el más largo primero para que un alias largo
    #    ("casa de campo") no se confunda con uno corto contenido en él ("casa").
    #    Incluye las propiedades inactivas: así un pedido sobre una propiedad que ya no
    #    se usa se reconoce (y se rechaza) en vez de caer en otra por un alias corto.
    candidatos = sorted(
        (
            (alias, propiedad.nombre)
            for propiedad in PROPIEDADES
            for alias in {
                _normalizar(a)
                for a in (*propiedad.alias, propiedad.nombre, propiedad.direccion)
            }
            if alias  # Un alias vacío coincidiría con cualquier texto
        ),
        key=lambda par: len(par[0]),
        reverse=True,
    )
    for alias, nombre in candidatos:
        if alias in normalizado:
            return nombre
    return None


def describir_propiedades() -> str:
    """Texto con el diccionario de propiedades para las instrucciones del LLM."""
    lineas = []
    for p in PROPIEDADES:
        if not p.activa:
            continue
        cuentas = ", ".join(f"{servicio} N° {nro}" for servicio, nro in p.cuentas.items())
        lineas.append(f'- "{p.nombre}": {p.direccion} ({cuentas})')
    if PROPIEDADES_INACTIVAS:
        inactivas = ", ".join(f'"{n}"' for n in sorted(PROPIEDADES_INACTIVAS))
        lineas.append(
            f"Ya no se usan (solo historial, NO registrar gastos nuevos): {inactivas}."
        )
    return "\n".join(lineas)


MODELO_POR_DEFECTO = "gemini-3.8-flash"
# Respaldos ante saturación (503) o modelo no disponible (404). Todos figuran en la
# lista de modelos de la API key; ai_service ajusta thinking_config según el modelo.
MODELOS_RESPALDO = ("gemini-3.6-flash", "gemini-3.5-flash-lite")


def _lista(texto: str) -> list[str]:
    return [item.strip() for item in (texto or "").split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    """Variables de entorno necesarias para el bot (listo para la nube)."""

    telegram_token: str
    gemini_api_key: str
    gemini_modelos: tuple[str, ...]  # Principal primero, luego respaldos
    chats_permitidos: frozenset[int]

    @classmethod
    def desde_entorno(cls) -> "Settings":
        faltantes = [v for v in ("TELEGRAM_TOKEN", "GEMINI_API_KEY") if not os.getenv(v)]
        if faltantes:
            raise RuntimeError(f"Faltan variables de entorno: {', '.join(faltantes)}")

        principal = os.getenv("GEMINI_MODEL", MODELO_POR_DEFECTO).strip()
        respaldos = _lista(os.getenv("GEMINI_FALLBACK_MODELS", ",".join(MODELOS_RESPALDO)))
        return cls(
            telegram_token=os.environ["TELEGRAM_TOKEN"],
            gemini_api_key=os.environ["GEMINI_API_KEY"],
            gemini_modelos=tuple(dict.fromkeys([principal, *respaldos])),  # sin repetidos
            chats_permitidos=_chats_permitidos(os.getenv("ALLOWED_CHAT_IDS", "")),
        )


def _chats_permitidos(texto: str) -> frozenset[int]:
    """[PARCHE 2] Lista de chats autorizados. Vacía o inválida -> RuntimeError (fail-fast):
    el bot nunca debe quedar abierto a cualquier usuario de Telegram."""
    try:
        chats = frozenset(int(c) for c in _lista(texto))
    except ValueError as exc:
        raise RuntimeError(
            f"ALLOWED_CHAT_IDS inválido ({texto!r}): deben ser IDs numéricos separados por coma."
        ) from exc
    if not chats:
        raise RuntimeError(
            "ALLOWED_CHAT_IDS está vacío: definí al menos un ID de chat autorizado en el .env."
        )
    return chats

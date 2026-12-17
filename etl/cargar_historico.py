import argparse
import csv
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
"""ETL del historial de pagos: CSV -> PostgreSQL (modelo en estrella)."""

import argparse
import csv
from pathlib import Path

CARPETA_ETL = Path(__file__).resolve().parent
CSV_POR_DEFECTO = CARPETA_ETL / "datos_ejemplo" / "historico_ficticio.csv"

@dataclass(frozen=True)
class GastoLimpio:
    """Un gasto ya validado, listo para cargar en la base."""

    id_transaccion: str
    propiedad: str
    servicio_base: str
    categoria: str
    nro_cuota: int | None
    monto: Decimal
    estado: str
    fecha_carga: datetime
    vencimiento: date | None
    fecha_cierre: datetime | None
    url_comprobante: str | None


@dataclass(frozen=True)
class FilaRechazada:
    """Una fila del CSV que no se pudo cargar, con el motivo."""

    numero_fila: int
    id_transaccion: str
    motivo: str

def extraer(ruta_csv: Path) -> list[dict[str, str]]:
    """Lee el CSV y devuelve una lista de filas (cada fila es un diccionario)."""
    with ruta_csv.open(encoding="utf-8-sig", newline="") as archivo:
        return list(csv.DictReader(archivo))

# Misma regla que _a_monto() del bot (bot/database.py), pero devuelve Decimal.
# Si la regla cambia en el bot, actualizarla también acá.
_PATRON_MILES = re.compile(r"^-?\d{1,3}(\.\d{3})+$")


def limpiar_monto(texto: str) -> Decimal | None:
    """Convierte el monto del CSV en un número exacto. None si no se entiende.

    Acepta: "45200", "45200.5", "45.200", "$ 45.200,50".
    """
    limpio = re.sub(r"[\s$]", "", texto or "")
    if not limpio:
        return None
    if "," in limpio:  # Formato argentino: 45.200,50
        limpio = limpio.replace(".", "").replace(",", ".")
    elif _PATRON_MILES.match(limpio):  # "45.200" = cuarenta y cinco mil doscientos
        limpio = limpio.replace(".", "")
    try:
        numero = Decimal(limpio)
    except InvalidOperation:
        return None
    return numero if numero.is_finite() else None

# Misma lista que SERVICIOS_DE_BOLETA del bot (bot/ai_service.py).
# Si la lista cambia en el bot, actualizarla también acá.
SERVICIOS_DE_BOLETA = frozenset(
    {"luz", "gas", "cable", "agua", "internet", "telefono", "municipal", "impuesto", "rentas"}
)
_PATRON_CUOTA = re.compile(r"^(.*?)\s*-\s*cuota\s*(\d+)$", re.IGNORECASE)


def normalizar_nombre(texto: str) -> str:
    """Quita espacios de más y pone mayúscula inicial en cada palabra."""
    return " ".join((texto or "").split()).title()


def _sin_tildes(texto: str) -> str:
    """Quita las tildes para comparar: "teléfono" -> "telefono"."""
    descompuesto = unicodedata.normalize("NFD", texto)
    return "".join(c for c in descompuesto if unicodedata.category(c) != "Mn")


def limpiar_servicio(texto: str) -> tuple[str, int | None, str] | None:
    """Separa el servicio base y la cuota, y asigna la categoría.

    "Municipal - Cuota 5" -> ("Municipal", 5, "Servicio")
    "pilates"             -> ("Pilates", None, "Gasto general")
    Devuelve None si no queda ningún nombre.
    """
    nombre = normalizar_nombre(texto)
    nro_cuota = None
    coincidencia = _PATRON_CUOTA.match(nombre)
    if coincidencia:
        nombre = coincidencia.group(1)
        nro_cuota = int(coincidencia.group(2))
    if not nombre:
        return None
    if _sin_tildes(nombre.lower()) in SERVICIOS_DE_BOLETA:
        categoria = "Servicio"
    else:
        categoria = "Gasto general"
    return nombre, nro_cuota, categoria

FORMATO_FECHA = "%Y-%m-%d"
FORMATO_FECHA_HORA = "%Y-%m-%d %H:%M"


def limpiar_fecha_hora(texto: str) -> datetime | None:
    """Convierte "AAAA-MM-DD HH:MM" en fecha con hora.

    Devuelve None si está vacío. Lanza ValueError si el formato es inválido.
    """
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        return datetime.strptime(texto, FORMATO_FECHA_HORA)
    except ValueError:
        raise ValueError(f"fecha y hora inválida: {texto!r}") from None


def limpiar_fecha(texto: str) -> date | None:
    """Convierte "AAAA-MM-DD" en fecha.

    Devuelve None si está vacío. Lanza ValueError si el formato es inválido.
    """
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        return datetime.strptime(texto, FORMATO_FECHA).date()
    except ValueError:
        raise ValueError(f"fecha inválida: {texto!r}") from None


def calcular_fecha_id(fecha: date) -> int:
    """Clave de dim_fecha: 2025-12-31 -> 20251231."""
    return fecha.year * 10000 + fecha.month * 100 + fecha.day 

PATRON_ID = re.compile(r"[0-9a-f]{10}")  # Mismo formato que los IDs del bot
ESTADOS_VALIDOS = ("Pendiente", "Pagado", "Vencido")
PRIMER_DIA_CALENDARIO = date(2020, 1, 1)  # Rango cargado en dim_fecha
ULTIMO_DIA_CALENDARIO = date(2030, 12, 31)
MONTO_MAXIMO = Decimal("9999999999.99")  # Límite de NUMERIC(12,2)


def _validar_en_calendario(fecha: date, nombre: str) -> None:
    """Lanza ValueError si la fecha no está en dim_fecha."""
    if not PRIMER_DIA_CALENDARIO <= fecha <= ULTIMO_DIA_CALENDARIO:
        raise ValueError(f"{nombre} fuera del calendario (2020-2030): {fecha}")


def transformar_fila(fila: dict[str, str]) -> GastoLimpio:
    """Limpia y valida una fila del CSV. Lanza ValueError con el motivo si no sirve."""
    id_transaccion = (fila.get("ID_Transaccion") or "").strip().lower()
    if not PATRON_ID.fullmatch(id_transaccion):
        raise ValueError(f"ID_Transaccion inválido: {id_transaccion!r}")

    fecha_carga = limpiar_fecha_hora(fila.get("Fecha_Carga", ""))
    if fecha_carga is None:
        raise ValueError("falta Fecha_Carga")
    _validar_en_calendario(fecha_carga.date(), "Fecha_Carga")

    propiedad = normalizar_nombre(fila.get("Propiedad", ""))
    if not propiedad:
        raise ValueError("falta Propiedad")

    servicio = limpiar_servicio(fila.get("Servicio/Gasto", ""))
    if servicio is None:
        raise ValueError("falta Servicio/Gasto")
    servicio_base, nro_cuota, categoria = servicio
    if nro_cuota == 0:
        raise ValueError("el número de cuota debe ser mayor a 0")

    monto = limpiar_monto(fila.get("Monto", ""))
    if monto is None:
        raise ValueError(f"monto ilegible: {fila.get('Monto')!r}")
    if monto <= 0:
        raise ValueError(f"el monto debe ser mayor a 0: {monto}")
    if monto > MONTO_MAXIMO:
        raise ValueError(f"monto demasiado grande: {monto}")

    estado = (fila.get("Estado") or "").strip().capitalize()
    if estado not in ESTADOS_VALIDOS:
        raise ValueError(f"Estado inválido: {fila.get('Estado')!r}")

    vencimiento = limpiar_fecha(fila.get("Vencimiento", ""))
    if vencimiento is not None:
        _validar_en_calendario(vencimiento, "Vencimiento")

    return GastoLimpio(
        id_transaccion=id_transaccion,
        propiedad=propiedad,
        servicio_base=servicio_base,
        categoria=categoria,
        nro_cuota=nro_cuota,
        monto=monto,
        estado=estado,
        fecha_carga=fecha_carga,
        vencimiento=vencimiento,
        fecha_cierre=limpiar_fecha_hora(fila.get("Fecha_Cierre", "")),
        url_comprobante=(fila.get("URL_Comprobante") or "").strip() or None,
    )


def transformar(
    filas: list[dict[str, str]],
) -> tuple[list[GastoLimpio], list[FilaRechazada]]:
    """Separa las filas en gastos limpios y filas rechazadas (con motivo)."""
    limpios: list[GastoLimpio] = []
    rechazadas: list[FilaRechazada] = []
    ids_vistos: set[str] = set()
    for numero_fila, fila in enumerate(filas, start=2):  # La fila 1 son los títulos
        id_original = fila.get("ID_Transaccion", "")
        try:
            gasto = transformar_fila(fila)
        except ValueError as error:
            rechazadas.append(FilaRechazada(numero_fila, id_original, str(error)))
            continue
        if gasto.id_transaccion in ids_vistos:
            rechazadas.append(
                FilaRechazada(numero_fila, id_original, "ID_Transaccion repetido en el CSV")
            )
            continue
        ids_vistos.add(gasto.id_transaccion)
        limpios.append(gasto)
    return limpios, rechazadas


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Carga el historial de pagos en PostgreSQL."
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=CSV_POR_DEFECTO,
        help="Ruta del CSV a cargar (por defecto, el ficticio).",
    )
    args = parser.parse_args()

    filas = extraer(args.csv)
    print(f"Leídas {len(filas)} filas de {args.csv.name}")

    limpios, rechazadas = transformar(filas)
    print(f"Limpias: {len(limpios)} | Rechazadas: {len(rechazadas)}")
    for rechazo in rechazadas:
        print(f"  Fila {rechazo.numero_fila} ({rechazo.id_transaccion}): {rechazo.motivo}")
    if limpios:
        print("Ejemplo limpio:", limpios[0])


if __name__ == "__main__":
    main()
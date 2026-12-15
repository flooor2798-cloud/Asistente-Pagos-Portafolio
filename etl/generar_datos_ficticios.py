"""Genera un CSV ficticio con el mismo formato que la pestaña `Registro_Historico`.

Sirve para probar el ETL y para el portfolio sin usar datos reales de la familia.
Usa solo la biblioteca estándar de Python y una semilla fija: cada vez que se
corre produce exactamente el mismo archivo (así los resultados son comparables).

Uso (desde la carpeta del portfolio):
    python etl/generar_datos_ficticios.py
    python etl/generar_datos_ficticios.py --desde 2023-12 --meses 36 --salida otra_ruta.csv
"""

from __future__ import annotations

import argparse
import csv
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

COLUMNAS = [
    "ID_Transaccion", "Fecha_Carga", "Propiedad", "Servicio/Gasto", "Monto",
    "Vencimiento", "Estado", "URL_Comprobante", "Fecha_Cierre",
]

SALIDA_POR_DEFECTO = Path(__file__).parent / "datos_ejemplo" / "historico_ficticio.csv"
INFLACION_MENSUAL = 0.025  # Ficticia: hace que se vea una tendencia en los análisis

# Meses de invierno y verano del hemisferio sur (para simular estacionalidad).
INVIERNO = {6, 7, 8}
VERANO = {12, 1, 2}


@dataclass(frozen=True)
class Gasto:
    """Un gasto que se repite: dónde, qué, monto base y cada cuántos meses."""

    propiedad: str
    servicio: str
    monto_base: float
    cada_meses: int = 1
    cuotas: int = 0  # >0: se carga como "Servicio - Cuota N"
    estacion: str = ""  # "gas" sube en invierno, "luz" sube en verano
    activo_hasta: str = ""  # "AAAA-MM": último mes con cargas (propiedad que dejó de usarse)


# Nombres genéricos del demo (los mismos de bot/propiedades.example.json).
GASTOS = [
    Gasto("Casa Centro", "Luz", 38000, estacion="luz"),
    Gasto("Casa Centro", "Gas", 21000, estacion="gas"),
    Gasto("Casa Centro", "Cable", 24000),
    Gasto("Casa Centro", "Internet", 27000),
    Gasto("Casa Centro", "Agua", 15000, cada_meses=2),
    Gasto("Casa Centro", "Municipal", 18000, cuotas=12),
    Gasto("Departamento Norte", "Luz", 22000, estacion="luz"),
    Gasto("Departamento Norte", "Gas", 14000, estacion="gas"),
    Gasto("Departamento Norte", "Agua", 11000, cada_meses=2),
    Gasto("Departamento Norte", "Rentas", 32000, cada_meses=2, cuotas=6),
    Gasto("Lote Sur", "Luz", 6500),
    Gasto("Lote Sur", "Municipal", 9000, cuotas=12),
    Gasto("Casa Vieja", "Luz", 12000, activo_hasta="2026-02"),
    Gasto("Casa Vieja", "Cable", 16000, activo_hasta="2026-02"),
    # Gastos generales: sin propiedad propia, se asignan a la casa principal.
    Gasto("Casa Centro", "Farmacia", 26000),
    Gasto("Casa Centro", "Gimnasio", 30000),
    Gasto("Casa Centro", "Pilates", 25000),
    Gasto("Casa Centro", "Celulares", 42000),
    Gasto("Casa Centro", "Seguro Auto", 55000),
]


def sumar_meses(mes: date, n: int) -> date:
    total = mes.year * 12 + (mes.month - 1) + n
    return date(total // 12, total % 12 + 1, 1)


def factor_estacional(estacion: str, mes: int) -> float:
    if estacion == "gas" and mes in INVIERNO:
        return 2.2
    if estacion == "luz" and mes in VERANO:
        return 1.6
    if estacion == "luz" and mes in INVIERNO:
        return 1.2
    return 1.0


def nuevo_id(rng: random.Random, usados: set[str]) -> str:
    """10 caracteres hexadecimales, únicos (igual que el bot)."""
    while True:
        valor = f"{rng.getrandbits(40):010x}"
        if valor not in usados:
            usados.add(valor)
            return valor


def ensuciar_monto(monto: float, rng: random.Random) -> str | float:
    """Casi siempre un número; a veces texto como en una carga manual de la planilla."""
    sorteo = rng.random()
    if sorteo < 0.05:
        return f"$ {monto:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")  # $ 45.200,50
    if sorteo < 0.08:
        return f"{round(monto):,}".replace(",", ".")  # 45.200
    return monto


def ensuciar_texto(texto: str, rng: random.Random) -> str:
    """A veces mayúsculas o espacios de más, para probar la normalización del ETL."""
    sorteo = rng.random()
    if sorteo < 0.04:
        return texto.upper()
    if sorteo < 0.08:
        return f" {texto.lower()}  "
    return texto


def generar_filas(desde: date, meses: int, rng: random.Random) -> list[dict[str, object]]:
    filas: list[dict[str, object]] = []
    usados: set[str] = set()
    ultimo_mes = sumar_meses(desde, meses - 1)

    for i in range(meses):
        mes = sumar_meses(desde, i)
        cierre = sumar_meses(mes, 1) + timedelta(days=rng.randint(0, 4))
        inflacion = (1 + INFLACION_MENSUAL) ** i

        for gasto in GASTOS:
            if i % gasto.cada_meses:
                continue
            if gasto.activo_hasta and mes.strftime("%Y-%m") > gasto.activo_hasta:
                continue

            servicio = gasto.servicio
            if gasto.cuotas:
                nro_cuota = (i // gasto.cada_meses) % gasto.cuotas + 1
                servicio = f"{servicio} - Cuota {nro_cuota}"

            ruido = rng.uniform(0.9, 1.1)
            monto = round(
                gasto.monto_base * inflacion * ruido * factor_estacional(gasto.estacion, mes.month),
                2,
            )

            carga = datetime(mes.year, mes.month, rng.randint(1, 20), rng.randint(8, 21), rng.randint(0, 59))
            es_boleta = gasto.servicio in {"Luz", "Gas", "Cable", "Internet", "Agua", "Municipal", "Rentas"}
            vencimiento = carga.date() + timedelta(days=rng.randint(5, 15)) if es_boleta else None
            if vencimiento and rng.random() < 0.07:
                vencimiento = None  # Boleta sin fecha: el ETL tiene que tolerarlo

            if mes < ultimo_mes:
                estado = "Pagado"
            else:  # El último mes queda con algo pendiente o vencido, como en la vida real
                estado = rng.choice(["Pagado", "Pagado", "Pendiente", "Vencido"])

            id_transaccion = nuevo_id(rng, usados)
            url = f"https://example.com/comprobantes/{id_transaccion}.pdf" if estado == "Pagado" and rng.random() < 0.6 else ""

            filas.append({
                "ID_Transaccion": id_transaccion,
                "Fecha_Carga": carga.strftime("%Y-%m-%d %H:%M"),
                "Propiedad": ensuciar_texto(gasto.propiedad, rng),
                "Servicio/Gasto": ensuciar_texto(servicio, rng),
                "Monto": ensuciar_monto(monto, rng),
                "Vencimiento": vencimiento.isoformat() if vencimiento else "",
                "Estado": estado,
                "URL_Comprobante": url,
                "Fecha_Cierre": f"{cierre.isoformat()} {rng.randint(9, 20):02d}:{rng.randint(0, 59):02d}",
            })

    filas.sort(key=lambda fila: str(fila["Fecha_Carga"]))
    return filas


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--desde", default="2023-12", help="Primer mes, AAAA-MM (por defecto 2023-12)")
    parser.add_argument("--meses", type=int, default=36, help="Cantidad de meses (por defecto 36)")
    parser.add_argument("--semilla", type=int, default=42, help="Semilla del azar (por defecto 42)")
    parser.add_argument("--salida", type=Path, default=SALIDA_POR_DEFECTO)
    args = parser.parse_args()

    desde = datetime.strptime(args.desde, "%Y-%m").date()
    filas = generar_filas(desde, args.meses, random.Random(args.semilla))

    args.salida.parent.mkdir(parents=True, exist_ok=True)
    with args.salida.open("w", newline="", encoding="utf-8") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=COLUMNAS)
        escritor.writeheader()
        escritor.writerows(filas)

    print(f"Listo: {len(filas)} filas en {args.salida}")


if __name__ == "__main__":
    main()
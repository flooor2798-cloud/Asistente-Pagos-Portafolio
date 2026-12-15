"""Prueba la conexión a PostgreSQL usando la DATABASE_URL de etl/.env.

Uso (desde la carpeta del portfolio, con el entorno virtual activado):
    python etl/probar_conexion.py
"""

import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv

RUTA_ENV = Path(__file__).parent / ".env"


def main() -> None:
    load_dotenv(RUTA_ENV)
    url = os.getenv("DATABASE_URL")
    if not url:
        sys.exit(f"Falta DATABASE_URL. Copiá etl/.env.example como {RUTA_ENV} y completala.")

    try:
        with psycopg.connect(url, connect_timeout=10) as conexion:
            usuario, base, version = conexion.execute(
                "SELECT current_user, current_database(), current_setting('server_version')"
            ).fetchone()
    except psycopg.OperationalError as error:
        # El mensaje de psycopg no incluye la contraseña.
        sys.exit(f"No se pudo conectar:\n{error}")

    print(f"Conectada a '{base}' como '{usuario}' (PostgreSQL {version}).")


if __name__ == "__main__":
    main()
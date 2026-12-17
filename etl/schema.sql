-- =====================================================================
-- Modelo en estrella: historial de pagos (Asistente Familiar de Pagos)
-- Ejecutar con el usuario etl_pagos sobre la base pagos_historico.
-- Se puede ejecutar varias veces sin duplicar nada.
-- =====================================================================

BEGIN;
-- Dimensión: propiedades
CREATE TABLE IF NOT EXISTS dim_propiedad (
    propiedad_id  SMALLINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    nombre        VARCHAR(60) NOT NULL UNIQUE,
    activa        BOOLEAN     NOT NULL DEFAULT TRUE
);
-- Dimensión: servicios y gastos (sin número de cuota)
CREATE TABLE IF NOT EXISTS dim_servicio (
    servicio_id    SMALLINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    servicio_base  VARCHAR(60) NOT NULL UNIQUE,
    categoria      VARCHAR(20) NOT NULL
        CHECK (categoria IN ('Servicio', 'Gasto general'))
);
-- Dimensión: calendario (una fila por día)
CREATE TABLE IF NOT EXISTS dim_fecha (
    fecha_id    INTEGER     PRIMARY KEY,          -- AAAAMMDD
    fecha       DATE        NOT NULL UNIQUE,
    anio        SMALLINT    NOT NULL,
    mes         SMALLINT    NOT NULL CHECK (mes BETWEEN 1 AND 12),
    nombre_mes  VARCHAR(10) NOT NULL,
    trimestre   SMALLINT    NOT NULL CHECK (trimestre BETWEEN 1 AND 4),
    periodo     CHAR(7)     NOT NULL,             -- AAAA-MM
    estacion    VARCHAR(10) NOT NULL
        CHECK (estacion IN ('Verano', 'Otoño', 'Invierno', 'Primavera'))
);
-- Llenado del calendario: un día por fila, de 2020 a 2030
INSERT INTO dim_fecha (fecha_id, fecha, anio, mes, nombre_mes,
                       trimestre, periodo, estacion)
SELECT
    TO_CHAR(d, 'YYYYMMDD')::INTEGER,
    d::DATE,
    EXTRACT(YEAR    FROM d)::SMALLINT,
    EXTRACT(MONTH   FROM d)::SMALLINT,
    (ARRAY['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
           'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre',
           'Diciembre'])[EXTRACT(MONTH FROM d)::INTEGER],
    EXTRACT(QUARTER FROM d)::SMALLINT,
    TO_CHAR(d, 'YYYY-MM'),
    CASE
        WHEN EXTRACT(MONTH FROM d) IN (12, 1, 2) THEN 'Verano'
        WHEN EXTRACT(MONTH FROM d) IN (3, 4, 5)  THEN 'Otoño'
        WHEN EXTRACT(MONTH FROM d) IN (6, 7, 8)  THEN 'Invierno'
        ELSE 'Primavera'
    END
FROM generate_series('2020-01-01'::DATE, '2030-12-31'::DATE,
                     INTERVAL '1 day') AS d
ON CONFLICT (fecha_id) DO NOTHING;
-- Hechos: un gasto por fila
CREATE TABLE IF NOT EXISTS fact_gastos (
    gasto_id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_transaccion        CHAR(10)      NOT NULL UNIQUE
        CHECK (id_transaccion ~ '^[0-9a-fA-F]{10}$'),
    propiedad_id          SMALLINT      NOT NULL
        REFERENCES dim_propiedad (propiedad_id),
    servicio_id           SMALLINT      NOT NULL
        REFERENCES dim_servicio (servicio_id),
    fecha_carga_id        INTEGER       NOT NULL
        REFERENCES dim_fecha (fecha_id),
    fecha_vencimiento_id  INTEGER
        REFERENCES dim_fecha (fecha_id),
    monto                 NUMERIC(12,2) NOT NULL CHECK (monto > 0),
    nro_cuota             SMALLINT      CHECK (nro_cuota > 0),
    estado                VARCHAR(10)   NOT NULL
        CHECK (estado IN ('Pendiente', 'Pagado', 'Vencido')),
    fecha_carga           TIMESTAMP     NOT NULL,
    vencimiento           DATE,
    fecha_cierre          TIMESTAMP,
    url_comprobante       TEXT,
    cargado_en            TIMESTAMPTZ   NOT NULL DEFAULT now(),
    actualizado_en        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CHECK ((vencimiento IS NULL) = (fecha_vencimiento_id IS NULL))
);
-- Índices para acelerar los cruces con las dimensiones
CREATE INDEX IF NOT EXISTS ix_fact_gastos_propiedad
    ON fact_gastos (propiedad_id);
CREATE INDEX IF NOT EXISTS ix_fact_gastos_servicio
    ON fact_gastos (servicio_id);
CREATE INDEX IF NOT EXISTS ix_fact_gastos_fecha_carga
    ON fact_gastos (fecha_carga_id);
CREATE INDEX IF NOT EXISTS ix_fact_gastos_fecha_venc
    ON fact_gastos (fecha_vencimiento_id);

COMMIT;
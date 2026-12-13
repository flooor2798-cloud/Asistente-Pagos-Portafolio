# Asistente Familiar de Pagos

Bot de Telegram en Python que ayuda a una persona mayor a gestionar el pago de servicios (luz, gas, cable, impuestos) de varias propiedades familiares, sin tener que usar planillas ni apps nuevas: solo manda fotos, PDFs, textos o audios por Telegram.

> Este repositorio es la versión de portfolio. Usa datos ficticios (`propiedades.example.json`); la versión en producción corre con datos reales que nunca se suben a GitHub.

## Qué hace

- **Lee boletas y comprobantes**: la usuaria manda una foto o un PDF y Gemini (visión) extrae propiedad, servicio, monto, vencimiento y estado.
- **Entiende lenguaje natural**: textos o audios como *"anotá 25000 de pilates"* o *"¿qué falta pagar?"* se interpretan con *function calling*.
- **Guarda todo en Google Sheets**: la planilla funciona como base de datos, con detección de duplicados y reintentos ante errores de red.
- **Avisa vencimientos**: notificaciones automáticas diarias y un recordatorio mensual de gastos fijos.
- **Permite corregir y borrar** registros conversando, con confirmación por botones antes de borrar.
- **Cierre mensual**: `/cerrar_mes` archiva lo pagado y `/limpiar_mes` limpia la planilla.

## Arquitectura

```
Telegram (foto / PDF / texto / audio)
        │
        ▼
   bot.py ──────────► ai_service.py ──► Gemini API (visión + function calling)
   (interfaz,              │
    avisos programados)    ▼
                      extractor.py (validación con Pydantic)
                           │
                           ▼
                      database.py ──► Google Sheets (gspread)
                           ▲
                      config.py (settings + propiedades desde JSON / env var)
```

| Módulo | Responsabilidad |
|---|---|
| `bot/bot.py` | Comandos, callbacks, avisos con JobQueue y health server para el hosting |
| `bot/ai_service.py` | Integración con Gemini: extracción de boletas, herramientas para *function calling*, fallback entre modelos |
| `bot/extractor.py` | Modelos Pydantic de los datos extraídos y validación (fechas, montos, tipo de documento) |
| `bot/database.py` | CRUD sobre Google Sheets con retry/backoff, cierre y limpieza mensual, duplicados |
| `bot/config.py` | Configuración centralizada y carga dinámica de propiedades (fail-fast si falta algo) |
| `apps_script/formato_planilla.gs` | Apps Script que da formato automático a la planilla |

## Stack

- Python 3 · `python-telegram-bot` (con JobQueue)
- Google Gemini (`google-genai`) · visión + function calling
- Google Sheets (`gspread`, `google-auth`)
- `pydantic` para validación
- Deploy en Render (Web Service) con un monitor externo de disponibilidad
- Power BI para el análisis de gastos

## Dashboard (Power BI)

Tablero de 3 páginas construido sobre la planilla (capturas con datos ficticios de demostración).

### Cómo leer el dashboard

Las 5 tarjetas de arriba se repiten en las tres páginas y responden a los filtros de **Propiedad** y **Categoría**:

| Indicador | Qué muestra |
|---|---|
| **Total Gastado** | Suma de todos los pagos del período analizado |
| **Promedio Mensual** | Cuánto se gasta en un mes típico (total dividido por la cantidad de meses) |
| **Pendiente Hoy** | Lo que está registrado pero todavía no se pagó: la plata que falta desembolsar |
| **Gasto Último Mes** | Total del mes más reciente |
| **Variación Mensual %** | Cuánto subió o bajó el gasto del último mes respecto del anterior. Un valor negativo significa que se gastó menos |

**Resumen de gastos**: KPIs, gasto por mes, por propiedad, por categoría y por servicio.

![Resumen de gastos](powerbi/capturas/resumen.png)

**Evolución en el tiempo**: promedio móvil de 3 meses, tendencia por categoría y mapa de calor por servicio y mes. El promedio móvil suaviza los picos de un mes puntual y deja ver la tendencia real. En el mapa de calor, cuanto más intenso el color, mayor el gasto de ese servicio en ese mes; sirve para detectar estacionalidad, como el gas más alto en invierno.

![Evolución en el tiempo](powerbi/capturas/evolucion.png)

**Detalle de pagos**: tabla de pagos archivados filtrable por propiedad y categoría.

![Detalle de pagos](powerbi/capturas/detalle.png)

## Seguridad y datos

- Los datos reales (direcciones, números de cuenta) no están en el código: se cargan desde `propiedades.json` (local, ignorado por git) o desde la variable de entorno `PROPIEDADES_JSON` en la nube.
- `.env`, `credentials.json`, `propiedades.json` y los `.pbix` están bloqueados en `.gitignore`.
- El bot solo responde a los chats autorizados en `ALLOWED_CHAT_IDS`.

## Cómo correrlo

```bash
cd bot
python -m venv .venv
.venv\Scripts\activate        # en Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env         # en Linux/macOS: cp .env.example .env
```

1. Completar `.env` con el token de Telegram (BotFather) y la API key de Google AI Studio.
2. Crear una cuenta de servicio de Google Cloud, descargar `credentials.json` en `bot/` y compartir la planilla con el mail de esa cuenta.
3. (Opcional) Copiar `propiedades.example.json` a `propiedades.json` y adaptarlo.
4. Ejecutar `python bot.py` y usar `/chatid` para obtener el ID del chat a autorizar.

## Autora

Florencia Benitez — estudiante de Licenciatura en Sistemas (UNER).

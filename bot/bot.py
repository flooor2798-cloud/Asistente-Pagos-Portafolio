"""Punto de entrada: bot de Telegram del Asistente Familiar de Pagos."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from datetime import date, datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatAction
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ai_service import (
    Adjunto,
    AsistenteGemini,
    HerramientasPagos,
    IANoDisponibleError,
    RespuestaAsistente,
)
from config import NOMBRES_PROPIEDADES, Settings
from database import (
    TZ,
    GastoNoEditableError,
    ResultadoCierre,
    ResultadoLimpieza,
    ResumenMes,
    SheetsDatabase,
)

logger = logging.getLogger(__name__)

LIMITE_DESCARGA_BYTES = 20 * 1024 * 1024  # Límite de la Bot API de Telegram
MIME_DOCUMENTOS = {"application/pdf", "image/jpeg", "image/png", "image/webp"}

# ---------- [FASE 3] Avisos automáticos ----------
DIAS_AVISO = 3  # Se avisa de lo vencido, lo que vence hoy y lo que vence en los próximos 3 días
HORA_AVISO_VENCIMIENTOS = time(10, 0, tzinfo=TZ)  # Todos los días, hora de Argentina
HORA_AVISO_GASTOS_FIJOS = time(11, 0, tzinfo=TZ)  # Un día por mes, hora de Argentina
DIA_AVISO_GASTOS_FIJOS = 5
# [TAREA 3] Recordatorio semanal de lo pendiente SIN fecha de vencimiento.
# En python-telegram-bot ≥ 20 los días de run_daily van de 0 = domingo a 6 = sábado.
DIA_AVISO_SIN_FECHA = 1  # Lunes
HORA_AVISO_SIN_FECHA = time(10, 30, tzinfo=TZ)  # Después del aviso diario de las 10:00
GASTOS_FIJOS: tuple[str, ...] = ("Farmacia", "Pilates")  # Gastos mensuales que no traen boleta
# Si el bot estaba apagado a la hora del aviso, se manda igual si vuelve dentro de este margen.
MARGEN_AVISO_SEGUNDOS = 60 * 60

MSJ_SATURADO = (
    "Ahora el sistema está muy cargado y no pude leerlo 😕. "
    "Probá mandármelo de nuevo en unos minutos."
)
# Solo se usa si ai_service no informa QUÉ se escribió (ver _confirmacion_sin_ia).
MSJ_GUARDADO_SIN_CONFIRMAR = (
    "✅ Ya quedó guardado en la planilla. "
    "Si querés ver cómo quedó todo, preguntame «¿qué falta pagar?»."
)
MSJ_ERROR = "Uy, tuve un problema. ¿Me lo mandás de nuevo en un ratito?"
MSJ_CUOTA = (
    "Por hoy ya usé todas las consultas que tengo disponibles 😕. "
    "Probá de nuevo más tarde."
)
MSJ_DESCARGA = (
    "No pude bajar el archivo (Telegram tardó demasiado) 😕. "
    "¿Me lo mandás de nuevo?"
)
INTENTOS_DESCARGA = 3

# ---------- [TARJETAS 1A y 1B] Resumen y cierre de mes ----------
MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)
LIMITE_MENSAJE = 4000  # Telegram corta en 4096 caracteres
# Callback de los botones de confirmación: "cierre:si:2026-10", "limpieza:no:2026-09"...
PATRON_CALLBACK_CONFIRMACION = re.compile(r"^(cierre|limpieza):(si|no):(\d{4}-\d{2})$")
# [TARJETA 2] Botones de borrado: "borrar:si:3f9a0c1b2d". El ID se valida con el mismo
# formato que generan los gastos (10 hex): callback_data viene del cliente.
PATRON_CALLBACK_BORRADO = re.compile(r"^borrar:(si|no):([0-9a-f]{10})$")
MSJ_BORRADO_NO_EDITABLE = {
    "no_existe": "Ese gasto ya no está en la planilla (quizás ya se había borrado). 👍",
    "mes_cerrado": "No lo borré: ese gasto ya está archivado en un mes cerrado.",
    "id_repetido": "No lo borré: hay dos filas iguales en la planilla. Hay que revisarlo a mano.",
}
MSJ_MES_INVALIDO = (
    "No entendí el mes 🤔. Probá así: /{comando} octubre, /{comando} 10/2026 "
    "o solo /{comando}."
)
COMANDOS_MENU = (
    BotCommand("resumen", "Ver cómo viene el mes"),
    BotCommand("cerrar_mes", "Archivar lo pagado en el histórico"),
    BotCommand("limpiar_mes", "Sacar de la planilla lo ya archivado"),
)


def _periodo_actual() -> str:
    return f"{datetime.now(TZ):%Y-%m}"


def _periodo_anterior() -> str:
    primer_dia = datetime.now(TZ).date().replace(day=1)
    return f"{primer_dia - timedelta(days=1):%Y-%m}"


def _nombre_periodo(periodo: str) -> str:
    """'2026-10' -> 'octubre 2026'."""
    anio, mes = periodo.split("-")
    return f"{MESES[int(mes) - 1]} {anio}"


def _parsear_periodo(texto: str) -> str | None:
    """Acepta 'octubre', '10/2026', '10-2026' o '2026-10'. Devuelve 'YYYY-MM' o None.
    Un mes sin año es el último que ya empezó (en enero, 'diciembre' = el del año pasado)."""
    texto = texto.strip().lower()
    hoy = datetime.now(TZ).date()
    if texto in MESES:
        mes = MESES.index(texto) + 1
        anio = hoy.year if mes <= hoy.month else hoy.year - 1
    elif coincidencia := re.fullmatch(r"(\d{4})-(\d{1,2})", texto):
        anio, mes = int(coincidencia[1]), int(coincidencia[2])
    elif coincidencia := re.fullmatch(r"(\d{1,2})[/-](\d{4})", texto):
        mes, anio = int(coincidencia[1]), int(coincidencia[2])
    else:
        return None
    if not (1 <= mes <= 12 and 2000 <= anio <= 2100):
        return None
    return f"{anio:04d}-{mes:02d}"


def _recortar(texto: str) -> str:
    """Evita el error de Telegram por mensaje demasiado largo."""
    if len(texto) <= LIMITE_MENSAJE:
        return texto
    corte = texto.rfind("\n", 0, LIMITE_MENSAJE - 40)
    return texto[: corte if corte > 0 else LIMITE_MENSAJE - 40] + "\n… (hay más ítems)"


class ArchivoNoSoportadoError(Exception):
    """El archivo recibido no puede procesarse."""


# ---------- Servidor de salud (hosting gratuito tipo Render) ----------
class _HealthHandler(BaseHTTPRequestHandler):
    """Responde 200 OK a GET y HEAD para que Render y los monitores vean el servicio vivo."""

    def do_GET(self) -> None:  # noqa: N802 - nombre exigido por http.server
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self) -> None:  # noqa: N802 - nombre exigido por http.server
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "2")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # No ensuciar los logs con cada ping


def iniciar_servidor_salud() -> None:
    """Levanta el servidor de salud en un hilo daemon (puerto: variable PORT, 10000 por defecto)."""
    puerto = int(os.environ.get("PORT", 10000))
    servidor = HTTPServer(("0.0.0.0", puerto), _HealthHandler)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    logger.info("Servidor de salud escuchando en el puerto %s", puerto)


def _formatear_monto(monto: object) -> str:
    """45200 -> '$45.200'; 45200.5 -> '$45.200,50' (formato argentino)."""
    try:
        valor = float(monto)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return f"${monto}" if monto else "(sin monto)"
    texto = f"{valor:,.0f}" if valor.is_integer() else f"{valor:,.2f}"
    return "$" + texto.replace(",", "X").replace(".", ",").replace("X", ".")


def _linea_gasto(gasto: dict) -> str:
    """[TARJETA 2] Fila de la planilla en texto simple, armado en Python (no por la IA):
    • Luz de Casa — $45.200 (vence el 10/11/2026, pendiente)"""
    vencimiento = str(gasto.get("Vencimiento") or "").strip()
    try:
        cuando = f"vence el {date.fromisoformat(vencimiento):%d/%m/%Y}"
    except ValueError:
        cuando = f"vence el {vencimiento}" if vencimiento else "sin fecha"
    estado = str(gasto.get("Estado") or "").strip().lower() or "sin estado"
    return (
        f"• {gasto.get('Servicio/Gasto', '')} de {gasto.get('Propiedad', '')} — "
        f"{_formatear_monto(gasto.get('Monto'))} ({cuando}, {estado})"
    )


def _linea_sin_fecha(pago: dict) -> str:
    """• Gas de Casa — $30.000 (anotado hace 12 días)"""
    dias = pago.get("dias_cargado")
    if dias is None:
        cuando = "sin fecha de carga"
    elif dias <= 0:
        cuando = "anotado hoy"
    elif dias == 1:
        cuando = "anotado ayer"
    else:
        cuando = f"anotado hace {dias} días"
    return f"• {pago['servicio']} de {pago['propiedad']} — {_formatear_monto(pago['monto'])} ({cuando})"


def _linea_aviso(pago: dict) -> str:
    """• Luz de Casa — $45.200 (venció el 25/10, hace 4 días)"""
    fecha = date.fromisoformat(pago["vencimiento"])
    dias = int(pago["dias_restantes"])
    if dias < 0:
        cuando = f"venció el {fecha:%d/%m}, hace {-dias} {'día' if dias == -1 else 'días'}"
    elif dias == 0:
        cuando = "vence hoy"
    else:
        cuando = f"vence el {fecha:%d/%m}, en {dias} {'día' if dias == 1 else 'días'}"
    return f"• {pago['servicio']} de {pago['propiedad']} — {_formatear_monto(pago['monto'])} ({cuando})"


class BotPagos:
    """Orquesta Telegram ↔ AsistenteGemini. No contiene lógica de negocio."""

    def __init__(
        self, settings: Settings, asistente: AsistenteGemini, base_datos: SheetsDatabase
    ) -> None:
        self._settings = settings
        self._asistente = asistente
        self._base_datos = base_datos  # [FASE 3] Para los avisos programados

    def construir(self) -> Application:
        # Los timeouts por defecto de la librería (5 s) son muy cortos para bajar fotos.
        app = (
            ApplicationBuilder()
            .token(self._settings.telegram_token)
            .connect_timeout(20)
            .read_timeout(30)
            .write_timeout(30)
            .pool_timeout(20)
            .post_init(self._registrar_menu)
            .build()
        )

        # [PARCHE 2] Sin fallback a filters.ALL: sin chats autorizados el bot no arranca.
        chats = self._settings.chats_permitidos
        if not chats:
            raise RuntimeError(
                "ALLOWED_CHAT_IDS está vacío: el bot no atiende mensajes sin una lista de "
                "chats autorizados. Cargá al menos un ID en el .env."
            )
        solo_permitidos = filters.Chat(chat_id=chats)
        contenido = (
            (filters.TEXT & ~filters.COMMAND)
            | filters.PHOTO
            | filters.VOICE
            | filters.AUDIO
            | filters.Document.ALL
        )

        app.add_handler(CommandHandler("start", self._cmd_start, filters=solo_permitidos))
        app.add_handler(CommandHandler("chatid", self._cmd_chatid))  # Para descubrir el ID del grupo
        # [TARJETAS 1A y 1B] Solo chats autorizados: cerrar el mes escribe en la planilla.
        app.add_handler(CommandHandler("resumen", self._cmd_resumen, filters=solo_permitidos))
        app.add_handler(
            CommandHandler("cerrar_mes", self._cmd_cerrar_mes, filters=solo_permitidos)
        )
        # [TARJETA 1C] Borra filas: mismo filtro y confirmación obligatoria.
        app.add_handler(
            CommandHandler("limpiar_mes", self._cmd_limpiar_mes, filters=solo_permitidos)
        )
        # CallbackQueryHandler no acepta filters: el chat se valida dentro del handler.
        app.add_handler(
            CallbackQueryHandler(self._on_confirmacion, pattern=r"^(cierre|limpieza):")
        )
        # [TARJETA 2] Confirmación de los borrados que pide la IA (chat validado adentro).
        app.add_handler(CallbackQueryHandler(self._on_borrado, pattern=r"^borrar:"))
        app.add_handler(MessageHandler(solo_permitidos & contenido, self._on_mensaje))
        app.add_error_handler(self._on_error)
        self._programar_avisos(app)
        return app

    def _programar_avisos(self, app: Application) -> None:
        """[FASE 3] Registra los avisos automáticos en la JobQueue (hora de Argentina)."""
        cola = app.job_queue
        if cola is None:  # Falta la dependencia opcional: fail-fast, igual que el resto
            raise RuntimeError(
                "JobQueue no disponible: instalá 'python-telegram-bot[job-queue]' "
                "(pip install -r requirements.txt)."
            )
        opciones = {"misfire_grace_time": MARGEN_AVISO_SEGUNDOS, "coalesce": True}
        cola.run_daily(
            self._tarea_vencimientos,
            time=HORA_AVISO_VENCIMIENTOS,
            name="aviso_vencimientos",
            job_kwargs=opciones,
        )
        cola.run_monthly(
            self._tarea_gastos_fijos,
            when=HORA_AVISO_GASTOS_FIJOS,
            day=DIA_AVISO_GASTOS_FIJOS,
            name="aviso_gastos_fijos",
            job_kwargs=opciones,
        )
        cola.run_daily(
            self._tarea_sin_vencimiento,
            time=HORA_AVISO_SIN_FECHA,
            days=(DIA_AVISO_SIN_FECHA,),
            name="aviso_sin_vencimiento",
            job_kwargs=opciones,
        )

    async def _cmd_start(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(
            "¡Hola! Mandame una foto o PDF de una boleta, un comprobante de pago, "
            "o escribime/hablame. Por ejemplo: «¿qué falta pagar?»\n"
            "Si algo quedó mal anotado, decímelo y lo corrijo.\n\n"
            "📊 /resumen: cómo viene el mes\n"
            "🗂️ /cerrar_mes: archivar lo pagado del mes anterior\n"
            "🧹 /limpiar_mes: sacar de la planilla lo ya archivado"
        )

    @staticmethod
    async def _registrar_menu(app: Application) -> None:
        """Muestra /resumen y /cerrar_mes en el menú de Telegram (cosmético: si falla, sigue)."""
        try:
            await app.bot.set_my_commands(list(COMANDOS_MENU))
        except TelegramError:
            logger.warning("No pude registrar el menú de comandos; se continúa.")

    # ---------- [TARJETA 1A] /resumen (solo lectura) ----------
    async def _cmd_resumen(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        mensaje = update.effective_message
        periodo = self._periodo_pedido(context.args, _periodo_actual())
        if periodo is None:
            await mensaje.reply_text(MSJ_MES_INVALIDO.format(comando="resumen"))
            return
        try:
            # gspread es bloqueante: fuera del event loop (con sus reintentos).
            resumen = await asyncio.to_thread(self._base_datos.obtener_resumen_mes, periodo)
        except Exception:  # noqa: BLE001 - un corte de Google no debe tumbar el bot
            logger.exception("No pude armar el resumen de %s", periodo)
            await mensaje.reply_text(MSJ_ERROR)
            return
        await mensaje.reply_text(_recortar(self._armar_resumen(resumen)))

    # ---------- [TARJETA 1B] /cerrar_mes (con confirmación) ----------
    async def _cmd_cerrar_mes(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        mensaje = update.effective_message
        periodo = self._periodo_pedido(context.args, _periodo_anterior())
        if periodo is None:
            await mensaje.reply_text(MSJ_MES_INVALIDO.format(comando="cerrar_mes"))
            return
        if periodo > _periodo_actual():
            await mensaje.reply_text("No puedo cerrar un mes que todavía no empezó 🙂.")
            return
        nombre = _nombre_periodo(periodo)
        botones = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("✅ Sí, archivar", callback_data=f"cierre:si:{periodo}"),
                InlineKeyboardButton("❌ No", callback_data=f"cierre:no:{periodo}"),
            ]]
        )
        await mensaje.reply_text(
            f"¿Paso al histórico todo lo PAGADO hasta {nombre}?\n"
            "No se borra nada de la planilla del mes.",
            reply_markup=botones,
        )

    # ---------- [TARJETA 1C] /limpiar_mes (con confirmación) ----------
    async def _cmd_limpiar_mes(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        mensaje = update.effective_message
        periodo = self._periodo_pedido(context.args, _periodo_anterior())
        if periodo is None:
            await mensaje.reply_text(MSJ_MES_INVALIDO.format(comando="limpiar_mes"))
            return
        if periodo >= _periodo_actual():
            await mensaje.reply_text(
                "Solo puedo limpiar meses que ya terminaron 🙂. El mes en curso queda en la "
                "planilla."
            )
            return
        nombre = _nombre_periodo(periodo)
        botones = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("🧹 Sí, limpiar", callback_data=f"limpieza:si:{periodo}"),
                InlineKeyboardButton("❌ No", callback_data=f"limpieza:no:{periodo}"),
            ]]
        )
        await mensaje.reply_text(
            f"¿Saco de la planilla del mes lo PAGADO hasta {nombre} que ya está guardado "
            "en el histórico?\n"
            "Lo pendiente, lo no archivado y lo que se haya cambiado después no se toca.",
            reply_markup=botones,
        )

    # ---------- Confirmaciones (botones de /cerrar_mes y /limpiar_mes) ----------
    async def _on_confirmacion(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        consulta = update.callback_query
        if consulta is None:
            return
        chat = update.effective_chat
        coincidencia = PATRON_CALLBACK_CONFIRMACION.fullmatch(consulta.data or "")
        # El callback_data viene del cliente: se valida chat y formato antes de escribir.
        if chat is None or chat.id not in self._settings.chats_permitidos or not coincidencia:
            logger.warning("Confirmación rechazada (chat=%s).", chat.id if chat else None)
            await consulta.answer()
            return
        await consulta.answer()

        operacion, accion, periodo = coincidencia.groups()
        nombre = _nombre_periodo(periodo)
        if operacion == "cierre":
            funcion, armar = self._base_datos.cerrar_mes, self._armar_cierre
            en_curso, cancelado = f"⏳ Archivando lo pagado hasta {nombre}…", "no archivé nada"
            fallo = "archivar 😕. Probá de nuevo con /cerrar_mes en un ratito: no se duplica nada."
        else:
            funcion, armar = self._base_datos.limpiar_archivados, self._armar_limpieza
            en_curso, cancelado = f"⏳ Limpiando lo archivado hasta {nombre}…", "no borré nada"
            fallo = (
                "limpiar 😕. No se perdió nada: Google aplica todo o nada. Probá de nuevo "
                "con /limpiar_mes en un ratito."
            )

        if accion == "no":
            await self._editar(consulta, context, f"Listo, {cancelado}. 👍")
            return
        # Editar quita los botones: evita que un doble toque dispare la operación dos veces.
        await self._editar(consulta, context, en_curso)
        try:
            resultado = await asyncio.to_thread(funcion, periodo)
        except Exception:  # noqa: BLE001
            logger.exception("Falló la operación %s de %s", operacion, periodo)
            await self._editar(consulta, context, f"Uy, no pude terminar de {fallo}")
            return
        await self._editar(consulta, context, armar(resultado))

    @staticmethod
    async def _editar(
        consulta: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, texto: str
    ) -> None:
        """Reemplaza el mensaje de los botones; si Telegram no deja, manda uno nuevo."""
        try:
            await consulta.edit_message_text(texto)
        except TelegramError:
            logger.warning("No pude editar el mensaje de confirmación; envío uno nuevo.")
            if consulta.message is not None:
                try:
                    await context.bot.send_message(consulta.message.chat.id, texto)
                except TelegramError:
                    logger.exception("Tampoco pude enviar el mensaje de confirmación.")

    @staticmethod
    def _periodo_pedido(argumentos: list[str] | None, por_defecto: str) -> str | None:
        """Mes pedido en el comando (ej. /resumen octubre) o el valor por defecto."""
        if not argumentos:
            return por_defecto
        return _parsear_periodo(" ".join(argumentos))

    @staticmethod
    def _armar_resumen(resumen: ResumenMes) -> str:
        nombre = _nombre_periodo(resumen.periodo)
        if not resumen.cantidad_pagados and not resumen.pendientes:
            return f"📊 No hay gastos cargados para {nombre}."

        # Propiedades en el orden de config.py; cualquier otra (carga manual) al final.
        orden = {p: i for i, p in enumerate(NOMBRES_PROPIEDADES)}
        totales = sorted(
            resumen.totales_pagados.items(), key=lambda par: (orden.get(par[0], 99), par[0])
        )
        partes = [f"📊 Resumen de {nombre}"]
        if resumen.cantidad_pagados:
            lineas = [f"• {prop}: {_formatear_monto(total)}" for prop, total in totales]
            partes.append(
                f"✅ Pagado ({resumen.cantidad_pagados}):\n" + "\n".join(lineas)
                + f"\nTotal pagado: {_formatear_monto(resumen.total_pagado)}"
            )
        else:
            partes.append("✅ Todavía no hay pagos anotados este mes.")

        if resumen.pendientes:
            lineas = [BotPagos._linea_pendiente(p, resumen.periodo) for p in resumen.pendientes]
            partes.append(
                f"⏳ Falta pagar ({len(resumen.pendientes)}):\n" + "\n".join(lineas)
                + f"\nTotal pendiente: {_formatear_monto(resumen.total_pendiente)}"
            )
        else:
            partes.append("🎉 No queda nada pendiente.")

        if resumen.montos_ilegibles:
            partes.append(
                f"⚠️ Hay {resumen.montos_ilegibles} monto(s) que no pude leer en la planilla; "
                "no están sumados."
            )
        return "\n\n".join(partes)

    @staticmethod
    def _linea_pendiente(pago: dict, periodo_resumen: str) -> str:
        """• Gas de Casa — $30.000 (⚠️ venció el 20/10)"""
        vencimiento: date | None = pago["vencimiento"]
        if vencimiento is not None:
            cuando = (
                f"⚠️ venció el {vencimiento:%d/%m}" if pago["vencido"]
                else f"vence el {vencimiento:%d/%m}"
            )
        elif pago["periodo"] and pago["periodo"] < periodo_resumen:
            cuando = f"⚠️ de {_nombre_periodo(pago['periodo'])}"
        else:
            cuando = "sin fecha"
        monto = _formatear_monto(pago["monto"]) if pago["monto"] is not None else "(monto ilegible)"
        return f"• {pago['servicio']} de {pago['propiedad']} — {monto} ({cuando})"

    @staticmethod
    def _armar_cierre(resultado: ResultadoCierre) -> str:
        nombre = _nombre_periodo(resultado.periodo)
        if not resultado.copiados and not resultado.ya_archivados and not resultado.sin_id:
            return f"No había pagos para archivar hasta {nombre}. 👍"
        lineas = [f"✅ Cierre hasta {nombre} listo."]
        if resultado.copiados:
            lineas.append(
                f"• Pasé al histórico {resultado.copiados} pago(s) "
                f"({_formatear_monto(resultado.total_copiado)})."
            )
        else:
            lineas.append("• No había pagos nuevos para pasar.")
        if resultado.ya_archivados:
            lineas.append(f"• {resultado.ya_archivados} ya estaban archivados de antes.")
        if resultado.sin_id:
            lineas.append(
                f"• {resultado.sin_id} fila(s) sin ID (cargadas a mano) no se pasaron: "
                "revisalas en la planilla."
            )
        lineas.append(
            "La planilla del mes quedó igual. Cuando quieras, /limpiar_mes saca de ahí "
            "lo que ya quedó archivado."
        )
        return "\n".join(lineas)

    @staticmethod
    def _armar_limpieza(resultado: ResultadoLimpieza) -> str:
        nombre = _nombre_periodo(resultado.periodo)
        if resultado.borradas:
            lineas = [
                f"🧹 Listo: saqué {resultado.borradas} pago(s) hasta {nombre} "
                f"({_formatear_monto(resultado.total_borrado)}). Siguen guardados en el histórico."
            ]
        else:
            lineas = [f"No había nada archivado para sacar hasta {nombre}. 👍"]
        if resultado.sin_archivar:
            lineas.append(
                f"• {resultado.sin_archivar} pago(s) todavía no están en el histórico: "
                "los dejé. Corré /cerrar_mes primero."
            )
        if resultado.modificadas:
            lineas.append(
                f"• {resultado.modificadas} pago(s) se cambiaron después del cierre: los dejé "
                "para no perder el cambio. Revisalos en la planilla."
            )
        if resultado.sin_id:
            lineas.append(
                f"• {resultado.sin_id} fila(s) sin ID (cargadas a mano) quedaron en la "
                "planilla: revisalas."
            )
        return "\n".join(lineas)

    # ---------- [TARJETA 2] Borrado con confirmación ----------
    async def _pedir_confirmacion_borrado(self, mensaje: Message, gasto: dict) -> None:
        """Manda un mensaje con botones por cada borrado que pidió la IA. El texto sale de
        la fila real de la planilla, así se ve exactamente qué se va a borrar."""
        id_transaccion = str(gasto.get("ID_Transaccion") or "").strip()
        si, no = f"borrar:si:{id_transaccion}", f"borrar:no:{id_transaccion}"
        if not PATRON_CALLBACK_BORRADO.fullmatch(si):
            logger.warning("Borrado pedido con un ID inválido: %r", id_transaccion)
            return
        botones = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("🗑️ Sí, borrar", callback_data=si),
                InlineKeyboardButton("❌ No", callback_data=no),
            ]]
        )
        try:
            await mensaje.reply_text(
                f"¿Borro este gasto de la planilla?\n{_linea_gasto(gasto)}", reply_markup=botones
            )
        except TelegramError:
            logger.exception("No pude mandar los botones de borrado")

    async def _on_borrado(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        consulta = update.callback_query
        if consulta is None:
            return
        chat = update.effective_chat
        coincidencia = PATRON_CALLBACK_BORRADO.fullmatch(consulta.data or "")
        # El callback_data viene del cliente: se valida chat y formato antes de borrar.
        if chat is None or chat.id not in self._settings.chats_permitidos or not coincidencia:
            logger.warning("Borrado rechazado (chat=%s).", chat.id if chat else None)
            await consulta.answer()
            return
        await consulta.answer()

        accion, id_transaccion = coincidencia.groups()
        if accion == "no":
            await self._editar(consulta, context, "Listo, no borré nada. 👍")
            self._asistente.registrar_aviso(chat.id, "tocaron «No»: el gasto NO se borró.")
            return
        # Editar quita los botones: un doble toque no vuelve a borrar.
        await self._editar(consulta, context, "⏳ Borrando…")
        try:
            # Sin IA: se borra exactamente el ID del botón, revalidado bajo el lock.
            borrado = await asyncio.to_thread(self._base_datos.borrar_gasto, id_transaccion)
        except GastoNoEditableError as exc:
            await self._editar(consulta, context, MSJ_BORRADO_NO_EDITABLE[exc.motivo])
            return
        except Exception:  # noqa: BLE001
            logger.exception("Falló el borrado de %s", id_transaccion)
            await self._editar(
                consulta,
                context,
                "Uy, no pude borrarlo 😕. Pedímelo de nuevo en un ratito "
                "(si ya se había borrado, te aviso).",
            )
            return
        linea = _linea_gasto(borrado)
        await self._editar(consulta, context, f"🗑️ Listo, lo borré:\n{linea}")
        self._asistente.registrar_aviso(chat.id, f"confirmaron con el botón y se BORRÓ: {linea}")

    async def _cmd_chatid(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(f"ID de este chat: {update.effective_chat.id}")

    async def _on_mensaje(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        mensaje = update.effective_message
        escribiendo = asyncio.create_task(self._mantener_escribiendo(context, mensaje.chat_id))
        try:
            respuesta = await self._responder(mensaje)
        finally:
            escribiendo.cancel()
        await mensaje.reply_text(respuesta.texto)
        for gasto in respuesta.borrados_pedidos:  # [TARJETA 2]
            await self._pedir_confirmacion_borrado(mensaje, gasto)

    async def _responder(self, mensaje: Message) -> RespuestaAsistente:
        try:
            adjunto = await self._descargar_adjunto(mensaje)
        except ArchivoNoSoportadoError as exc:
            return RespuestaAsistente(str(exc))
        except TelegramError:
            logger.exception("No se pudo descargar el archivo de Telegram")
            return RespuestaAsistente(MSJ_DESCARGA)

        prompt = self._armar_prompt(mensaje, adjunto)
        try:
            # gspread y el SDK son bloqueantes: se ejecutan fuera del event loop.
            return await asyncio.to_thread(
                self._asistente.procesar, mensaje.chat_id, prompt, adjunto
            )
        except IANoDisponibleError as exc:
            logger.warning(
                "Gemini no disponible (escrituras=%s, cuota=%s)", exc.hubo_escrituras, exc.por_cuota
            )
            if exc.hubo_escrituras:
                return RespuestaAsistente(self._confirmacion_sin_ia(exc))
            return RespuestaAsistente(MSJ_CUOTA if exc.por_cuota else MSJ_SATURADO)
        except Exception:  # noqa: BLE001
            logger.exception("Error procesando mensaje")
            return RespuestaAsistente(MSJ_ERROR)

    # ---------- [FASE 3] Avisos automáticos ----------
    async def _tarea_vencimientos(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Todos los días: avisa lo vencido, lo que vence hoy y lo de los próximos días."""
        try:
            # gspread es bloqueante: se ejecuta fuera del event loop (con sus reintentos).
            pendientes = await asyncio.to_thread(
                self._base_datos.obtener_vencimientos_proximos, DIAS_AVISO
            )
        except Exception:  # noqa: BLE001 - un corte de Google no debe tumbar el bot
            logger.exception("No pude consultar los vencimientos para el aviso diario")
            return
        if not pendientes:
            logger.info("Aviso de vencimientos: no hay nada por vencer ni vencido.")
            return
        await self._enviar_a_chats(context, self._armar_aviso_vencimientos(pendientes))

    async def _tarea_sin_vencimiento(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """[TAREA 3] Una vez por semana: recuerda lo pendiente que no tiene fecha de
        vencimiento. El aviso diario no lo puede incluir y, sin esto, quedaría olvidado."""
        try:
            pendientes = await asyncio.to_thread(
                self._base_datos.obtener_pendientes_sin_vencimiento
            )
        except Exception:  # noqa: BLE001 - un corte de Google no debe tumbar el bot
            logger.exception("No pude consultar los pendientes sin vencimiento")
            return
        if not pendientes:
            logger.info("Aviso semanal: no hay pendientes sin fecha de vencimiento.")
            return
        await self._enviar_a_chats(context, self._armar_aviso_sin_vencimiento(pendientes))

    @staticmethod
    def _armar_aviso_sin_vencimiento(pendientes: list[dict]) -> str:
        lineas = "\n".join(_linea_sin_fecha(p) for p in pendientes)
        return (
            "¡Hola! 👋 Estas cuentas están anotadas como pendientes, "
            "pero no tienen fecha de vencimiento:\n"
            f"{lineas}\n\n"
            "Si ya las pagaron, mándenme el comprobante o díganme, por ejemplo, "
            "«ya pagué la luz de la casa». Si saben cuándo vencen, díganme la fecha y la anoto. 👍"
        )

    async def _tarea_gastos_fijos(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Principio de mes: recuerda anotar los gastos fijos que no traen boleta."""
        lista = "\n".join(f"• {gasto}" for gasto in GASTOS_FIJOS)
        await self._enviar_a_chats(
            context,
            "¡Hola! 👋 Estamos a principio de mes. No se olviden de anotar si ya pagaron:\n"
            f"{lista}\n\n"
            "Me lo pueden escribir o mandar por audio. Por ejemplo: «anotá 25000 de pilates».",
        )

    async def _enviar_a_chats(self, context: ContextTypes.DEFAULT_TYPE, texto: str) -> None:
        """Manda el aviso a cada chat de ALLOWED_CHAT_IDS; si uno falla, sigue con los demás."""
        for chat_id in sorted(self._settings.chats_permitidos):
            try:
                await context.bot.send_message(chat_id=chat_id, text=texto)
            except TelegramError:
                logger.exception("No pude enviar el aviso al chat %s", chat_id)

    @staticmethod
    def _armar_aviso_vencimientos(pendientes: list[dict]) -> str:
        """Texto simple y claro, agrupado: vencidos, de hoy y próximos."""
        vencidos = [p for p in pendientes if p["dias_restantes"] < 0]
        de_hoy = [p for p in pendientes if p["dias_restantes"] == 0]
        proximos = [p for p in pendientes if p["dias_restantes"] > 0]

        partes = ["¡Buen día! 😊 Les cuento cómo vienen los pagos:"]
        if vencidos:
            partes.append("⚠️ Ya vencieron:\n" + "\n".join(_linea_aviso(p) for p in vencidos))
        if de_hoy:
            partes.append("📌 Vencen HOY:\n" + "\n".join(_linea_aviso(p) for p in de_hoy))
        if proximos:
            partes.append(
                "🗓️ Vencen en estos días:\n" + "\n".join(_linea_aviso(p) for p in proximos)
            )
        partes.append("Cuando paguen, mándenme el comprobante y yo lo anoto. 👍")
        return "\n\n".join(partes)

    @staticmethod
    def _confirmacion_sin_ia(exc: IANoDisponibleError) -> str:
        """La planilla ya se modificó pero Gemini no pudo redactar la respuesta:
        se confirma desde Python con lo que realmente hicieron las herramientas."""
        detalle: list[str] = list(getattr(exc, "escrituras", None) or [])
        if not detalle:
            return MSJ_GUARDADO_SIN_CONFIRMAR
        return "✅ Listo, ya quedó anotado:\n" + "\n".join(f"• {d}" for d in detalle)

    @staticmethod
    async def _mantener_escribiendo(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        """Telegram borra el 'escribiendo…' a los 5 s; se renueva mientras se procesa."""
        while True:
            try:
                await context.bot.send_chat_action(chat_id, ChatAction.TYPING)
            except Exception:  # noqa: BLE001 - es solo cosmético
                pass
            await asyncio.sleep(4)

    @staticmethod
    def _armar_prompt(mensaje: Message, adjunto: Adjunto | None) -> str:
        autor = mensaje.from_user.first_name if mensaje.from_user else "Alguien"
        texto = mensaje.text or mensaje.caption or ""
        partes = [f"Mensaje de {autor}: {texto}".strip()]
        if adjunto:
            tipo = "audio" if adjunto.mime_type.startswith("audio/") else "archivo"
            partes.append(f"[Adjunta un {tipo}. ID de archivo: {adjunto.file_id}]")
            if tipo == "audio":
                partes.append("Escuchá el audio y actuá según lo que pide.")
            else:
                partes.append("Actuá según los datos extraídos del archivo.")
        return "\n".join(partes)

    @staticmethod
    async def _descargar_adjunto(mensaje: Message) -> Adjunto | None:
        if mensaje.photo:
            archivo, mime = mensaje.photo[-1], "image/jpeg"  # Mayor resolución
        elif mensaje.voice:
            archivo, mime = mensaje.voice, mensaje.voice.mime_type or "audio/ogg"
        elif mensaje.audio:
            archivo, mime = mensaje.audio, mensaje.audio.mime_type or "audio/mpeg"
        elif mensaje.document:
            archivo, mime = mensaje.document, mensaje.document.mime_type or ""
            if mime not in MIME_DOCUMENTOS:
                raise ArchivoNoSoportadoError("Solo puedo leer PDFs o imágenes 📄")
        else:
            return None

        if archivo.file_size and archivo.file_size > LIMITE_DESCARGA_BYTES:
            raise ArchivoNoSoportadoError("El archivo es muy grande (máximo 20 MB).")

        # Telegram a veces tarda o corta la conexión: se reintenta antes de rendirse.
        for intento in range(1, INTENTOS_DESCARGA + 1):
            try:
                archivo_tg = await archivo.get_file()
                datos = bytes(await archivo_tg.download_as_bytearray())
                return Adjunto(datos=datos, mime_type=mime, file_id=archivo.file_id)
            except (TimedOut, NetworkError):
                if intento == INTENTOS_DESCARGA:
                    raise
                logger.warning("Descarga de Telegram falló (intento %s); reintento.", intento)
                await asyncio.sleep(intento)
        return None  # Inalcanzable: el último intento relanza el error

    @staticmethod
    async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("Error no controlado", exc_info=context.error)


def main() -> None:
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # Evita loguear el token en URLs
    # Aviso informativo del SDK por usar AFC sin Chat (es intencional: permite cambiar de modelo).
    logging.getLogger("google_genai.models").addFilter(
        lambda registro: "not recommended" not in registro.getMessage()
    )

    settings = Settings.desde_entorno()
    base_datos = SheetsDatabase()
    # [MEJORA 3] Fail-fast: credenciales, planilla y permiso de edición se validan ANTES
    # de atender mensajes; si algo falla, el proceso termina con un error claro.
    base_datos.verificar_acceso()
    base_datos.initialize_sheets()  # Crea pestañas/encabezados si faltan
    herramientas = HerramientasPagos(base_datos)
    asistente = AsistenteGemini(settings.gemini_api_key, settings.gemini_modelos, herramientas)
    # Cada prueba gasta una consulta de la cuota diaria por modelo: solo si se pide.
    if os.getenv("GEMINI_VERIFICAR_MODELOS") == "1":
        asistente.verificar_modelos()
    else:
        logger.info("Modelos Gemini (en orden): %s", ", ".join(settings.gemini_modelos))

    iniciar_servidor_salud()
    BotPagos(settings, asistente, base_datos).construir().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

"""Lectura estructurada de boletas y comprobantes (visión + response_schema).

Etapa 1 del flujo de archivos: Gemini lee la imagen/PDF y devuelve un JSON estricto
(ResultadoBoleta: una lista de DocumentoExtraido, uno por cuota). Etapa 2: validar()
revisa cada cuota en Python. Recién entonces el
asistente conversacional recibe los datos limpios y decide si guardar en Sheets.
"""

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

from config import describir_propiedades, es_activa, resolver_propiedad

MIME_EXTRAIBLES = ("image/", "application/pdf")
FORMATO_FECHA = "%d/%m/%Y"


class TipoDocumento(str, Enum):
    FACTURA = "factura"
    COMPROBANTE_PAGO = "comprobante_pago"
    OTRO = "otro"


class DocumentoExtraido(BaseModel):
    """Esquema que Gemini está obligado a devolver.
    propiedad / servicio / monto / vencimiento / estado = mismas claves que database.Gasto."""

    tipo_documento: TipoDocumento = Field(
        description="factura/boleta a pagar, comprobante_pago de un pago ya hecho, u otro."
    )
    propiedad: str = Field(
        description="Dirección del inmueble tal como figura en el documento. Vacío si no figura."
    )
    numero_cliente: str = Field(
        description="Número de cliente, cuenta o suministro, tal como figura. Vacío si no figura."
    )
    servicio: str = Field(description="Luz, Gas, Cable, Agua, Internet, Municipal, etc.")
    monto: float | None = Field(
        description="Importe del PRIMER vencimiento o 'Total a pagar' principal, como número "
        "sin símbolos ni separadores de miles. En comprobantes: el importe pagado. "
        "null si no se puede leer con certeza."
    )
    vencimiento: str = Field(
        description="Fecha del PRIMER vencimiento en formato DD/MM/AAAA. Vacío si no figura."
    )
    estado: Literal["Pendiente", "Pagado"] = Field(
        description="Pendiente para facturas; Pagado para comprobantes de pago."
    )
    legible: bool = Field(description="false si la imagen está cortada, borrosa o es dudosa.")
    observaciones: str = Field(description="Breve: qué dato fue dudoso y por qué. Vacío si nada.")


# [PARCHE 1] Wrapper: el SDK de google-genai falla ("isinstance() arg 2 must be a type")
# si se pasa list[DocumentoExtraido] directo en response_schema. Un BaseModel con la
# lista adentro sí se acepta, y permite separar las boletas bimestrales en cuotas.
class ResultadoBoleta(BaseModel):
    """Raíz del esquema de extracción: una entrada por cuota a pagar."""

    cuotas: list[DocumentoExtraido] = Field(
        description="Un elemento por cada cuota con vencimiento propio. Boleta común o "
        "comprobante de pago: un solo elemento. Boleta bimestral en 2 cuotas: dos elementos."
    )


def instrucciones_extraccion() -> str:
    return f"""Sos un lector experto de facturas de servicios argentinas (luz, gas, cable, agua, impuestos)
y de comprobantes de pago (Ualá, Mercado Pago, bancos). Devolvé SOLO los datos del esquema.

Propiedades conocidas y sus números de cliente:
{describir_propiedades()}

REGLAS ESTRICTAS PARA FACTURAS:
1. Tomá SIEMPRE el importe y la fecha del PRIMER VENCIMIENTO (o el "Total a pagar" principal).
   Ignorá por completo el segundo vencimiento, los recargos, intereses o importes por mora.
2. Ignorá saldos anteriores, avisos de deuda, cuotas de planes de pago informativas y
   montos de consumo histórico o gráficos de consumo.
3. Escribí la fecha SIEMPRE como DD/MM/AAAA (ej. 05/11/2026). Si el año figura con 2 dígitos, completalo.
4. Boletas BIMESTRALES divididas en cuotas (ej. "Cuota 1" y "Cuota 2", cada una con su
   importe y su fecha): devolvé un elemento en "cuotas" por cada una. No confundas cuotas
   con el 2° vencimiento con recargo de una misma cuota (ese se ignora, regla 1).
   Boleta de un solo pago o comprobante: un único elemento.
5. OBLIGATORIO en boletas con cuotas: en el campo "servicio" de CADA elemento agregá el
   sufijo " - Cuota N" con el número de esa cuota, exactamente con ese formato.
   Ej.: "Agua - Cuota 1" en el primer elemento y "Agua - Cuota 2" en el segundo.
   Usá el número de cuota que figura en la boleta, no el orden en que aparece.
   Boleta de un solo pago o comprobante: el servicio SIN sufijo (ej. "Agua").

Otras reglas:
- Montos con formato argentino: "45.200,50" se devuelve como 45200.50.
- Copiá el número de cliente tal cual figura; sirve para identificar la propiedad.
- Si no podés leer un dato con certeza, dejalo vacío (o null en monto), poné legible=false
  y explicalo en observaciones. Nunca inventes ni estimes valores."""


@dataclass
class ResultadoExtraccion:
    """Datos validados listos para el asistente, más los problemas encontrados."""

    tipo_documento: str
    datos: dict
    problemas: list[str] = field(default_factory=list)

    def como_texto(self) -> str:
        """Bloque que se agrega al mensaje para el asistente conversacional."""
        bloque = [
            "[DATOS EXTRAÍDOS DEL ARCHIVO — ya validados, usalos EXACTAMENTE así]",
            json.dumps({"tipo_documento": self.tipo_documento, **self.datos}, ensure_ascii=False),
        ]
        if self.problemas:
            bloque.append("[PROBLEMAS — no guardes; preguntá solo esto]: " + "; ".join(self.problemas))
        return "\n".join(bloque)


def validar(doc: DocumentoExtraido) -> ResultadoExtraccion:
    """Controles en Python: lo que el modelo devuelva no se guarda sin pasar por acá."""
    problemas: list[str] = []

    if doc.tipo_documento is TipoDocumento.OTRO:
        problemas.append("no parece una factura ni un comprobante de pago")
    if not doc.legible:
        problemas.append(f"el archivo no se lee bien ({doc.observaciones or 'dudoso'})")

    # Propiedad: primero por número de cliente (más confiable), después por dirección.
    nombre = resolver_propiedad(doc.numero_cliente) or resolver_propiedad(doc.propiedad)
    if nombre is None:
        problemas.append("no pude identificar la propiedad")
    elif doc.tipo_documento is TipoDocumento.FACTURA and not es_activa(nombre):
        problemas.append(f"la boleta es de '{nombre}', una propiedad que ya no se usa")

    servicio = doc.servicio.strip().title()
    if not servicio:
        problemas.append("no identifiqué el servicio")

    if doc.monto is None or doc.monto <= 0:
        problemas.append("no pude leer el importe")

    vencimiento = ""
    if doc.vencimiento.strip():
        try:
            # [MEJORA 4] Sin tope de antigüedad: se aceptan comprobantes y deudas viejas.
            fecha = _normalizar_fecha(doc.vencimiento)
            vencimiento = f"{fecha:{FORMATO_FECHA}}"
        except ValueError:
            problemas.append(f"la fecha '{doc.vencimiento}' no es válida")
    # [TAREA 3] Una factura SIN fecha ya no bloquea el guardado: antes se preguntaba sin
    # guardar y, si nadie respondía, la boleta se perdía. Ahora se guarda, registrar_gasto
    # avisa "falta_vencimiento" y el asistente pregunta la fecha.

    return ResultadoExtraccion(
        tipo_documento=doc.tipo_documento.value,
        datos={
            "propiedad": nombre or "",
            "numero_cliente": doc.numero_cliente,
            "servicio": servicio,
            "monto": doc.monto,
            "vencimiento": vencimiento,
            "estado": doc.estado,
        },
        problemas=problemas,
    )


def es_extraible(mime_type: str) -> bool:
    return mime_type.startswith(MIME_EXTRAIBLES)


def _normalizar_fecha(texto: str) -> date:
    """Acepta DD/MM/AAAA y variantes comunes; siempre devuelve un date."""
    texto = texto.strip()
    for formato in (FORMATO_FECHA, "%d-%m-%Y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    raise ValueError(texto)

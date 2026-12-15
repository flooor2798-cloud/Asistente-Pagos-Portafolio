/**
 * Formato visual de la planilla del Asistente Familiar de Pagos.
 *
 * Solo cambia el ASPECTO y agrega la pestaña "Resumen". No toca datos,
 * encabezados ni el orden de columnas que usa el bot (database.py):
 *  - el bot escribe con ValueInputOption.RAW y lee valores sin formato,
 *    así que colores, formato de moneda y configuración regional no lo afectan;
 *  - el bot busca las pestañas por nombre, así que una pestaña extra no lo afecta.
 *
 * Se puede ejecutar todas las veces que quieras: siempre deja el mismo resultado.
 */

const HOJA_MES = 'Gastos_Mes_Actual';
const HOJA_HISTORICO = 'Registro_Historico';
const HOJA_RESUMEN = 'Resumen';

const PROPIEDADES = ['Casa Centro', 'Departamento Norte', 'Lote Sur']; // Las activas de propiedades.json (editá esta lista si cambian)
const ESTADOS = ['Pendiente', 'Pagado', 'Vencido']; // Igual que EstadoPago en database.py

const FORMATO_MONEDA = '"$ "#,##0.00';
const COLOR_ENCABEZADO = '#1f3864';
const COLOR_TEXTO_ENCABEZADO = '#ffffff';
const COLORES = {
  vencido: '#ea9999', // Rojo: ya venció y no está pagado
  pronto: '#fce5cd', // Naranja: vence en 3 días o menos
  pendiente: '#f4cccc', // Rojo suave
  pagado: '#d9ead3', // Verde suave
};
const DIAS_AVISO = 3; // Igual que DIAS_AVISO en bot.py

/** Agrega el menú "Asistente de Pagos" al abrir la planilla. */
function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu('Asistente de Pagos')
    .addItem('Aplicar formato', 'aplicarFormato')
    .addToUi();
}

/** Punto de entrada: aplica todo el formato. */
function aplicarFormato() {
  const libro = SpreadsheetApp.getActiveSpreadsheet();
  const mes = obtenerHoja_(libro, HOJA_MES);
  const historico = obtenerHoja_(libro, HOJA_HISTORICO);

  formatearTabla_(mes);
  formatearTabla_(historico);
  aplicarColoresPorEstado_(mes);
  aplicarListas_(mes);
  crearResumen_(libro);

  // Montos como $ 45.200,50. Seguro para el bot: escribe en RAW (no se reinterpreta).
  libro.setSpreadsheetLocale('es_AR');
  libro.toast('Formato aplicado ✔', 'Asistente de Pagos', 5);
}

// ---------- Tablas ----------

function formatearTabla_(hoja) {
  const titulos = leerTitulos_(hoja);
  const columnas = titulos.length;
  const filasDatos = hoja.getMaxRows() - 1;

  hoja.setFrozenRows(1);
  hoja.setRowHeight(1, 30);
  hoja.getRange(1, 1, 1, columnas)
    .setFontWeight('bold')
    .setFontColor(COLOR_TEXTO_ENCABEZADO)
    .setBackground(COLOR_ENCABEZADO)
    .setHorizontalAlignment('center')
    .setVerticalAlignment('middle');

  // Columnas enteras: así las filas que agrega el bot salen con el mismo formato.
  hoja.getRange(2, 1, filasDatos, columnas)
    .setHorizontalAlignment('left')
    .setFontWeight('normal');

  const centradas = ['Fecha_Carga', 'Vencimiento', 'Estado', 'Fecha_Cierre'];
  centradas
    .map((titulo) => titulos.indexOf(titulo) + 1)
    .filter((col) => col > 0)
    .forEach((col) => hoja.getRange(2, col, filasDatos, 1).setHorizontalAlignment('center'));

  const colMonto = titulos.indexOf('Monto') + 1;
  if (colMonto > 0) {
    hoja.getRange(2, colMonto, filasDatos, 1)
      .setNumberFormat(FORMATO_MONEDA)
      .setHorizontalAlignment('right');
  }

  hoja.autoResizeColumns(1, columnas);
}

/**
 * Colores por estado. Las fórmulas no usan separadores de argumentos
 * (multiplican condiciones), así funcionan igual con "," o ";".
 * Vencimiento lo guarda el bot como texto AAAA-MM-DD; Sheets lo convierte
 * solo al restarle TODAY(). Si alguien carga una fecha a mano, también sirve.
 */
function aplicarColoresPorEstado_(hoja) {
  const titulos = leerTitulos_(hoja);
  const estado = '$' + letra_(titulos, 'Estado') + '2';
  const venc = '$' + letra_(titulos, 'Vencimiento') + '2';
  const rango = hoja.getRange(2, 1, hoja.getMaxRows() - 1, titulos.length);

  const regla = (formula, color) =>
    SpreadsheetApp.newConditionalFormatRule()
      .whenFormulaSatisfied(formula)
      .setBackground(color)
      .setRanges([rango])
      .build();

  const noPagado = `(${estado}<>"Pagado")*(${venc}<>"")`;
  // El orden importa: gana la primera regla que se cumple.
  hoja.setConditionalFormatRules([
    regla(`=${noPagado}*((${venc}-TODAY())<0)`, COLORES.vencido),
    regla(`=${noPagado}*((${venc}-TODAY())<=${DIAS_AVISO})`, COLORES.pronto),
    regla(`=(${estado}="Pendiente")+(${estado}="Vencido")`, COLORES.pendiente),
    regla(`=${estado}="Pagado"`, COLORES.pagado),
  ]);
}

/** Listas desplegables en modo ADVERTENCIA: nunca bloquean lo que escribe el bot. */
function aplicarListas_(hoja) {
  const titulos = leerTitulos_(hoja);
  const filasDatos = hoja.getMaxRows() - 1;
  const lista = (titulo, valores) => {
    const col = titulos.indexOf(titulo) + 1;
    if (col === 0) return;
    hoja.getRange(2, col, filasDatos, 1).setDataValidation(
      SpreadsheetApp.newDataValidation()
        .requireValueInList(valores, true)
        .setAllowInvalid(true)
        .setHelpText(`Valores esperados: ${valores.join(', ')}`)
        .build()
    );
  };
  lista('Propiedad', PROPIEDADES);
  lista('Estado', ESTADOS);
}

// ---------- Pestaña Resumen (solo lectura: el bot nunca la usa) ----------

function crearResumen_(libro) {
  const hoja =
    libro.getSheetByName(HOJA_RESUMEN) ||
    libro.insertSheet(HOJA_RESUMEN, libro.getSheets().length); // Al final
  hoja.clear();
  hoja.clearConditionalFormatRules();

  // Columnas de Gastos_Mes_Actual (mismo orden que COLUMNAS_GASTO en database.py):
  // C = Propiedad, D = Servicio/Gasto, E = Monto, F = Vencimiento, G = Estado
  const m = `'${HOJA_MES}'!`;

  hoja.getRange('A1').setValue('Resumen de la planilla del mes').setFontSize(14).setFontWeight('bold');

  hoja.getRange('A3:C3').setValues([['Propiedad', 'Pendiente', 'Pagado']]);
  PROPIEDADES.forEach((propiedad, i) => {
    const fila = 4 + i;
    hoja.getRange(fila, 1).setValue(propiedad);
    hoja.getRange(fila, 2).setFormula(
      `=SUMIFS(${m}E:E,${m}C:C,A${fila},${m}G:G,"Pendiente")` +
        `+SUMIFS(${m}E:E,${m}C:C,A${fila},${m}G:G,"Vencido")`
    );
    hoja.getRange(fila, 3).setFormula(`=SUMIFS(${m}E:E,${m}C:C,A${fila},${m}G:G,"Pagado")`);
  });
  const filaTotal = 4 + PROPIEDADES.length;
  hoja.getRange(filaTotal, 1).setValue('Total').setFontWeight('bold');
  hoja.getRange(filaTotal, 2).setFormula(`=SUM(B4:B${filaTotal - 1})`).setFontWeight('bold');
  hoja.getRange(filaTotal, 3).setFormula(`=SUM(C4:C${filaTotal - 1})`).setFontWeight('bold');
  hoja.getRange(4, 2, PROPIEDADES.length + 1, 2).setNumberFormat(FORMATO_MONEDA);

  const filaTitulo = filaTotal + 2;
  const filaEncabezado = filaTitulo + 1;
  hoja.getRange(filaTitulo, 1).setValue('Próximos vencimientos sin pagar').setFontWeight('bold');
  hoja.getRange(filaEncabezado, 1, 1, 4).setValues([['Propiedad', 'Servicio', 'Monto', 'Vencimiento']]);
  hoja.getRange(filaEncabezado + 1, 1).setFormula(
    `=IFERROR(SORT(FILTER(${m}C2:F,${m}G2:G<>"Pagado",${m}F2:F<>""),4,TRUE),"Nada pendiente con fecha")`
  );
  hoja.getRange(filaEncabezado + 1, 3, 50, 1).setNumberFormat(FORMATO_MONEDA);

  [hoja.getRange('A3:C3'), hoja.getRange(filaEncabezado, 1, 1, 4)].forEach((r) =>
    r.setFontWeight('bold').setFontColor(COLOR_TEXTO_ENCABEZADO).setBackground(COLOR_ENCABEZADO)
  );
  hoja.setColumnWidth(1, 160);
  hoja.setColumnWidths(2, 3, 130);
}

// ---------- Utilidades ----------

function obtenerHoja_(libro, nombre) {
  const hoja = libro.getSheetByName(nombre);
  if (!hoja) throw new Error(`No existe la pestaña "${nombre}". Arrancá el bot una vez para crearla.`);
  return hoja;
}

function leerTitulos_(hoja) {
  return hoja.getRange(1, 1, 1, hoja.getLastColumn()).getValues()[0].map(String);
}

function letra_(titulos, titulo) {
  const col = titulos.indexOf(titulo) + 1;
  if (col === 0) throw new Error(`Falta la columna "${titulo}" en el encabezado.`);
  return String.fromCharCode(64 + col); // Alcanza para columnas A-Z
}

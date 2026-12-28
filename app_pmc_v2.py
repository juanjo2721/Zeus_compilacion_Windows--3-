import sqlite3
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from contextlib import closing
from datetime import datetime
from time import monotonic
from uuid import uuid4
import customtkinter as ctk
from tkinter import ttk, messagebox, simpledialog, filedialog
from pathlib import Path
from migrar_lotes_duplicados import actualizar_esquema


EMPAQUETADO = getattr(sys, 'frozen', False)
DIRECTORIO_PROGRAMA = Path(sys.executable if EMPAQUETADO else __file__).resolve().parent
NOMBRE_BASE = 'pmc_inventario_v2.db'
DB_NAME = str(DIRECTORIO_PROGRAMA / NOMBRE_BASE)
MODO_PRUEBA = not EMPAQUETADO and (DIRECTORIO_PROGRAMA / 'ZEUS_PRUEBA').is_file()
UI = {
    'fondo': '#F3F5F5', 'papel': '#FFFFFF', 'tinta': '#202726',
    'muted': '#66716D', 'borde': '#DCE2DF', 'oro': '#CFAC52',
    'oro_hover': '#BE983B', 'nav': '#202726', 'nav_hover': '#303A36',
    'verde': '#246A56', 'rojo': '#AA3B43'
}


def conectar():
    return sqlite3.connect(DB_NAME)


def normalizar_fecha(texto):
    """Devuelve la fecha como YYYY-MM-DD, el unico formato que se ordena bien como texto."""
    limpio = str(texto or '').strip().replace('/', '-')
    for formato in ('%Y-%m-%d', '%d-%m-%Y'):
        try:
            return datetime.strptime(limpio, formato).strftime('%Y-%m-%d')
        except ValueError:
            continue
    raise ValueError('Fecha no valida. Usa DD-MM-AAAA o AAAA-MM-DD, por ejemplo 21-11-2026.')


def normalizar_fechas_eventos():
    """Convierte las fechas guardadas antes de validar el formato. Las ilegibles no se tocan."""
    with closing(conectar()) as db:
        with db:
            for id_evento, fecha in db.execute('SELECT id_evento, fecha_evento FROM eventos').fetchall():
                try:
                    nueva = normalizar_fecha(fecha)
                except ValueError:
                    continue
                if nueva != fecha:
                    db.execute('UPDATE eventos SET fecha_evento=? WHERE id_evento=?', (nueva, id_evento))


def km_de_distancia(nombre):
    """Kilometros escritos en el nombre ('10K', '21,1 km'), o None si no los tiene ('NIÑOS')."""
    hallado = re.search(r'(?<![\d.,])(\d{1,3}(?:[.,]\d{1,3})?)\s?KM?(?![^\W\d_])', nombre, re.IGNORECASE)
    if not hallado:
        return None
    km = float(hallado.group(1).replace(',', '.'))
    return int(km) if km.is_integer() else km


def ficha_poseidon(conexion, id_evento):
    """Datos del evento con el formato de ficha (.json) que abre Poseidon.

    Lo que Zeus no guarda (horarios, lugar, precios) va vacio para completarlo en Poseidon.
    """
    evento = conexion.execute(
        'SELECT nombre_evento, fecha_evento FROM eventos WHERE id_evento=?', (id_evento,)).fetchone()
    if evento is None:
        raise ValueError('El evento ya no existe.')
    nombre, fecha = evento
    try:
        fecha = normalizar_fecha(fecha)
    except ValueError:
        fecha = ''
    distancias = [
        {'label': distancia, 'km': km_de_distancia(distancia), 'price': None, 'startTime': ''}
        for distancia, in conexion.execute("""SELECT d.nombre_distancia
            FROM eventos_distancias ed JOIN distancias d ON d.id_distancia=ed.id_distancia
            WHERE ed.id_evento=? ORDER BY d.nombre_distancia""", (id_evento,))
    ]
    distancias.sort(key=lambda d: -(d['km'] or 0))
    return {
        'name': nombre, 'date': fecha, 'startTime': '', 'endTime': '', 'venue': '',
        'registrationClose': '', 'kitPickup': '', 'contact': '', 'distances': distancias,
    }


def colores_cargados():
    """Colores ya usados en el stock (dorsales y numeros), sin repetir."""
    conexion = conectar()
    try:
        return [r[0] for r in conexion.execute("""
            SELECT DISTINCT UPPER(TRIM(color)) FROM rangos_stock
            WHERE color IS NOT NULL AND TRIM(color) <> '' ORDER BY 1""")]
    except sqlite3.Error:
        return []
    finally:
        conexion.close()


def consultar_totales_color(tipo='NUMERO'):
    if tipo not in ('NUMERO', 'DORSAL', 'CHIP'):
        raise ValueError('Tipo de elemento no valido.')
    with closing(conectar()) as conexion:
        return conexion.execute("""WITH stock AS (
            SELECT CASE WHEN tipo_elemento='CHIP' THEN 'SIN COLOR'
                        ELSE COALESCE(NULLIF(UPPER(TRIM(color)),''),'SIN COLOR') END AS color,
                   numero,estado FROM numeros_stock n WHERE tipo_elemento=?
                   AND NOT EXISTS (SELECT 1 FROM auditoria_lotes l
                       WHERE l.id_rango_stock=n.id_rango_stock AND l.accion='ANULAR')
        )
        SELECT color,
            SUM(estado IN ('DISPONIBLE','SOBRANTE')),
            SUM(estado='SOBRANTE'),
            COUNT(DISTINCT CASE WHEN estado IN ('DISPONIBLE','SOBRANTE') THEN numero END),
            SUM(estado='ASIGNADO'), SUM(estado='USADO'), SUM(estado='DESCARTADO'), COUNT(*)
        FROM stock GROUP BY color ORDER BY color""", (tipo,)).fetchall()


def carpeta_respaldos():
    return Path(DB_NAME).resolve().parent / 'Respaldos'


def crear_respaldo(motivo='manual', antes_de_actualizar=False):
    origen = Path(DB_NAME).resolve()
    if not origen.is_file():
        raise FileNotFoundError(f'No se encontro la base de datos: {origen}')
    carpeta = carpeta_respaldos()
    carpeta.mkdir(parents=True, exist_ok=True)
    etiqueta = ''.join(c for c in motivo if c.isascii() and (c.isalnum() or c == '_')) or 'respaldo'
    fecha = datetime.now().strftime('%Y-%m-%d_%H-%M-%S_%f')
    destino = carpeta / f'{origen.stem}_{fecha}_{etiqueta}_{uuid4().hex[:8]}.db'
    copiar_base_verificada(origen, destino, antes_de_actualizar)
    return destino


def copiar_base_verificada(origen, destino, antes_de_actualizar=False):
    descriptor, nombre_temporal = tempfile.mkstemp(prefix='.respaldo_', suffix='.tmp', dir=destino.parent)
    os.close(descriptor)
    temporal = Path(nombre_temporal)
    limite = monotonic() + 30

    def progreso(estado, pendientes, total):
        if monotonic() > limite:
            raise TimeoutError('La base esta ocupada o el respaldo demoro demasiado. Intenta de nuevo.')

    try:
        # La API de SQLite incluye los cambios confirmados del WAL.
        with closing(sqlite3.connect(origen.as_uri() + '?mode=ro', uri=True)) as fuente:
            with closing(sqlite3.connect(temporal)) as copia:
                fuente.backup(copia, pages=128, progress=progreso, sleep=0.05)
                resultado = copia.execute('PRAGMA integrity_check').fetchall()
                if resultado != [('ok',)]:
                    raise RuntimeError('La copia no supero la verificacion de integridad.')
                tablas = {r[0] for r in copia.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                necesarias = {'eventos', 'distancias', 'rangos_stock', 'numeros_stock', 'asignaciones_evento'}
                # Al iniciar todavia puede faltar: preparar_disponibilidad la crea despues.
                if not antes_de_actualizar:
                    necesarias.add('eventos_distancias')
                faltan = necesarias - tablas
                if faltan:
                    raise RuntimeError('La copia no contiene todas las tablas del inventario. '
                                       f'Faltan: {", ".join(sorted(faltan))}.')
        if temporal.stat().st_size == 0:
            raise RuntimeError('El respaldo generado esta vacio.')
        # Windows necesita un descriptor con escritura para sincronizar el archivo.
        with temporal.open('r+b') as archivo:
            os.fsync(archivo.fileno())
        os.replace(temporal, destino)
        return destino
    finally:
        temporal.unlink(missing_ok=True)


def preparar_prueba_respaldo(origen):
    origen = Path(origen).resolve(strict=True)
    if not origen.is_file() or origen.samefile(DB_NAME):
        raise ValueError('Selecciona un respaldo, no la base de datos activa.')
    raiz = Path(DB_NAME).resolve().parent / 'Pruebas de respaldo'
    raiz.mkdir(exist_ok=True)
    fecha = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    carpeta = Path(tempfile.mkdtemp(prefix=f'Zeus_prueba_{fecha}_', dir=raiz))
    try:
        copiar_base_verificada(origen, carpeta / Path(DB_NAME).name)
        if not EMPAQUETADO:
            script = Path(__file__).resolve()
            for archivo in (script, script.with_name('migrar_lotes_duplicados.py')):
                shutil.copyfile(archivo, carpeta / archivo.name)
        (carpeta / 'ZEUS_PRUEBA').touch(exist_ok=False)
    except Exception:
        shutil.rmtree(carpeta)
        raise
    return carpeta


def seleccionar_base_de_prueba(carpeta):
    global DB_NAME, MODO_PRUEBA
    carpeta = Path(carpeta).resolve(strict=True)
    raiz = (DIRECTORIO_PROGRAMA / 'Pruebas de respaldo').resolve()
    base = (carpeta / NOMBRE_BASE).resolve(strict=True)
    activa = DIRECTORIO_PROGRAMA / NOMBRE_BASE
    if (carpeta.parent != raiz or not carpeta.name.startswith('Zeus_prueba_')
            or not (carpeta / 'ZEUS_PRUEBA').is_file() or base.parent != carpeta
            or not base.is_file() or (activa.exists() and base.samefile(activa))):
        raise ValueError('La carpeta no corresponde a una copia de prueba de Zeus.')
    DB_NAME = str(base)
    MODO_PRUEBA = True


def inicializar_base_protegida():
    respaldo = crear_respaldo('antes_estructura', antes_de_actualizar=True)
    try:
        actualizar_esquema(DB_NAME)
        preparar_disponibilidad()
        normalizar_fechas_eventos()
    except Exception as exc:
        raise RuntimeError(
            f'No se pudo actualizar la estructura. No sigas operando hasta revisar el error.\n'
            f'Respaldo anterior disponible en:\n{respaldo}\n\nDetalle: {exc}'
        ) from exc
    return respaldo


def limpiar_inventario_protegido():
    with closing(conectar()) as conexion:
        with conexion:
            # Reservar la escritura para que no cambie el inventario entre copia y limpieza.
            conexion.execute('BEGIN IMMEDIATE')
            respaldo = crear_respaldo('antes_limpieza')
            for tabla in ('auditoria_lotes', 'auditoria_asignaciones', 'historial_stock_asignado',
                          'numeros_stock', 'asignaciones_evento', 'rangos_stock'):
                conexion.execute(f'DELETE FROM {tabla}')
            conexion.execute("""DELETE FROM sqlite_sequence WHERE name IN
                ('numeros_stock','rangos_stock','asignaciones_evento')""")
    return respaldo


def preparar_disponibilidad():
    conexion = conectar()
    try:
        with conexion:
            preparar_auditoria_lotes(conexion)
            conexion.execute("""CREATE TABLE IF NOT EXISTS eventos_distancias (
                id_evento_distancia INTEGER PRIMARY KEY AUTOINCREMENT,
                id_evento INTEGER NOT NULL REFERENCES eventos(id_evento),
                id_distancia INTEGER NOT NULL REFERENCES distancias(id_distancia),
                UNIQUE(id_evento, id_distancia)
            )""")
            conexion.execute("""CREATE TABLE IF NOT EXISTS auditoria_asignaciones (
                id_cambio INTEGER PRIMARY KEY, accion TEXT NOT NULL,
                motivo TEXT NOT NULL, detalle_json TEXT NOT NULL,
                respaldo TEXT NOT NULL, fecha TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            conexion.execute("""CREATE TABLE IF NOT EXISTS historial_stock_asignado (
                id_asignacion INTEGER NOT NULL, id_numero_stock INTEGER NOT NULL,
                id_rango_stock INTEGER NOT NULL,
                PRIMARY KEY(id_asignacion, id_numero_stock)
            )""")
            conexion.execute("""INSERT OR IGNORE INTO historial_stock_asignado
                SELECT id_asignacion, id_numero_stock, id_rango_stock
                FROM numeros_stock WHERE id_asignacion IS NOT NULL""")
            conexion.execute('DROP VIEW IF EXISTS vista_disponibilidad_stock')
            conexion.execute("""CREATE VIEW vista_disponibilidad_stock AS
                WITH bloques AS (
                    SELECT id_rango_stock, tipo_elemento, color, estado, numero,
                        numero - ROW_NUMBER() OVER (
                            PARTITION BY id_rango_stock, tipo_elemento, color, estado
                            ORDER BY numero) AS grupo
                    FROM numeros_stock
                    WHERE tipo_elemento = 'NUMERO'
                      AND estado IN ('DISPONIBLE', 'SOBRANTE')
                )
                SELECT id_rango_stock, tipo_elemento, color, estado,
                    MIN(numero) AS desde, MAX(numero) AS hasta, COUNT(*) AS cantidad
                FROM bloques
                GROUP BY id_rango_stock, tipo_elemento, color, estado, grupo
            """)
    finally:
        conexion.close()


HOJAS_INVENTARIO = (('Números', 'NUMERO'), ('Chips', 'CHIP'), ('Dorsales', 'DORSAL'))


def consultar_inventario_bloques(conexion, tipo):
    """Agrupa todo el stock cargado de un tipo en bloques consecutivos."""
    return conexion.execute("""
        WITH unidades AS (
            SELECT n.id_rango_stock, COALESCE(n.color, '') AS color, n.estado,
                   n.id_asignacion, n.numero,
                   n.numero - ROW_NUMBER() OVER (
                       PARTITION BY n.id_rango_stock, COALESCE(n.color, ''), n.estado,
                                    COALESCE(n.id_asignacion, -1)
                       ORDER BY n.numero) AS grupo
            FROM numeros_stock n
            WHERE n.tipo_elemento = ?
        )
        SELECT u.id_rango_stock, u.color, u.estado, MIN(u.numero), MAX(u.numero), COUNT(*),
               COALESCE(e.nombre_evento, ''), COALESCE(r.observacion, ''), COALESCE(r.fecha_carga, '')
        FROM unidades u
        LEFT JOIN rangos_stock r ON r.id_rango_stock = u.id_rango_stock
        LEFT JOIN asignaciones_evento a ON a.id_asignacion = u.id_asignacion
        LEFT JOIN eventos e ON e.id_evento = a.id_evento
        GROUP BY u.id_rango_stock, u.color, u.estado, u.id_asignacion, u.grupo
        ORDER BY u.color, MIN(u.numero), u.id_rango_stock
    """, (tipo,)).fetchall()


def exportar_inventario_xlsx(archivo):
    """Guarda el inventario completo en un Excel con una hoja por tipo de producto."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    columnas = ['Lote', 'Color', 'Estado', 'Desde', 'Hasta', 'Cantidad',
                'Evento asignado', 'Observacion del lote', 'Fecha de carga']
    anchos = [8, 14, 13, 10, 10, 10, 28, 32, 19]

    with closing(conectar()) as conexion:
        datos = {hoja: consultar_inventario_bloques(conexion, tipo) for hoja, tipo in HOJAS_INVENTARIO}

    libro = Workbook()
    libro.remove(libro.active)
    encabezado = Font(bold=True, color='FFFFFF')
    relleno = PatternFill('solid', fgColor='246A56')
    cantidades = {}
    for hoja, filas in datos.items():
        ws = libro.create_sheet(hoja)
        ws.append(columnas)
        for celda in ws[1]:
            celda.font = encabezado
            celda.fill = relleno
        for fila in filas:
            ws.append(fila)
            for celda in ws[ws.max_row]:
                # Texto que empieza con "=" se guarda como texto, nunca como formula.
                if isinstance(celda.value, str) and celda.value.startswith('='):
                    celda.data_type = 's'
        total = sum(fila[5] for fila in filas)
        cantidades[hoja] = total
        ws.append([])
        ws.append(['Total', None, None, None, None, total])
        ws.cell(ws.max_row, 1).font = Font(bold=True)
        ws.cell(ws.max_row, 6).font = Font(bold=True)
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = f'A1:{get_column_letter(len(columnas))}{max(len(filas) + 1, 1)}'
        for i, ancho in enumerate(anchos, start=1):
            ws.column_dimensions[get_column_letter(i)].width = ancho
    libro.save(archivo)
    return cantidades


def preparar_auditoria_lotes(conexion):
    conexion.execute("""CREATE TABLE IF NOT EXISTS auditoria_lotes (
        id_cambio INTEGER PRIMARY KEY AUTOINCREMENT,
        id_rango_stock INTEGER NOT NULL,
        accion TEXT NOT NULL CHECK(accion IN ('CORREGIR','ANULAR')),
        motivo TEXT NOT NULL, antes_json TEXT NOT NULL, despues_json TEXT NOT NULL,
        respaldo TEXT NOT NULL, fecha TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conexion.execute('CREATE INDEX IF NOT EXISTS idx_auditoria_lote ON auditoria_lotes(id_rango_stock)')
    conexion.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_lote_anulado
        ON auditoria_lotes(id_rango_stock) WHERE accion='ANULAR'""")


def leer_lote(conexion, id_lote):
    cursor = conexion.execute("""SELECT id_rango_stock,tipo_elemento,numero_desde,numero_hasta,
        color,estado,observacion,fecha_carga FROM rangos_stock WHERE id_rango_stock=?""", (id_lote,))
    fila = cursor.fetchone()
    if fila is None:
        raise ValueError('No existe el lote seleccionado.')
    return dict(zip([c[0] for c in cursor.description], fila))


def validar_lote_editable(conexion, lote, permitir_canceladas=False):
    ident = lote['id_rango_stock']
    if conexion.execute("SELECT 1 FROM auditoria_lotes WHERE id_rango_stock=? AND accion='ANULAR'", (ident,)).fetchone():
        raise ValueError('Esta carga ya fue anulada. Se conserva solo para consulta.')
    if conexion.execute("""SELECT 1 FROM historial_stock_asignado h
        LEFT JOIN numeros_stock n ON n.id_numero_stock=h.id_numero_stock
        LEFT JOIN asignaciones_evento a ON a.id_asignacion=h.id_asignacion
        WHERE (h.id_rango_stock=? OR n.id_rango_stock=?)
          AND (?=0 OR COALESCE(a.estado,'')<>'CANCELADO') LIMIT 1""",
        (ident, ident, int(permitir_canceladas))).fetchone():
        if permitir_canceladas:
            raise ValueError('Hay asignaciones vigentes o sin estado comprobable. No se puede dividir.')
        raise ValueError('El lote tiene historial de asignaciones, incluso si fueron canceladas. No se puede corregir ni anular.')
    resumen = conexion.execute("""SELECT COUNT(*), MIN(numero), MAX(numero),
        SUM(estado <> 'DISPONIBLE' OR id_asignacion IS NOT NULL OR tipo_elemento <> ?
            OR COALESCE(color,'') <> COALESCE(?,'')), COUNT(DISTINCT numero)
        FROM numeros_stock WHERE id_rango_stock=?""",
        (lote['tipo_elemento'],lote['color'],ident)).fetchone()
    if (resumen[:3] != (lote['numero_hasta']-lote['numero_desde']+1,lote['numero_desde'],lote['numero_hasta'])
            or resumen[3] or resumen[4] != resumen[0]):
        raise ValueError('El lote no esta completo y sin movimientos en estado DISPONIBLE. No se modificara.')
    # Las asignaciones antiguas sin vinculos no permiten identificar un lote con certeza.
    ambiguo = conexion.execute("""SELECT 1 FROM asignaciones_evento a
        WHERE a.tipo_elemento=? AND UPPER(TRIM(COALESCE(a.color,'')))=UPPER(TRIM(COALESCE(?,'')))
          AND a.numero_desde<=? AND a.numero_hasta>=?
          AND NOT EXISTS (SELECT 1 FROM historial_stock_asignado h WHERE h.id_asignacion=a.id_asignacion)
        LIMIT 1""",(lote['tipo_elemento'],lote['color'],lote['numero_hasta'],lote['numero_desde'])).fetchone()
    if ambiguo:
        raise ValueError('Hay asignaciones antiguas coincidentes sin lote identificado. Requiere revision antes de modificar esta carga.')


def buscar_cruces_lote(conexion, id_lote, tipo, desde, hasta, color):
    return conexion.execute("""SELECT r.id_rango_stock,r.numero_desde,r.numero_hasta
        FROM rangos_stock r WHERE r.id_rango_stock<>? AND r.tipo_elemento=?
          AND UPPER(TRIM(COALESCE(r.color,'')))=UPPER(TRIM(COALESCE(?,'')))
          AND r.numero_desde<=? AND r.numero_hasta>=?
          AND NOT EXISTS (SELECT 1 FROM auditoria_lotes l
              WHERE l.id_rango_stock=r.id_rango_stock AND l.accion='ANULAR')
        ORDER BY r.id_rango_stock""", (id_lote,tipo,color,hasta,desde)).fetchall()


def modificar_lote(id_lote, accion, motivo, esperado, desde=None, hasta=None,
                   color=None, observacion='', cruces_autorizados=()):
    if accion not in ('CORREGIR','ANULAR') or not motivo.strip():
        raise ValueError('La accion debe ser valida y el motivo es obligatorio.')
    with closing(conectar()) as conexion:
        with conexion:
            conexion.execute('BEGIN IMMEDIATE')
            antes = leer_lote(conexion,id_lote)
            if antes != esperado:
                raise ValueError('El lote cambio desde que abriste el detalle. Volve a abrirlo antes de continuar.')
            validar_lote_editable(conexion,antes)
            despues = dict(antes)
            if accion == 'CORREGIR':
                if not isinstance(desde,int) or not isinstance(hasta,int) or desde < 1 or hasta < desde:
                    raise ValueError('El rango debe ser numerico, positivo y Desde no puede superar Hasta.')
                color = None if antes['tipo_elemento']=='CHIP' else (color or '').strip().upper()
                if antes['tipo_elemento'] != 'CHIP' and not color:
                    raise ValueError('Los dorsales y numeros requieren un color.')
                cruces = buscar_cruces_lote(conexion,id_lote,antes['tipo_elemento'],desde,hasta,color)
                if cruces and list(cruces_autorizados) != cruces:
                    raise ValueError('Existen cruces nuevos o no autorizados. Volve a revisar la propuesta.')
                despues.update(numero_desde=desde,numero_hasta=hasta,color=color,observacion=observacion.strip())
                if (all(despues[k] == antes[k] for k in ('numero_desde','numero_hasta','color'))
                        and (antes['observacion'] or '') == observacion.strip()):
                    raise ValueError('No cambiaste ningun dato de la carga.')
            else:
                despues['estado'] = 'DESCARTADO'
            respaldo = crear_respaldo('antes_' + accion.lower() + '_lote')
            if accion == 'CORREGIR':
                conexion.execute('DELETE FROM numeros_stock WHERE id_rango_stock=? AND (numero<? OR numero>?)',(id_lote,desde,hasta))
                conexion.execute('UPDATE numeros_stock SET color=?,observacion=? WHERE id_rango_stock=?',
                    (color,observacion.strip(),id_lote))
                existentes = {r[0] for r in conexion.execute('SELECT numero FROM numeros_stock WHERE id_rango_stock=?',(id_lote,))}
                conexion.executemany("""INSERT INTO numeros_stock
                    (id_rango_stock,tipo_elemento,numero,color,estado,observacion)
                    VALUES(?,?,?,?,'DISPONIBLE',?)""", ((id_lote,antes['tipo_elemento'],n,color,observacion.strip())
                    for n in range(desde,hasta+1) if n not in existentes))
                conexion.execute('UPDATE rangos_stock SET numero_desde=?,numero_hasta=?,color=?,observacion=? WHERE id_rango_stock=?',
                    (desde,hasta,color,observacion.strip(),id_lote))
            else:
                conexion.execute("UPDATE numeros_stock SET estado='DESCARTADO' WHERE id_rango_stock=?",(id_lote,))
                conexion.execute("UPDATE rangos_stock SET estado='DESCARTADO' WHERE id_rango_stock=?",(id_lote,))
            conexion.execute("""INSERT INTO auditoria_lotes
                (id_rango_stock,accion,motivo,antes_json,despues_json,respaldo) VALUES(?,?,?,?,?,?)""",
                (id_lote,accion,motivo.strip(),json.dumps(antes),json.dumps(despues),str(respaldo)))
    return respaldo


def leer_tramos(texto):
    tramos = []
    for linea in texto.splitlines():
        if not linea.strip():
            continue
        coincidencia = re.fullmatch(r'([0-9]+)\s*[-\u2013]\s*([0-9]+)', linea.strip())
        if not coincidencia:
            raise ValueError('Escribi un tramo por linea, con formato desde-hasta.')
        desde, hasta = map(int, coincidencia.groups())
        if not 1 <= desde <= hasta <= 2**63 - 1:
            raise ValueError('Cada tramo debe tener numeros positivos y un fin igual o mayor al inicio.')
        tramos.append((desde, hasta))
    tramos.sort()
    if len(tramos) < 2:
        raise ValueError('Para dividir la carga, ingresa al menos dos tramos.')
    if any(hasta >= siguiente for (_, hasta), (siguiente, _) in zip(tramos, tramos[1:])):
        raise ValueError('Los tramos no pueden superponerse ni repetirse.')
    return tramos


def cruces_de_tramos(conexion, lote, tramos):
    return [(desde, hasta, *otro)
            for desde, hasta in tramos
            for otro in buscar_cruces_lote(conexion, lote['id_rango_stock'],
                lote['tipo_elemento'], desde, hasta, lote['color'])]


def tramos_retirados(inicio, fin, tramos):
    cursor = inicio
    for desde, hasta in tramos:
        if hasta < cursor:
            continue
        if desde > fin:
            break
        if desde > cursor:
            yield cursor, desde - 1
        cursor = max(cursor, hasta + 1)
    if cursor <= fin:
        yield cursor, fin


def dividir_lote(id_lote, motivo, esperado, texto_tramos, cruces_autorizados=()):
    tramos = leer_tramos(texto_tramos)
    if not motivo.strip():
        raise ValueError('Escribi el motivo de la operacion.')
    with closing(conectar()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        antes = leer_lote(db, id_lote)
        if antes != esperado:
            raise ValueError('El lote cambio. Volve a abrir el detalle.')
        validar_lote_editable(db, antes, permitir_canceladas=True)
        cruces = cruces_de_tramos(db, antes, tramos)
        if cruces and cruces != list(cruces_autorizados):
            raise ValueError('Existen cruces nuevos o no autorizados. Volve a revisar la propuesta.')
        respaldo = crear_respaldo('antes_dividir_lote')
        tipo, color, observacion = (antes[k] for k in ('tipo_elemento', 'color', 'observacion'))
        for desde, hasta in tramos_retirados(antes['numero_desde'], antes['numero_hasta'], tramos):
            retirado = db.execute("""INSERT INTO rangos_stock
                (tipo_elemento,numero_desde,numero_hasta,color,estado,observacion,fecha_carga)
                VALUES (?,?,?,?,'DESCARTADO',?,?)""",
                (tipo, desde, hasta, color, observacion, antes['fecha_carga'])).lastrowid
            # Mantener el ID de cada unidad para que sus asignaciones anteriores sigan consultables.
            db.execute("""UPDATE numeros_stock SET id_rango_stock=?, estado='DESCARTADO'
                WHERE id_rango_stock=? AND numero BETWEEN ? AND ?""",
                (retirado, id_lote, desde, hasta))
            db.execute("""INSERT INTO auditoria_lotes
                (id_rango_stock,accion,motivo,antes_json,despues_json,respaldo)
                VALUES (?,'ANULAR',?,?,?,?)""", (retirado, motivo.strip(),
                json.dumps(antes), json.dumps(leer_lote(db, retirado)), str(respaldo)))
        nuevos = []
        for i, (desde, hasta) in enumerate(tramos):
            destino = id_lote
            if i:
                destino = db.execute("""INSERT INTO rangos_stock
                    (tipo_elemento,numero_desde,numero_hasta,color,estado,observacion,fecha_carga)
                    VALUES (?,?,?,?,'DISPONIBLE',?,?)""",
                    (tipo, desde, hasta, color, observacion, antes['fecha_carga'])).lastrowid
                db.execute("""UPDATE numeros_stock SET id_rango_stock=?
                    WHERE id_rango_stock=? AND numero BETWEEN ? AND ?""",
                    (destino, id_lote, desde, hasta))
            else:
                db.execute('UPDATE rangos_stock SET numero_desde=?,numero_hasta=? WHERE id_rango_stock=?',
                           (desde, hasta, id_lote))
            existentes = {r[0] for r in db.execute("""SELECT numero FROM numeros_stock
                WHERE id_rango_stock=? AND numero BETWEEN ? AND ?""", (destino, desde, hasta))}
            db.executemany("""INSERT INTO numeros_stock
                (id_rango_stock,tipo_elemento,numero,color,estado,observacion)
                VALUES (?,?,?,?,'DISPONIBLE',?)""",
                ((destino, tipo, n, color, observacion) for n in range(desde, hasta + 1)
                 if n not in existentes))
            nuevos.append(leer_lote(db, destino))
        for lote in nuevos:
            db.execute("""INSERT INTO auditoria_lotes
                (id_rango_stock,accion,motivo,antes_json,despues_json,respaldo)
                VALUES (?,'CORREGIR',?,?,?,?)""", (lote['id_rango_stock'], motivo.strip(),
                json.dumps(antes), json.dumps(dict(lote, tramos=nuevos)), str(respaldo)))
    return respaldo


def planificar_stock(conexion, color, cantidad, id_evento=None):
    if not color.strip() or cantidad <= 0:
        raise ValueError('Ingresa un color y una cantidad mayor a cero.')
    filas = conexion.execute("""
        WITH candidatos AS (
            SELECT n.id_numero_stock, n.id_rango_stock, n.numero, n.estado,
                ROW_NUMBER() OVER (PARTITION BY n.numero ORDER BY
                    CASE n.estado WHEN 'SOBRANTE' THEN 0 ELSE 1 END,
                    n.id_rango_stock, n.id_numero_stock) AS opcion
            FROM numeros_stock n
            WHERE n.tipo_elemento = 'NUMERO'
              AND UPPER(TRIM(n.color)) = UPPER(TRIM(?))
              AND n.estado IN ('DISPONIBLE', 'SOBRANTE')
              AND NOT EXISTS (
                  SELECT 1 FROM asignaciones_evento a
                  WHERE a.id_evento = ? AND a.tipo_elemento = 'NUMERO'
                    AND a.estado <> 'CANCELADO'
                    AND n.numero BETWEEN a.numero_desde AND a.numero_hasta)
        )
        SELECT id_numero_stock, id_rango_stock, numero, estado, COUNT(*) OVER ()
        FROM candidatos WHERE opcion = 1 ORDER BY numero LIMIT ?
    """, (color, id_evento, cantidad)).fetchall()
    bloques = []
    for ident, lote, numero, estado, _ in filas:
        if (bloques and bloques[-1]['lote'] == lote
                and bloques[-1]['estado'] == estado and bloques[-1]['hasta'] + 1 == numero):
            bloques[-1]['hasta'] = numero
            bloques[-1]['cantidad'] += 1
            bloques[-1]['ids'].append(ident)
        else:
            bloques.append(dict(lote=lote, desde=numero, hasta=numero,
                                cantidad=1, estado=estado, ids=[ident]))
    return dict(total=filas[0][4] if filas else 0, bloques=bloques,
                cantidad=len(filas), color=color.strip().upper())


def guardar_plan(conexion, id_evento, id_distancia, plan, observacion):
    if not plan['bloques'] or plan['cantidad'] <= 0:
        raise ValueError('El plan esta vacio.')
    with conexion:
        conexion.execute('BEGIN IMMEDIATE')
        if not conexion.execute("""SELECT 1 FROM eventos_distancias
            WHERE id_evento = ? AND id_distancia = ?""", (id_evento, id_distancia)).fetchone():
            raise ValueError('La distancia no pertenece al evento.')
        for bloque in plan['bloques']:
            desde, hasta = bloque['desde'], bloque['hasta']
            if conexion.execute("""SELECT 1 FROM asignaciones_evento
                WHERE id_evento = ? AND tipo_elemento = 'NUMERO' AND estado <> 'CANCELADO'
                  AND numero_desde <= ? AND numero_hasta >= ?""",
                (id_evento, hasta, desde)).fetchone():
                raise ValueError(f'El evento ya tiene numeros entre {desde} y {hasta}. Volve a buscar.')
            reales = conexion.execute("""SELECT id_numero_stock FROM numeros_stock
                WHERE id_rango_stock = ? AND numero BETWEEN ? AND ?
                  AND tipo_elemento = 'NUMERO' AND UPPER(TRIM(color)) = ?
                  AND estado IN ('DISPONIBLE', 'SOBRANTE') ORDER BY numero""",
                (bloque['lote'], desde, hasta, plan['color'])).fetchall()
            if [fila[0] for fila in reales] != bloque['ids']:
                raise ValueError('El stock cambio desde la vista previa. Volve a buscar.')
            ident = conexion.execute("""INSERT INTO asignaciones_evento
                (id_evento,id_distancia,tipo_elemento,color,numero_desde,numero_hasta,
                 cantidad,estado,observacion) VALUES (?,?,'NUMERO',?,?,?,?,'ASIGNADO',?)""",
                (id_evento,id_distancia,plan['color'],desde,hasta,bloque['cantidad'],observacion)).lastrowid
            # Conservar el origen antes de reemplazar el vinculo de un sobrante.
            conexion.execute("""INSERT OR IGNORE INTO historial_stock_asignado
                SELECT id_asignacion,id_numero_stock,id_rango_stock FROM numeros_stock
                WHERE id_asignacion IS NOT NULL AND id_rango_stock = ?
                  AND numero BETWEEN ? AND ?""", (bloque['lote'], desde, hasta))
            conexion.executemany("""UPDATE numeros_stock
                SET estado='ASIGNADO', id_asignacion=?, observacion=?
                WHERE id_numero_stock=?""", [(ident,observacion,n) for n in bloque['ids']])
            conexion.executemany('INSERT INTO historial_stock_asignado VALUES (?,?,?)',
                [(ident,n,bloque['lote']) for n in bloque['ids']])


def plan_cambio_asignaciones(db, accion, evento, distancia, desde, hasta, solo_id=None):
    if accion not in ('CANCELAR', 'USAR_SOBRANTES') or not 0 < desde <= hasta <= 2**63 - 1:
        raise ValueError('Ingresa un rango positivo y ordenado.')
    estado = 'ASIGNADO' if accion == 'CANCELAR' else 'SOBRANTE'
    cabeceras = db.execute("""SELECT id_asignacion, numero_desde, numero_hasta,
            cantidad, estado, color, observacion, fecha_asignacion
        FROM asignaciones_evento
        WHERE id_evento=? AND id_distancia=? AND tipo_elemento='NUMERO' AND estado=?
          AND numero_desde<=? AND numero_hasta>=?
          AND (? IS NULL OR id_asignacion=?)
        ORDER BY numero_desde,id_asignacion""",
        (evento, distancia, estado, hasta, desde, solo_id, solo_id)).fetchall()
    plan = []
    for cabecera in cabeceras:
        ident, inicio, fin, cantidad = cabecera[:4]
        filas = db.execute("""SELECT id_numero_stock, numero, id_rango_stock, estado
            FROM numeros_stock WHERE id_asignacion=? AND tipo_elemento='NUMERO'
            ORDER BY numero,id_numero_stock""", (ident,)).fetchall()
        if accion == 'CANCELAR' and (
            len(filas) != cantidad or cantidad != fin-inicio+1
            or any(numero != inicio+i or est != estado
                   for i, (_, numero, _, est) in enumerate(filas))
        ):
            raise ValueError(f'La asignacion #{ident} no coincide con su stock. No se hizo ningun cambio.')
        seleccion = [fila for fila in filas
                     if max(desde, inicio) <= fila[1] <= min(hasta, fin) and fila[3] == estado]
        if seleccion:
            plan.append((cabecera, filas, seleccion))
    return plan


def aplicar_cambio_asignaciones(accion, evento, distancia, desde, hasta, motivo, esperado, solo_id=None):
    if not motivo.strip() or not esperado:
        raise ValueError('Se necesita un motivo y al menos un numero para cambiar.')
    motivo = motivo.strip()
    with closing(conectar()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        plan = plan_cambio_asignaciones(db, accion, evento, distancia, desde, hasta, solo_id)
        if plan != esperado:
            raise ValueError('Las asignaciones cambiaron desde la vista previa. Revisa de nuevo.')
        respaldo = crear_respaldo('antes_' + accion.lower())
        # Ultima asignacion que dejo cada numero como sobrante: al anular, vuelve a ella.
        origen_sobrante = dict(db.execute("""SELECT h.id_numero_stock, MAX(h.id_asignacion)
            FROM historial_stock_asignado h JOIN asignaciones_evento a ON a.id_asignacion=h.id_asignacion
            WHERE a.estado='SOBRANTE' GROUP BY h.id_numero_stock""")) if accion == 'CANCELAR' else {}
        detalle = []
        for cabecera, filas, seleccion in plan:
            ident, inicio, fin, cantidad, _, color, observacion, fecha = cabecera
            nuevos = []
            db.executemany('INSERT OR IGNORE INTO historial_stock_asignado VALUES (?,?,?)',
                           ((ident, stock, lote) for stock, _, lote, _ in filas))
            if accion == 'CANCELAR':
                primero, ultimo = seleccion[0][1], seleccion[-1][1]
                for a, b in ((inicio, primero-1), (ultimo+1, fin)):
                    if a > b:
                        continue
                    nuevo = db.execute("""INSERT INTO asignaciones_evento
                        (id_evento,id_distancia,tipo_elemento,color,numero_desde,numero_hasta,
                         cantidad,estado,observacion,fecha_asignacion)
                        VALUES (?,?,'NUMERO',?,?,?,?,'ASIGNADO',?,?)""",
                        (evento, distancia, color, a, b, b-a+1, observacion, fecha)).lastrowid
                    tramo = [(stock, lote) for stock, n, lote, _ in filas if a <= n <= b]
                    db.executemany('UPDATE numeros_stock SET id_asignacion=? WHERE id_numero_stock=?',
                                   ((nuevo, stock) for stock, _ in tramo))
                    db.executemany('INSERT INTO historial_stock_asignado VALUES (?,?,?)',
                                   ((nuevo, stock, lote) for stock, lote in tramo))
                    db.executemany('DELETE FROM historial_stock_asignado WHERE id_asignacion=? AND id_numero_stock=?',
                                   ((ident, stock) for stock, _ in tramo))
                    nuevos.append((nuevo, a, b))
                db.execute("""UPDATE asignaciones_evento SET estado='CANCELADO',
                    numero_desde=?,numero_hasta=?,cantidad=? WHERE id_asignacion=?""",
                    (primero, ultimo, len(seleccion), ident))
                db.executemany("""UPDATE numeros_stock SET estado=?, id_asignacion=?,
                    observacion=? WHERE id_numero_stock=?""",
                    (('SOBRANTE' if stock in origen_sobrante else 'DISPONIBLE', origen_sobrante.get(stock),
                      'Devuelto por anulacion: ' + motivo, stock) for stock, _, _, _ in seleccion))
            else:
                db.executemany("""UPDATE numeros_stock SET estado='USADO', observacion=?
                    WHERE id_numero_stock=?""",
                    (('Sobrante utilizado: ' + motivo, stock) for stock, _, _, _ in seleccion))
                if (len(filas) == cantidad and len({fila[1] for fila in filas}) == cantidad
                        and all(inicio <= fila[1] <= fin for fila in filas)
                        and all(est == 'USADO' or (est == 'SOBRANTE' and desde <= n <= hasta)
                                for _, n, _, est in filas)):
                    db.execute("UPDATE asignaciones_evento SET estado='USADO' WHERE id_asignacion=?", (ident,))
            detalle.append(dict(antes=cabecera, modificados=seleccion, tramos_activos=nuevos))
        db.execute("""INSERT INTO auditoria_asignaciones (accion,motivo,detalle_json,respaldo)
            VALUES (?,?,?,?)""",
            (accion, motivo, json.dumps(dict(evento=evento, distancia=distancia, cambios=detalle)), str(respaldo)))
    return sum(len(seleccion) for _, _, seleccion in plan), respaldo


class AppPMC(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.inicio_correcto = False

        self.title("Zeus | COPIA DE PRUEBA" if MODO_PRUEBA else "Zeus | Cronos - Inventario")
        self.geometry("1350x720")
        self.resizable(True, True)

        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("blue")

        try:
            inicializar_base_protegida()
        except Exception as exc:
            traceback.print_exc()
            self.withdraw()
            try:
                messagebox.showerror('Inicio detenido',
                    f'No se abrira el inventario para proteger tus datos.\n\n{exc}', parent=self)
            finally:
                self.destroy()
            return
        self.configurar_estilo()
        self.minsize(960, 600)
        self.geometry(f"{min(1280, self.winfo_screenwidth() - 80)}x{min(780, self.winfo_screenheight() - 100)}")
        self.crear_layout()
        self.mostrar_inicio()
        self.inicio_correcto = True

    def crear_layout(self):
        self.configure(fg_color=UI['fondo'])
        self.menu = ctk.CTkFrame(self, width=208, corner_radius=0, fg_color=UI['nav'])
        self.menu.pack(side="left", fill="y")
        self.menu.pack_propagate(False)
        self.contenido = ctk.CTkFrame(self, corner_radius=0, fg_color=UI['fondo'])
        self.contenido.pack(side="right", fill="both", expand=True)
        marca = ctk.CTkFrame(self.menu, fg_color='transparent')
        marca.pack(fill='x', padx=22, pady=(30, 24))
        ctk.CTkLabel(marca, text='Z', width=40, height=40, corner_radius=6,
                     fg_color=UI['oro'], text_color=UI['tinta'], font=('Segoe UI', 24, 'bold')).pack(anchor='w')
        ctk.CTkLabel(marca, text='ZEUS', font=('Segoe UI', 28, 'bold'), text_color='#FFFFFF').pack(anchor='w', pady=(10, 0))
        ctk.CTkLabel(marca, text='CRONOS / INVENTARIO', font=('Segoe UI', 10), text_color='#BBC7C0').pack(anchor='w')
        ctk.CTkFrame(self.menu, height=1, fg_color='#455047').pack(fill='x', padx=22, pady=(0, 20))
        self.nav_botones = {}
        for texto, comando in [
            ("Inicio", self.mostrar_inicio),
            ('Inventario', self.mostrar_disponibilidad),
            ('Eventos', self.mostrar_eventos),
            ('Asignaciones', self.mostrar_asignaciones),
            ('Seguridad', self.mostrar_seguridad)
        ]:
            boton = ctk.CTkButton(self.menu, text=texto, height=42, anchor='w',
                fg_color='transparent', hover_color=UI['nav_hover'], text_color='#DCE4DF',
                font=('Segoe UI', 14), command=comando)
            boton.pack(fill='x', padx=16, pady=3)
            self.nav_botones[texto] = boton
        pie = ctk.CTkFrame(self.menu, fg_color='transparent')
        pie.pack(side='bottom', fill='x', padx=22, pady=20)
        ctk.CTkLabel(pie, text='PMC · Operación local', text_color='#BBC7C0', font=('Segoe UI', 11)).pack(anchor='w')
        ctk.CTkButton(pie, text='Salir', height=32, anchor='w', fg_color='transparent',
                     hover_color=UI['nav_hover'], text_color='#FFFFFF', command=self.destroy).pack(fill='x', pady=(10, 0))

    def configurar_estilo(self):
        tema = ctk.ThemeManager.theme
        tema['CTkToplevel'].update(fg_color=UI['fondo'])
        tema['CTkLabel'].update(text_color=UI['tinta'])
        tema['CTkButton'].update(fg_color=UI['oro'], hover_color=UI['oro_hover'],
                                text_color=UI['tinta'], corner_radius=6)
        tema['CTkOptionMenu'].update(fg_color=UI['nav'], button_color=UI['verde'],
                                   button_hover_color=UI['nav_hover'])
        tema['CTkCheckBox'].update(fg_color=UI['verde'], hover_color=UI['verde'])
        tema['CTkEntry'].update(border_color=UI['borde'])
        estilo = ttk.Style(self)
        estilo.theme_use('clam')
        estilo.configure('Zeus.Treeview', background=UI['papel'], fieldbackground=UI['papel'],
                         foreground=UI['tinta'], rowheight=36, borderwidth=0, font=('Segoe UI', 11))
        estilo.configure('Zeus.Treeview.Heading', background='#E8EDEA', foreground=UI['muted'],
                         font=('Segoe UI', 10, 'bold'), padding=(12, 12), relief='flat')
        estilo.map('Zeus.Treeview', background=[('selected', '#D6E7DF')], foreground=[('selected', UI['tinta'])])

    def activar_seccion(self, nombre):
        self.seccion_actual = nombre
        for texto, boton in self.nav_botones.items():
            activo = texto == nombre
            boton.configure(fg_color=UI['oro'] if activo else 'transparent',
                            text_color=UI['tinta'] if activo else '#DCE4DF')

    def crear_acciones(self, acciones):
        barra = ctk.CTkFrame(self.contenido, fg_color='transparent')
        barra.pack(fill='x', padx=28, pady=(0, 12))
        for i, (texto, comando) in enumerate(acciones):
            ctk.CTkButton(barra, text=texto, command=comando, height=35,
                fg_color=UI['oro'] if i == 0 else UI['papel'], text_color=UI['tinta'],
                hover_color=UI['oro_hover'] if i == 0 else '#E4EBE6',
                border_width=0 if i == 0 else 1, border_color=UI['borde']
            ).grid(row=i // 3, column=i % 3, padx=(0, 8), pady=(0, 8), sticky='ew')
        for columna in range(3):
            barra.grid_columnconfigure(columna, weight=1, uniform='acciones')

    def crear_pestanas_stock(self, seleccion):
        self.crear_acciones([('Cargar stock', self.abrir_cargar_stock),
                             ('Buscar por cantidad', self.abrir_buscar_disponibilidad),
                             ('Exportar disponibilidad', self.exportar_disponibilidad)])
        vistas = {'Disponibilidad': self.mostrar_disponibilidad, 'Lotes cargados': self.mostrar_stock,
                  'Totales por color': self.mostrar_totales}
        tabs = ctk.CTkSegmentedButton(self.contenido, values=list(vistas),
            selected_color=UI['verde'], selected_hover_color=UI['verde'],
            command=lambda valor: vistas[valor]())
        tabs.set(seleccion)
        tabs.pack(anchor='w', padx=28, pady=(0, 4))

    def limpiar_contenido(self):
        for widget in self.contenido.winfo_children():
            widget.destroy()

    def crear_titulo(self, titulo, subtitulo=""):
        cabecera = ctk.CTkFrame(self.contenido, fg_color='transparent')
        cabecera.pack(fill='x', padx=28, pady=(24, 0))
        ctk.CTkLabel(cabecera, text='CRONOS  /  ZEUS', font=('Segoe UI', 10, 'bold'),
                     text_color=UI['muted']).pack(side='left')
        ctk.CTkLabel(cabecera, text='COPIA DE PRUEBA' if MODO_PRUEBA else '●  Local · SQLite',
                     font=('Segoe UI', 11, 'bold' if MODO_PRUEBA else 'normal'),
                     text_color=UI['rojo'] if MODO_PRUEBA else UI['verde']).pack(side='right')
        ctk.CTkLabel(
            self.contenido,
            text=titulo,
            font=("Segoe UI", 28, "bold"), text_color=UI['tinta']
        ).pack(anchor="w", padx=28, pady=(8, 2))

        if subtitulo:
            ctk.CTkLabel(
                self.contenido,
                text=subtitulo,
                font=("Segoe UI", 13), text_color=UI['muted'], wraplength=680, justify='left'
            ).pack(anchor="w", padx=28, pady=(0, 18))

    def crear_tabla(self, columnas, datos):
        herramientas = ctk.CTkFrame(self.contenido, fg_color='transparent')
        herramientas.pack(fill='x', padx=28, pady=(8, 8))
        filtro = ctk.CTkEntry(herramientas, placeholder_text='Filtrar registros...', width=280, height=34)
        filtro.pack(side='left')
        cuenta = ctk.CTkLabel(herramientas, text='', text_color=UI['muted'], font=('Segoe UI', 12))
        cuenta.pack(side='right')
        frame = ctk.CTkFrame(self.contenido, fg_color=UI['papel'], corner_radius=6)
        frame.pack(fill="both", expand=True, padx=28, pady=(0, 24))
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(0, weight=1)
        tabla = ttk.Treeview(frame, columns=columnas, show="headings", style='Zeus.Treeview')
        tabla.tag_configure('par', background='#F5F8F6')
        tabla.tag_configure('impar', background=UI['papel'])
        for columna in columnas:
            ancho = (220 if columna in ('Evento', 'Observacion', 'Distancias')
                     else 155 if 'Fecha' in columna or columna == 'Total registrado' else 115)
            tabla.heading(columna, text=columna)
            tabla.column(columna, anchor='w', width=ancho, minwidth=90, stretch=False)
        scroll_y = ttk.Scrollbar(frame, orient="vertical", command=tabla.yview)
        scroll_x = ttk.Scrollbar(frame, orient="horizontal", command=tabla.xview)
        tabla.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
        tabla.grid(row=0, column=0, sticky='nsew', padx=(1, 0), pady=(1, 0))
        scroll_y.grid(row=0, column=1, sticky='ns')
        scroll_x.grid(row=1, column=0, sticky='ew')
        vacio = ctk.CTkLabel(frame, text='No hay registros para mostrar.', text_color=UI['muted'])
        orden = {'columna': None, 'desc': False}

        def renderizar(*_):
            texto = filtro.get().strip().casefold()
            filas = [fila for fila in datos if texto in ' '.join('' if v is None else str(v) for v in fila).casefold()]
            if orden['columna'] is not None:
                indice = columnas.index(orden['columna'])
                def clave(fila):
                    valor = fila[indice]
                    if isinstance(valor, (int, float)):
                        return (0, valor)
                    return (1, str(valor or '').casefold())
                filas.sort(key=clave, reverse=orden['desc'])
            tabla.delete(*tabla.get_children())
            for i, fila in enumerate(filas):
                tabla.insert('', 'end', values=fila, tags=('par' if i % 2 else 'impar',))
            cuenta.configure(text=f'{len(filas):,} de {len(datos):,} registros')
            if filas:
                vacio.place_forget()
            else:
                vacio.place(relx=0.5, rely=0.5, anchor='center')

        def ordenar(columna):
            orden['desc'] = not orden['desc'] if orden['columna'] == columna else False
            orden['columna'] = columna
            renderizar()

        for columna in columnas:
            tabla.heading(columna, command=lambda c=columna: ordenar(c))
        filtro.bind('<KeyRelease>', renderizar)
        renderizar()
        return tabla

    def mostrar_inicio(self):
        self.activar_seccion('Inicio')
        self.limpiar_contenido()
        self.crear_titulo(
            "Resumen de inventario",
            "Inventario de dorsales, chips y números para tus próximos eventos."
        )
        area = ctk.CTkScrollableFrame(self.contenido, fg_color='transparent')
        area.pack(fill='both', expand=True, padx=22, pady=(0, 16))
        with closing(conectar()) as db:
            listos, sobrantes = db.execute("""SELECT
                COALESCE(SUM(estado IN ('DISPONIBLE','SOBRANTE')),0),
                COALESCE(SUM(estado='SOBRANTE'),0) FROM numeros_stock
                WHERE tipo_elemento='NUMERO'""").fetchone()
            lotes = db.execute("""SELECT COUNT(*) FROM rangos_stock r WHERE NOT EXISTS
                (SELECT 1 FROM auditoria_lotes l WHERE l.id_rango_stock=r.id_rango_stock AND l.accion='ANULAR')""").fetchone()[0]
            activas = db.execute("SELECT COUNT(*) FROM asignaciones_evento WHERE estado='ASIGNADO'").fetchone()[0]
            proximos = db.execute("""SELECT nombre_evento,fecha_evento FROM eventos
                WHERE date(fecha_evento) >= date('now','localtime') ORDER BY fecha_evento LIMIT 4""").fetchall()
        metricas = ctk.CTkFrame(area, fg_color='transparent')
        metricas.pack(fill='x', pady=(0, 20))
        for i, (titulo, valor, nota) in enumerate([
            ('Números listos', listos, 'Unidades físicas disponibles'),
            ('Sobrantes', sobrantes, 'Incluidos en números listos'),
            ('Lotes cargados', lotes, 'Dorsales, chips y números'),
            ('Asignaciones activas', activas, 'Bloques reservados para eventos')
        ]):
            metricas.grid_columnconfigure(i % 2, weight=1, uniform='metricas')
            bloque = ctk.CTkFrame(metricas, fg_color=UI['papel'], corner_radius=6, border_width=1, border_color=UI['borde'])
            bloque.grid(row=i // 2, column=i % 2, sticky='ew', padx=(0, 10), pady=(0, 10))
            ctk.CTkLabel(bloque, text=titulo, font=('Segoe UI', 12), text_color=UI['muted']).pack(anchor='w', padx=18, pady=(12, 0))
            ctk.CTkLabel(bloque, text=f'{valor:,}', font=('Segoe UI', 30, 'bold'), text_color=UI['tinta']).pack(anchor='w', padx=18)
            ctk.CTkLabel(bloque, text=nota, font=('Segoe UI', 11), text_color=UI['muted']).pack(anchor='w', padx=18, pady=(0, 12))
        ctk.CTkLabel(area, text='Acciones frecuentes', font=('Segoe UI', 18, 'bold'), text_color=UI['tinta']).pack(anchor='w', pady=(0, 10))
        acciones = ctk.CTkFrame(area, fg_color='transparent')
        acciones.pack(fill='x', pady=(0, 20))
        for i, (texto, comando) in enumerate([
            ('Cargar stock', self.abrir_cargar_stock),
            ('Asignar por cantidad', self.abrir_asignar_por_cantidad),
            ('Consultar inventario', self.mostrar_disponibilidad)
        ]):
            acciones.grid_columnconfigure(i, weight=1, uniform='rapidas')
            ctk.CTkButton(acciones, text=texto, height=40, command=comando).grid(row=0, column=i, sticky='ew', padx=(0, 10))
        ctk.CTkLabel(area, text='Próximos eventos', font=('Segoe UI', 18, 'bold'), text_color=UI['tinta']).pack(anchor='w', pady=(0, 8))
        if not proximos:
            ctk.CTkLabel(area, text='No hay eventos próximos registrados.', text_color=UI['muted']).pack(anchor='w')
        for nombre, fecha in proximos:
            fila = ctk.CTkFrame(area, fg_color='transparent')
            fila.pack(fill='x', pady=3)
            ctk.CTkLabel(fila, text=nombre, text_color=UI['tinta'], font=('Segoe UI', 13)).pack(side='left')
            ctk.CTkLabel(fila, text=fecha, text_color=UI['verde'], font=('Segoe UI', 12)).pack(side='right', padx=14)

    def mostrar_eventos(self):
        self.activar_seccion('Eventos')
        self.limpiar_contenido()
        self.crear_titulo('Eventos y distancias', 'Organizá las carreras y las distancias habilitadas para cada evento.')
        self.crear_acciones([('Crear evento', self.abrir_crear_evento),
                             ('Crear distancia', self.abrir_crear_distancia),
                             ('Vincular distancia', self.abrir_asignar_distancia_evento),
                             ('Exportar a Poseidon', self.abrir_exportar_poseidon)])
        with closing(conectar()) as db:
            filas = db.execute("""SELECT e.id_evento,e.nombre_evento,e.fecha_evento,
                COALESCE(GROUP_CONCAT(d.nombre_distancia, ', '),'Sin distancias')
                FROM eventos e LEFT JOIN eventos_distancias ed ON ed.id_evento=e.id_evento
                LEFT JOIN distancias d ON d.id_distancia=ed.id_distancia
                GROUP BY e.id_evento ORDER BY e.fecha_evento DESC,e.nombre_evento""").fetchall()
        self.crear_tabla(['ID','Evento','Fecha','Distancias'], filas)

    def mostrar_seguridad(self):
        self.activar_seccion('Seguridad')
        self.limpiar_contenido()
        self.crear_titulo('Respaldo y seguridad', 'Copias verificadas para proteger el inventario de Zeus.')
        acciones = [('Crear respaldo', self.crear_respaldo_manual),
                    ('Abrir carpeta', self.abrir_carpeta_respaldos)]
        if not MODO_PRUEBA:
            acciones.append(('Probar un respaldo', self.probar_respaldo))
        acciones.append(('Actualizar', self.mostrar_seguridad))
        self.crear_acciones(acciones)
        area = ctk.CTkScrollableFrame(self.contenido, fg_color='transparent')
        area.pack(fill='both', expand=True, padx=22, pady=(0, 20))
        try:
            copias = sorted(carpeta_respaldos().glob('*.db'), key=lambda p: p.stat().st_mtime, reverse=True)
            detalle = (f'{len(copias)} copias guardadas\nÚltima copia: '
                       + datetime.fromtimestamp(copias[0].stat().st_mtime).strftime('%d/%m/%Y %H:%M')
                       if copias else 'Todavía no hay copias guardadas en esta carpeta.')
        except OSError as exc:
            detalle = f'No se pudo consultar la carpeta: {exc}'
        for titulo, texto in [('Respaldos locales', detalle), ('Carpeta de respaldos', str(carpeta_respaldos())),
                              ('Base de datos activa', str(Path(DB_NAME).resolve()))]:
            ctk.CTkLabel(area, text=titulo, text_color=UI['tinta'], font=('Segoe UI', 17, 'bold')).pack(anchor='w', pady=(16, 5))
            etiqueta = ctk.CTkLabel(area, text=texto, text_color=UI['muted'], justify='left', wraplength=650)
            etiqueta.pack(anchor='w')
            etiqueta.bind('<Configure>', lambda e, label=etiqueta: label.configure(wraplength=max(200, area.winfo_width() - 40)))
        ctk.CTkFrame(area, height=1, fg_color=UI['borde']).pack(fill='x', pady=(28, 16))
        ctk.CTkLabel(area, text='Mantenimiento', text_color=UI['rojo'], font=('Segoe UI', 17, 'bold')).pack(anchor='w')
        ctk.CTkLabel(area, text='Vacía stock y asignaciones. Conserva eventos y distancias. Requiere confirmación y respaldo previo.',
                     wraplength=650, justify='left', text_color=UI['muted']).pack(anchor='w', pady=(6, 12))
        ctk.CTkButton(area, text='Limpiar base de datos', command=self.limpiar_base,
            fg_color=UI['papel'], text_color=UI['rojo'], border_color=UI['rojo'],
            border_width=1, hover_color='#F8E8E8', height=36).pack(anchor='w')

    def abrir_exportar_poseidon(self):
        with closing(conectar()) as db:
            eventos = db.execute("""SELECT id_evento, nombre_evento FROM eventos
                ORDER BY fecha_evento DESC, nombre_evento""").fetchall()
        if not eventos:
            messagebox.showinfo('Exportar a Poseidon', 'Primero crea un evento.', parent=self)
            return
        ventana = ctk.CTkToplevel(self)
        ventana.title('Exportar a Poseidon')
        ventana.geometry('460x260')
        ventana.transient(self)
        ventana.grab_set()

        opciones = {f'#{ident} - {nombre}': ident for ident, nombre in eventos}
        seleccion = ctk.StringVar(value=next(iter(opciones)))
        ctk.CTkLabel(ventana, text='Evento', font=('Arial', 16, 'bold')).pack(pady=(20, 8))
        ctk.CTkOptionMenu(ventana, variable=seleccion, values=list(opciones), width=370).pack(pady=8)
        ctk.CTkLabel(ventana, wraplength=380, text=(
            'Guarda la ficha con el nombre, la fecha y las distancias. '
            'En Poseidon completas horarios, lugar y precios.')).pack(pady=8)

        def guardar():
            id_evento = opciones[seleccion.get()]
            archivo = filedialog.asksaveasfilename(
                parent=ventana, title='Guardar ficha para Poseidon',
                defaultextension='.json', filetypes=[('Ficha de Poseidon', '*.json')],
                initialfile=f'ficha_poseidon_evento_{id_evento}.json'
            )
            if not archivo:
                return
            try:
                with closing(conectar()) as db:
                    ficha = ficha_poseidon(db, id_evento)
                Path(archivo).write_text(json.dumps(ficha, ensure_ascii=False, indent=2), encoding='utf-8')
            except (OSError, ValueError, sqlite3.Error) as exc:
                messagebox.showerror('No se pudo exportar', str(exc), parent=ventana)
                return
            avisos = []
            if not ficha['date']:
                avisos.append('La fecha guardada en Zeus no es valida: completala en Poseidon.')
            if not ficha['distances']:
                avisos.append('El evento no tiene distancias vinculadas.')
            sin_km = [d['label'] for d in ficha['distances'] if d['km'] is None]
            if sin_km:
                avisos.append('Completa los km en Poseidon para: ' + ', '.join(sin_km) + '.')
            messagebox.showinfo('Ficha guardada', '\n\n'.join(
                [archivo, 'Abrila en Poseidon con el boton Cargar ficha.'] + avisos), parent=ventana)
            ventana.destroy()

        ctk.CTkButton(ventana, text='Guardar ficha', command=guardar).pack(pady=10)

    def abrir_crear_evento(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Crear evento")
        ventana.geometry("420x300")
        ventana.resizable(False, False)
        ventana.grab_set()

        ctk.CTkLabel(
            ventana,
            text="Crear evento",
            font=("Arial", 18, "bold")
        ).pack(pady=(25, 15))

        ctk.CTkLabel(ventana, text="Nombre del evento:").pack(pady=(5, 5))
        entrada_nombre = ctk.CTkEntry(ventana, width=280)
        entrada_nombre.pack(pady=5)

        ctk.CTkLabel(ventana, text="Fecha del evento (DD-MM-AAAA):").pack(pady=(10, 5))
        entrada_fecha = ctk.CTkEntry(ventana, width=280)
        entrada_fecha.pack(pady=5)

        def guardar():
            nombre = entrada_nombre.get().strip().upper()
            fecha = entrada_fecha.get().strip()

            if not nombre or not fecha:
                messagebox.showerror("Error", "Completa el nombre y la fecha.", parent=ventana)
                return
            try:
                fecha = normalizar_fecha(fecha)
            except ValueError as exc:
                messagebox.showerror("Error", str(exc), parent=ventana)
                return

            resultado = self.crear_evento(nombre, fecha)
            messagebox.showinfo("Resultado", resultado)
            ventana.destroy()
            self.mostrar_eventos()

        ctk.CTkButton(
            ventana,
            text="Guardar evento",
            command=guardar
        ).pack(pady=25)

    def crear_evento(self, nombre, fecha):
        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT id_evento
        FROM eventos
        WHERE UPPER(nombre_evento) = UPPER(?)
        """, (nombre,))

        existe = cursor.fetchone()

        if existe:
            conexion.close()
            return "Ese evento ya existe."

        cursor.execute("""
        INSERT INTO eventos (nombre_evento, fecha_evento)
        VALUES (?, ?)
        """, (nombre, fecha))

        conexion.commit()
        conexion.close()

        return "Evento creado correctamente."

    def abrir_crear_distancia(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Crear distancia")
        ventana.geometry("390x240")
        ventana.resizable(False, False)
        ventana.grab_set()

        ctk.CTkLabel(
            ventana,
            text="Crear distancia",
            font=("Arial", 18, "bold")
        ).pack(pady=(25, 15))

        ctk.CTkLabel(ventana, text="Nombre de la distancia:").pack(pady=(5, 5))
        entrada_nombre = ctk.CTkEntry(ventana, width=240)
        entrada_nombre.pack(pady=5)

        def guardar():
            nombre = entrada_nombre.get().strip().upper()

            if not nombre:
                messagebox.showerror("Error", "Completa el nombre de la distancia.")
                return

            resultado = self.crear_distancia(nombre)
            messagebox.showinfo("Resultado", resultado)
            ventana.destroy()
            self.mostrar_eventos()

        ctk.CTkButton(
            ventana,
            text="Guardar distancia",
            command=guardar
        ).pack(pady=25)

    def crear_distancia(self, nombre):
        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT id_distancia
        FROM distancias
        WHERE UPPER(nombre_distancia) = UPPER(?)
        """, (nombre,))

        existe = cursor.fetchone()

        if existe:
            conexion.close()
            return "Esa distancia ya existe."

        cursor.execute("""
        INSERT INTO distancias (nombre_distancia)
        VALUES (?)
        """, (nombre,))

        conexion.commit()
        conexion.close()

        return "Distancia creada correctamente."

    def abrir_asignar_distancia_evento(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Asignar distancia a evento")
        ventana.geometry("450x320")
        ventana.resizable(False, False)
        ventana.grab_set()

        eventos = self.obtener_eventos()
        distancias = self.obtener_distancias()

        if not eventos:
            messagebox.showerror("Error", "Primero debes crear al menos un evento.")
            ventana.destroy()
            return

        if not distancias:
            messagebox.showerror("Error", "Primero debes crear al menos una distancia.")
            ventana.destroy()
            return

        ctk.CTkLabel(
            ventana,
            text="Asignar distancia a evento",
            font=("Arial", 18, "bold")
        ).pack(pady=(25, 15))

        evento_var = ctk.StringVar(value=eventos[0])
        distancia_var = ctk.StringVar(value=distancias[0])

        ctk.CTkLabel(ventana, text="Evento:").pack(pady=(5, 5))
        ctk.CTkOptionMenu(
            ventana,
            variable=evento_var,
            values=eventos,
            width=300
        ).pack(pady=5)

        ctk.CTkLabel(ventana, text="Distancia:").pack(pady=(15, 5))
        ctk.CTkOptionMenu(
            ventana,
            variable=distancia_var,
            values=distancias,
            width=300
        ).pack(pady=5)

        def guardar():
            resultado = self.asignar_distancia_evento(
                evento_var.get(),
                distancia_var.get()
            )

            messagebox.showinfo("Resultado", resultado)
            ventana.destroy()
            self.mostrar_eventos()

        ctk.CTkButton(
            ventana,
            text="Guardar relacion",
            command=guardar
        ).pack(pady=30)

    def asignar_distancia_evento(self, evento, distancia):
        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT id_evento
        FROM eventos
        WHERE nombre_evento = ?
        """, (evento,))

        evento_encontrado = cursor.fetchone()

        if evento_encontrado is None:
            conexion.close()
            return "No se encontro el evento seleccionado."

        id_evento = evento_encontrado[0]

        cursor.execute("""
        SELECT id_distancia
        FROM distancias
        WHERE nombre_distancia = ?
        """, (distancia,))

        distancia_encontrada = cursor.fetchone()

        if distancia_encontrada is None:
            conexion.close()
            return "No se encontro la distancia seleccionada."

        id_distancia = distancia_encontrada[0]

        cursor.execute("""
        SELECT id_evento_distancia
        FROM eventos_distancias
        WHERE id_evento = ?
            AND id_distancia = ?
        """, (id_evento, id_distancia))

        existe = cursor.fetchone()

        if existe:
            conexion.close()
            return "Esa distancia ya esta asignada a ese evento."

        cursor.execute("""
        INSERT INTO eventos_distancias (id_evento, id_distancia)
        VALUES (?, ?)
        """, (id_evento, id_distancia))

        conexion.commit()
        conexion.close()

        return "Distancia asignada al evento correctamente."

    def obtener_eventos(self):
        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT nombre_evento
        FROM eventos
        ORDER BY nombre_evento
        """)

        datos = [fila[0] for fila in cursor.fetchall()]
        conexion.close()

        return datos

    def obtener_distancias(self):
        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT nombre_distancia
        FROM distancias
        ORDER BY nombre_distancia
        """)

        datos = [fila[0] for fila in cursor.fetchall()]
        conexion.close()

        return datos

    def obtener_distancias_por_evento(self, evento):
        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT d.nombre_distancia
        FROM eventos_distancias ed
        INNER JOIN eventos e
            ON ed.id_evento = e.id_evento
        INNER JOIN distancias d
            ON ed.id_distancia = d.id_distancia
        WHERE e.nombre_evento = ?
        ORDER BY d.nombre_distancia
        """, (evento,))

        datos = [fila[0] for fila in cursor.fetchall()]
        conexion.close()

        return datos

    def abrir_cargar_stock(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Cargar stock")
        ventana.geometry("460x560")
        ventana.resizable(False, False)
        ventana.grab_set()

        ctk.CTkLabel(
            ventana,
            text="Cargar stock",
            font=("Arial", 18, "bold")
        ).pack(pady=(25, 15))

        tipo_var = ctk.StringVar(value="NUMERO")

        ctk.CTkLabel(ventana, text="Tipo de elemento:").pack(pady=(5, 5))
        ctk.CTkOptionMenu(
            ventana,
            variable=tipo_var,
            values=["DORSAL", "CHIP", "NUMERO"],
            command=lambda valor: cambiar_tipo(valor)
        ).pack(pady=5)

        ctk.CTkLabel(ventana, text="Numero desde:").pack(pady=(10, 5))
        entrada_desde = ctk.CTkEntry(ventana, width=240)
        entrada_desde.pack(pady=5)

        ctk.CTkLabel(ventana, text="Numero hasta:").pack(pady=(10, 5))
        entrada_hasta = ctk.CTkEntry(ventana, width=240)
        entrada_hasta.pack(pady=5)

        ctk.CTkLabel(ventana, text="Color:").pack(pady=(10, 5))
        nuevo_color = "+ Nuevo color..."
        colores = colores_cargados()
        color_var = ctk.StringVar(value=colores[0] if colores else nuevo_color)
        ultimo_color = [color_var.get()]

        def elegir_color(valor):
            if valor != nuevo_color:
                ultimo_color[0] = valor
                return
            texto = simpledialog.askstring(
                "Nuevo color", "Nombre del nuevo color:", parent=ventana)
            texto = (texto or "").strip().upper()
            if not texto:
                color_var.set(ultimo_color[0])
                return
            if texto not in colores:
                colores.append(texto)
                colores.sort()
                menu_color.configure(values=colores + [nuevo_color])
            color_var.set(texto)
            ultimo_color[0] = texto

        menu_color = ctk.CTkOptionMenu(
            ventana,
            variable=color_var,
            values=colores + [nuevo_color],
            command=elegir_color,
            width=240
        )
        menu_color.pack(pady=5)

        def cambiar_tipo(valor):
            menu_color.configure(state="disabled" if valor == "CHIP" else "normal")

        ctk.CTkLabel(ventana, text="Observacion:").pack(pady=(10, 5))
        entrada_obs = ctk.CTkEntry(ventana, width=300)
        entrada_obs.pack(pady=5)

        def guardar():
            try:
                desde = int(entrada_desde.get())
                hasta = int(entrada_hasta.get())
            except ValueError:
                messagebox.showerror("Error", "Desde y hasta deben ser numericos.")
                return

            tipo = tipo_var.get()
            color = color_var.get().strip().upper()
            if color == nuevo_color.upper():
                color = ""
            observacion = entrada_obs.get().strip()

            if desde > hasta:
                messagebox.showerror("Error", "El numero desde no puede ser mayor al numero hasta.")
                return

            if tipo in ["DORSAL", "NUMERO"] and not color:
                messagebox.showerror("Error", "DORSAL y NUMERO requieren color.")
                return

            if tipo == "CHIP":
                color = None

            resultado = self.cargar_stock(tipo, desde, hasta, color, observacion)
            messagebox.showinfo("Resultado", resultado)
            ventana.destroy()
            self.mostrar_stock()

        ctk.CTkButton(
            ventana,
            text="Guardar stock",
            command=guardar
        ).pack(pady=25)

    def cargar_stock(self, tipo, desde, hasta, color, observacion):
        """Registra siempre un lote físico separado; avisa antes de aceptar cruces."""
        conexion = conectar()
        try:
            cursor = conexion.cursor()
            cursor.execute("""
                SELECT id_rango_stock, numero_desde, numero_hasta
                FROM rangos_stock r
                WHERE tipo_elemento = ?
                  AND (color = ? OR (color IS NULL AND ? IS NULL))
                  AND numero_desde <= ? AND numero_hasta >= ?
                  AND NOT EXISTS (SELECT 1 FROM auditoria_lotes l
                      WHERE l.id_rango_stock=r.id_rango_stock AND l.accion='ANULAR')
                ORDER BY id_rango_stock
            """, (tipo, color, color, hasta, desde))
            conflictos = cursor.fetchall()
            if conflictos:
                detalle = "\n".join(
                    f"Lote #{ident}: {inicio} al {fin} "
                    f"(coinciden {max(desde, inicio)} al {min(hasta, fin)})"
                    for ident, inicio, fin in conflictos
                )
                respuesta = messagebox.askyesno(
                    "Autorizar rangos superpuestos",
                    f"ATENCIÓN: este rango comparte números con otro lote.\n\n"
                    f"Nuevo: {desde} al {hasta} ({tipo}, {color or 'SIN COLOR'})\n\n"
                    f"{detalle}\n\n"
                    "¿Autorizar el registro como un LOTE FÍSICO INDEPENDIENTE?",
                    icon="warning"
                )
                if not respuesta:
                    return "Carga cancelada: no se modificó el inventario."

            cursor.execute("""
                INSERT INTO rangos_stock
                    (tipo_elemento, numero_desde, numero_hasta, color, estado, observacion)
                VALUES (?, ?, ?, ?, 'DISPONIBLE', ?)
            """, (tipo, desde, hasta, color, observacion))
            id_rango = cursor.lastrowid
            cursor.executemany("""
                INSERT INTO numeros_stock
                    (id_rango_stock, tipo_elemento, numero, color, estado, observacion)
                VALUES (?, ?, ?, ?, 'DISPONIBLE', ?)
            """, ((id_rango, tipo, n, color, observacion)
                  for n in range(desde, hasta + 1)))
            conexion.commit()
            return (f"Lote #{id_rango} cargado correctamente: "
                    f"{hasta - desde + 1} unidades físicas."
                    + ("\nLa superposición fue autorizada." if conflictos else ""))
        except sqlite3.Error as exc:
            conexion.rollback()
            return f"Error al cargar el lote: {exc}"
        finally:
            conexion.close()

    def mostrar_stock(self):
        self.activar_seccion('Inventario')
        self.limpiar_contenido()
        self.crear_titulo(
            "Stock cargado",
            "Rangos fisicos cargados en el sistema."
        )
        self.crear_pestanas_stock('Lotes cargados')
        acciones_lote = ctk.CTkFrame(self.contenido, fg_color='transparent')
        acciones_lote.pack(fill='x', padx=28, pady=(10, 0))

        def abrir_seleccionado(_=None):
            seleccion = tabla.selection()
            if not seleccion:
                messagebox.showinfo('Seleccionar lote', 'Selecciona una fila para ver el detalle del lote.', parent=self)
                return
            self.abrir_detalle_lote(int(tabla.item(seleccion[0], 'values')[0]))

        ctk.CTkButton(acciones_lote, text='Detalle / corregir lote', height=34,
                     command=abrir_seleccionado).pack(side='left')

        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT
            id_rango_stock,
            tipo_elemento,
            numero_desde,
            numero_hasta,
            COALESCE(color, ''),
            CASE WHEN EXISTS (SELECT 1 FROM auditoria_lotes l
                WHERE l.id_rango_stock=r.id_rango_stock AND l.accion='ANULAR')
                THEN 'ANULADO' ELSE estado END,
            COALESCE(observacion, ''),
            fecha_carga
        FROM rangos_stock r
        ORDER BY tipo_elemento, color, numero_desde
        """)

        datos = cursor.fetchall()
        conexion.close()

        columnas = [
            "ID", "Tipo", "Desde", "Hasta", "Color",
            "Estado", "Observacion", "Fecha carga"
        ]

        tabla = self.crear_tabla(columnas, datos)
        tabla.bind('<Double-1>', abrir_seleccionado)

    def abrir_detalle_lote(self, id_lote):
        try:
            with closing(conectar()) as db:
                lote = leer_lote(db,id_lote)
                estados = db.execute('SELECT estado,COUNT(*) FROM numeros_stock WHERE id_rango_stock=? GROUP BY estado',(id_lote,)).fetchall()
                movimientos = db.execute("""SELECT a.id_asignacion,e.nombre_evento,d.nombre_distancia,
                    a.numero_desde,a.numero_hasta,COUNT(DISTINCT h.id_numero_stock),a.estado
                    FROM historial_stock_asignado h JOIN asignaciones_evento a ON a.id_asignacion=h.id_asignacion
                    JOIN eventos e ON e.id_evento=a.id_evento JOIN distancias d ON d.id_distancia=a.id_distancia
                    LEFT JOIN numeros_stock n ON n.id_numero_stock=h.id_numero_stock
                    WHERE h.id_rango_stock=? OR n.id_rango_stock=?
                    GROUP BY a.id_asignacion ORDER BY a.id_asignacion DESC""",(id_lote,id_lote)).fetchall()
                cambios = db.execute('SELECT accion,motivo,fecha,antes_json,despues_json FROM auditoria_lotes WHERE id_rango_stock=? ORDER BY id_cambio DESC',(id_lote,)).fetchall()
                try:
                    validar_lote_editable(db,lote)
                    bloqueo = ''
                except ValueError as exc:
                    bloqueo = str(exc)
                try:
                    validar_lote_editable(db,lote,permitir_canceladas=True)
                    bloqueo_division = ''
                except ValueError as exc:
                    bloqueo_division = str(exc)
        except (ValueError,sqlite3.Error) as exc:
            messagebox.showerror('No se pudo abrir el lote',str(exc),parent=self)
            return
        ventana = ctk.CTkToplevel(self)
        ventana.title(f'Zeus | Lote #{id_lote}')
        ventana.geometry(f'900x{min(760,self.winfo_screenheight()-110)}')
        ventana.transient(self)
        ventana.grab_set()
        panel = ctk.CTkScrollableFrame(ventana,fg_color=UI['fondo'])
        panel.pack(fill='both',expand=True,padx=12,pady=12)
        ctk.CTkLabel(panel,text=f"Lote #{id_lote} · {lote['tipo_elemento']}",font=('Segoe UI',24,'bold')).pack(anchor='w',padx=12,pady=(10,6))
        anulado = any(c[0]=='ANULAR' for c in cambios)
        texto = (f"Rango: {lote['numero_desde']} al {lote['numero_hasta']}  |  Color: {lote['color'] or 'SIN COLOR'}\n"
                 f"Carga: {lote['fecha_carga']}  |  Estado de la carga: {'ANULADA' if anulado else lote['estado']}\n"
                 f"Observacion: {lote['observacion'] or 'Sin observacion'}")
        ctk.CTkLabel(panel,text=texto,justify='left',wraplength=790,text_color=UI['muted']).pack(anchor='w',padx=12,pady=(0,12))
        ctk.CTkLabel(panel,text='Unidades por estado',font=('Segoe UI',17,'bold')).pack(anchor='w',padx=12)
        ctk.CTkLabel(panel,text='  |  '.join(f'{estado}: {n:,}' for estado,n in estados) or 'Sin unidades',
            wraplength=790,justify='left').pack(anchor='w',padx=12,pady=(4,12))
        botones = ctk.CTkFrame(panel,fg_color='transparent')
        botones.pack(fill='x',padx=12,pady=10)

        def formulario(accion):
            ventana.destroy()
            self.abrir_modificar_lote(lote,accion)

        estado_boton = 'disabled' if bloqueo else 'normal'
        ctk.CTkButton(botones,text='Corregir carga',command=lambda: formulario('CORREGIR'),state=estado_boton).pack(side='left',padx=(0,10))
        ctk.CTkButton(botones,text='Dividir en tramos',command=lambda: formulario('DIVIDIR'),
            state='disabled' if bloqueo_division else 'normal').pack(side='left',padx=(0,10))
        ctk.CTkButton(botones,text='Anular carga',command=lambda: formulario('ANULAR'),state=estado_boton,
            fg_color=UI['papel'],border_width=1,border_color=UI['rojo'],text_color=UI['rojo'],hover_color='#F8E8E8').pack(side='left')
        estado_edicion = bloqueo or 'Sin asignaciones ni uso. Se permite corregir o anular con motivo y respaldo.'
        if bloqueo and not bloqueo_division:
            estado_edicion = 'Las asignaciones del lote fueron canceladas. Solo se permite dividirlo, conservando su historial.'
        ctk.CTkLabel(panel,text=estado_edicion,
            justify='left',wraplength=790,text_color=UI['rojo'] if bloqueo else UI['verde']).pack(anchor='w',padx=12,pady=(0,12))
        ctk.CTkLabel(panel,text='Asignaciones del lote',font=('Segoe UI',17,'bold')).pack(anchor='w',padx=12,pady=(8,6))
        marco = ctk.CTkFrame(panel,fg_color='transparent')
        marco.pack(fill='x',padx=12)
        marco.grid_columnconfigure(0,weight=1)
        tabla = ttk.Treeview(marco,columns=('id','evento','distancia','desde','hasta','cantidad','estado'),show='headings',height=4,style='Zeus.Treeview')
        for col in tabla['columns']:
            tabla.heading(col,text=col.title())
            tabla.column(col,width=180 if col=='evento' else 100,minwidth=80,stretch=False)
        for fila in movimientos:
            tabla.insert('','end',values=fila)
        sy = ttk.Scrollbar(marco,orient='vertical',command=tabla.yview)
        sx = ttk.Scrollbar(marco,orient='horizontal',command=tabla.xview)
        tabla.configure(yscrollcommand=sy.set,xscrollcommand=sx.set)
        tabla.grid(row=0,column=0,sticky='nsew')
        sy.grid(row=0,column=1,sticky='ns')
        sx.grid(row=1,column=0,sticky='ew')
        if not movimientos:
            ctk.CTkLabel(panel,text='Sin asignaciones vinculadas a este lote.',text_color=UI['muted']).pack(anchor='w',padx=12,pady=6)
        ctk.CTkLabel(panel,text='Historial de cambios',font=('Segoe UI',17,'bold')).pack(anchor='w',padx=12,pady=(18,6))
        historial = ctk.CTkTextbox(panel,height=130)
        historial.pack(fill='x',padx=12,pady=(0,12))
        lineas = []
        for accion,motivo,fecha,anterior,posterior in cambios:
            antes,despues = json.loads(anterior),json.loads(posterior)
            texto = f'{fecha} (UTC) · {accion}\nMotivo: {motivo}\n'
            texto += f"Antes: {antes['numero_desde']} al {antes['numero_hasta']} ({antes['color'] or 'SIN COLOR'})\n"
            texto += (f"Despues: {despues['numero_desde']} al {despues['numero_hasta']} ({despues['color'] or 'SIN COLOR'})"
                      if accion=='CORREGIR' else 'Carga anulada y retirada de las existencias.')
            if despues.get('tramos'):
                texto += '\nLotes resultantes: ' + ', '.join(
                    f"#{t['id_rango_stock']}: {t['numero_desde']}-{t['numero_hasta']}" for t in despues['tramos'])
            lineas.append(texto)
        historial.insert('1.0','\n\n'.join(lineas) or 'Sin cambios registrados.')
        historial.configure(state='disabled')

    def abrir_modificar_lote(self, lote, accion):
        if accion == 'DIVIDIR':
            self.abrir_dividir_lote(lote)
            return
        ident = lote['id_rango_stock']
        ventana = ctk.CTkToplevel(self)
        ventana.title(f'Zeus | {"Corregir" if accion=="CORREGIR" else "Anular"} lote #{ident}')
        ventana.geometry(f'620x{min(700,self.winfo_screenheight()-110)}')
        ventana.transient(self)
        ventana.grab_set()
        panel = ctk.CTkScrollableFrame(ventana,fg_color=UI['fondo'])
        panel.pack(fill='both',expand=True,padx=12,pady=12)
        ctk.CTkLabel(panel,text=f'Lote #{ident} · {lote["tipo_elemento"]}',font=('Segoe UI',22,'bold')).pack(pady=(8,12))
        entradas = {}
        if accion=='CORREGIR':
            for clave,titulo,valor in [('desde','Desde',lote['numero_desde']),('hasta','Hasta',lote['numero_hasta']),
                ('color','Color',lote['color'] or ''),('observacion','Observacion',lote['observacion'] or '')]:
                if clave=='color' and lote['tipo_elemento']=='CHIP':
                    continue
                ctk.CTkLabel(panel,text=titulo).pack(pady=(6,2))
                entrada = ctk.CTkEntry(panel,width=400)
                entrada.insert(0,str(valor))
                entrada.pack()
                entradas[clave] = entrada
        else:
            ctk.CTkLabel(panel,text=f"Se retirara de las existencias el rango {lote['numero_desde']} al {lote['numero_hasta']}.\n"
                'Se conservaran los registros y el motivo. No hay deshacer desde la interfaz.',
                wraplength=530,justify='left',text_color=UI['rojo']).pack(pady=10)
        ctk.CTkLabel(panel,text='Motivo obligatorio').pack(pady=(14,4))
        motivo = ctk.CTkTextbox(panel,height=80,width=450)
        motivo.pack()

        def guardar():
            try:
                razon = motivo.get('1.0','end').strip()
                if not razon:
                    raise ValueError('Escribi el motivo de la operacion.')
                cambios = {}
                cruces = []
                if accion=='CORREGIR':
                    desde,hasta = int(entradas['desde'].get()),int(entradas['hasta'].get())
                    if desde<1 or hasta<desde:
                        raise ValueError('Ingresa un rango positivo con Desde menor o igual a Hasta.')
                    color = entradas['color'].get().strip().upper() if 'color' in entradas else None
                    if lote['tipo_elemento']!='CHIP' and not color:
                        raise ValueError('El color es obligatorio para dorsales y numeros.')
                    cambios = dict(desde=desde,hasta=hasta,color=color,observacion=entradas['observacion'].get())
                    with closing(conectar()) as db:
                        cruces = buscar_cruces_lote(db,ident,lote['tipo_elemento'],desde,hasta,color)
                    detalle = (f"Antes: {lote['numero_desde']} al {lote['numero_hasta']} ({lote['color'] or 'SIN COLOR'})\n"
                               f'Despues: {desde} al {hasta} ({color or "SIN COLOR"})\n'
                               f'Cantidad: {lote["numero_hasta"]-lote["numero_desde"]+1} a {hasta-desde+1}\n')
                    if cruces:
                        detalle += '\nCRUCES CON OTROS LOTES:\n'+'\n'.join(f'#{i}: {d} al {h}' for i,d,h in cruces)
                        detalle += '\n\nConfirmar tambien autoriza estos cruces como existencias fisicas separadas.\n'
                else:
                    detalle = f'Anular la carga del lote #{ident} sin borrar su historial.\n'
                if not messagebox.askyesno('Confirmar operacion',detalle+f'\nMotivo: {razon}\n\nSe creara un respaldo antes de modificar. Continuar?',parent=ventana,icon='warning'):
                    return
                respaldo = modificar_lote(ident,accion,razon,lote,cruces_autorizados=cruces,**cambios)
            except (ValueError,sqlite3.Error,OSError,RuntimeError) as exc:
                messagebox.showerror('No se modifico el lote',str(exc),parent=ventana)
                return
            messagebox.showinfo('Operacion completada',f'El cambio quedo registrado.\n\nRespaldo previo:\n{respaldo}',parent=ventana)
            ventana.destroy()
            self.mostrar_stock()
            self.abrir_detalle_lote(ident)

        ctk.CTkButton(panel,text='Confirmar correccion' if accion=='CORREGIR' else 'Confirmar anulacion',command=guardar).pack(pady=18)

    def abrir_dividir_lote(self, lote):
        ident = lote['id_rango_stock']
        ventana = ctk.CTkToplevel(self)
        ventana.title(f'Zeus | Dividir lote #{ident}')
        ventana.geometry('550x450')
        ventana.transient(self)
        ventana.grab_set()
        ctk.CTkLabel(ventana, text='Dividir en tramos', font=('Segoe UI',22,'bold')).pack(pady=(16,4))
        inicio, fin = lote['numero_desde'], lote['numero_hasta']
        ctk.CTkLabel(ventana, text=f"Lote #{ident} · {inicio}-{fin} · {lote['color'] or 'SIN COLOR'}").pack()
        ctk.CTkLabel(ventana, text='Tramos correctos (uno por linea: desde-hasta)').pack(pady=(12,4))
        entrada = ctk.CTkTextbox(ventana,height=110,width=440)
        entrada.pack(fill='x',padx=30)
        entrada.insert('1.0', f'{inicio}-{fin}')
        ctk.CTkLabel(ventana,text='Motivo obligatorio').pack(pady=(12,4))
        motivo = ctk.CTkEntry(ventana,width=440)
        motivo.pack(fill='x',padx=30)

        def confirmar():
            try:
                texto = entrada.get('1.0','end')
                tramos = leer_tramos(texto)
                razon = motivo.get().strip()
                if not razon:
                    raise ValueError('Escribi el motivo de la operacion.')
                conservo = sum(max(0, min(fin,b)-max(inicio,a)+1) for a,b in tramos)
                total = sum(b-a+1 for a,b in tramos)
                with closing(conectar()) as db:
                    cruces = cruces_de_tramos(db,lote,tramos)
                detalle = (f'Lote #{ident}: {inicio}-{fin}\n\n'
                    + '\n'.join(f'{a}-{b}: {b-a+1:,} unidades' for a,b in tramos)
                    + f'\n\nTotal: {total:,}. Se quitan {fin-inicio+1-conservo:,} y se agregan {total-conservo:,}.'
                    + '\nLos numeros retirados quedan archivados; no se borra su historial.'
                    + '\nSolo se modifica el lote elegido; los demas quedan intactos.')
                if cruces:
                    detalle += '\n\nConfirmar tambien autoriza estos cruces:\n' + '\n'.join(
                        f'{a}-{b} con lote #{i} ({d}-{h})' for a,b,i,d,h in cruces)
                if not messagebox.askyesno('Confirmar division',detalle+'\n\nSe creara un respaldo previo. Continuar?',
                                            parent=ventana,icon='warning'):
                    return
                respaldo = dividir_lote(ident,razon,lote,texto,cruces)
            except (ValueError,sqlite3.Error,OSError,RuntimeError) as exc:
                messagebox.showerror('No se modifico el lote',str(exc),parent=ventana)
                return
            messagebox.showinfo('Lote dividido',f'Se guardaron los tramos.\n\nRespaldo previo:\n{respaldo}',parent=ventana)
            ventana.destroy()
            self.mostrar_stock()

        ctk.CTkButton(ventana,text='Revisar y confirmar',command=confirmar).pack(pady=18)

    def mostrar_disponibilidad(self):
        self.activar_seccion('Inventario')
        self.limpiar_contenido()
        self.crear_titulo(
            "Disponibilidad",
            "Bloques disponibles de numeros listos para asignar."
        )
        self.crear_pestanas_stock('Disponibilidad')

        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT
            id_rango_stock,
            tipo_elemento,
            COALESCE(color, ''),
            estado,
            desde,
            hasta,
            cantidad
        FROM vista_disponibilidad_stock
        ORDER BY color, desde
        """)

        datos = cursor.fetchall()
        conexion.close()

        columnas = ["Lote", "Tipo", "Color", "Estado", "Desde", "Hasta", "Cantidad"]

        self.crear_tabla(columnas, datos)

    def mostrar_totales(self, tipo='NUMERO'):
        self.activar_seccion('Inventario')
        self.limpiar_contenido()
        self.crear_titulo('Totales por color', 'Existencias agrupadas por color, sin mezclar dorsales, chips y números terminados.')
        self.crear_pestanas_stock('Totales por color')
        opciones = {'Números': 'NUMERO', 'Dorsales': 'DORSAL', 'Chips': 'CHIP'}
        fila = ctk.CTkFrame(self.contenido, fg_color='transparent')
        fila.pack(fill='x', padx=28, pady=(12, 6))
        ctk.CTkLabel(fila, text='Producto', text_color=UI['muted']).pack(side='left', padx=(0, 12))
        selector = ctk.CTkSegmentedButton(fila, values=list(opciones),
            selected_color=UI['verde'], selected_hover_color=UI['verde'],
            command=lambda valor: self.mostrar_totales(opciones[valor]))
        selector.set(next(nombre for nombre, valor in opciones.items() if valor == tipo))
        selector.pack(side='left')
        datos = consultar_totales_color(tipo)
        listos = sum(f[1] for f in datos)
        asignados = sum(f[4] for f in datos)
        total = sum(f[7] for f in datos)
        ctk.CTkLabel(self.contenido,
            text=f'Listos: {listos:,}  |  Asignados: {asignados:,}  |  Total registrado: {total:,}',
            font=('Segoe UI', 14, 'bold'), text_color=UI['tinta']).pack(anchor='w', padx=28, pady=(6, 4))
        ctk.CTkLabel(self.contenido,
            text='Listos incluye sobrantes. Sin repetir cuenta numeraciones distintas listas. '
                 'Total registrado incluye usados y descartados.',
            font=('Segoe UI', 11), wraplength=680, justify='left',
            text_color=UI['muted']).pack(anchor='w', padx=28, pady=(0, 4))
        self.crear_tabla(['Color', 'Listos', 'Sobrantes', 'Sin repetir', 'Asignados',
                          'Usados', 'Descartados', 'Total registrado'], datos)

    def abrir_buscar_disponibilidad(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Buscar disponibilidad")
        ventana.geometry("420x300")
        ventana.resizable(False, False)
        ventana.grab_set()

        ctk.CTkLabel(
            ventana,
            text="Buscar disponibilidad",
            font=("Arial", 18, "bold")
        ).pack(pady=(25, 15))

        ctk.CTkLabel(ventana, text="Color:").pack(pady=(5, 5))
        entrada_color = ctk.CTkEntry(ventana, width=240)
        entrada_color.pack(pady=5)

        ctk.CTkLabel(ventana, text="Cantidad necesaria:").pack(pady=(10, 5))
        entrada_cantidad = ctk.CTkEntry(ventana, width=240)
        entrada_cantidad.pack(pady=5)

        def buscar():
            color = entrada_color.get().strip().upper()

            try:
                cantidad = int(entrada_cantidad.get())
            except ValueError:
                messagebox.showerror("Error", "La cantidad debe ser numerica.")
                return

            resultado = self.buscar_disponibilidad(color, cantidad)
            messagebox.showinfo("Resultado", resultado)

        ctk.CTkButton(
            ventana,
            text="Buscar",
            command=buscar
        ).pack(pady=25)

    def buscar_disponibilidad(self, color, cantidad):
        conexion = conectar()
        try:
            plan = planificar_stock(conexion, color, cantidad)
        except ValueError as exc:
            return str(exc)
        finally:
            conexion.close()
        detalle = '\n'.join(
            f"Lote #{b['lote']}: {b['desde']} al {b['hasta']} "
            f"({b['cantidad']} - {b['estado']})" for b in plan['bloques'])
        estado = 'Disponibilidad encontrada' if plan['total'] >= cantidad else 'Stock insuficiente'
        return (f"{estado}.\nColor: {plan['color']}\n"
                f"Numeros distintos disponibles: {plan['total']}\n"
                f"Solicitados: {cantidad}\n\n{detalle}\n\n"
                "Para confirmar estos bloques usa Asignar por cantidad. "
                "La propuesta se recalcula excluyendo los numeros que ya tenga ese evento.")

    def abrir_asignar_por_cantidad(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title('Asignar por cantidad')
        ventana.geometry(f'820x{min(720, self.winfo_screenheight() - 110)}')
        ventana.transient(self)
        ventana.grab_set()
        panel = ctk.CTkScrollableFrame(ventana)
        panel.pack(fill='both', expand=True)
        conexion = conectar()
        try:
            eventos = conexion.execute('SELECT id_evento,nombre_evento FROM eventos ORDER BY nombre_evento').fetchall()
            colores = [r[0] for r in conexion.execute("""SELECT DISTINCT UPPER(TRIM(color))
                FROM numeros_stock WHERE tipo_elemento='NUMERO'
                  AND estado IN ('DISPONIBLE','SOBRANTE') AND TRIM(color) <> '' ORDER BY 1""")]
        finally:
            conexion.close()
        if not eventos or not colores:
            messagebox.showinfo('Sin datos', 'Se necesitan eventos y numeros disponibles.', parent=ventana)
            ventana.destroy()
            return
        mapa_eventos = {f'#{i} - {nombre}': i for i,nombre in eventos}
        evento = ctk.StringVar(value=next(iter(mapa_eventos)))
        distancia = ctk.StringVar()
        color = ctk.StringVar(value=colores[0])
        mapa_distancias = {}
        vista = {}

        def distancias(_=None):
            conexion = conectar()
            try:
                filas = conexion.execute("""SELECT d.id_distancia,d.nombre_distancia
                    FROM eventos_distancias ed JOIN distancias d ON d.id_distancia=ed.id_distancia
                    WHERE ed.id_evento=? ORDER BY d.nombre_distancia""",
                    (mapa_eventos[evento.get()],)).fetchall()
            finally:
                conexion.close()
            mapa_distancias.clear()
            mapa_distancias.update({f'#{i} - {nombre}': i for i,nombre in filas})
            menu_distancia.configure(values=list(mapa_distancias) or ['SIN DISTANCIAS'])
            distancia.set(next(iter(mapa_distancias), 'SIN DISTANCIAS'))

        ctk.CTkLabel(panel,text='Evento').pack(pady=(12,4))
        ctk.CTkOptionMenu(panel,variable=evento,values=list(mapa_eventos),command=distancias,width=360).pack()
        ctk.CTkLabel(panel,text='Distancia').pack(pady=(10,4))
        menu_distancia = ctk.CTkOptionMenu(panel,variable=distancia,values=['SIN DISTANCIAS'],width=360)
        menu_distancia.pack()
        distancias()
        ctk.CTkLabel(panel,text='Color').pack(pady=(10,4))
        ctk.CTkOptionMenu(panel,variable=color,values=colores,width=280).pack()
        ctk.CTkLabel(panel,text='Cantidad').pack(pady=(10,4))
        cantidad = ctk.CTkEntry(panel,width=280)
        cantidad.pack()
        ctk.CTkLabel(panel,text='Observacion').pack(pady=(10,4))
        observacion = ctk.CTkEntry(panel,width=440)
        observacion.pack()
        resumen = ctk.CTkLabel(panel,text='')
        marco_tabla = ctk.CTkFrame(panel)
        tabla = ttk.Treeview(marco_tabla,columns=('lote','desde','hasta','cantidad','estado'),show='headings',height=7,style='Zeus.Treeview')
        for col in tabla['columns']:
            tabla.heading(col,text=col.title())
            tabla.column(col,width=130,anchor='center')
        barra = ttk.Scrollbar(marco_tabla,orient='vertical',command=tabla.yview)
        tabla.configure(yscrollcommand=barra.set)

        def parametros():
            if distancia.get() not in mapa_distancias:
                raise ValueError('Asigna una distancia al evento primero.')
            n = int(cantidad.get())
            if n <= 0:
                raise ValueError('La cantidad debe ser mayor a cero.')
            return mapa_eventos[evento.get()],mapa_distancias[distancia.get()],color.get(),n

        def previsualizar():
            vista.clear()
            confirmar.configure(state='disabled')
            tabla.delete(*tabla.get_children())
            try:
                e,d,c,n = parametros()
                conexion = conectar()
                try:
                    plan = planificar_stock(conexion,c,n,e)
                finally:
                    conexion.close()
            except (ValueError,sqlite3.Error) as exc:
                messagebox.showerror('No se pudo buscar',str(exc),parent=ventana)
                return
            for b in plan['bloques']:
                tabla.insert('', 'end', values=(b['lote'],b['desde'],b['hasta'],b['cantidad'],b['estado']))
            resumen.configure(text=f"Disponibles sin repetir para este evento: {plan['total']} | Solicitados: {n}")
            if plan['cantidad'] == n:
                vista.update(parametros=(e,d,c,n),plan=plan)
                confirmar.configure(state='normal')
            else:
                messagebox.showinfo('Stock insuficiente','No alcanza el stock sin repetir numeros.',parent=ventana)

        def guardar():
            try:
                p = parametros()
                if not vista or p != vista['parametros']:
                    raise ValueError('Cambiaste la seleccion. Genera otra vista previa.')
                if not messagebox.askyesno('Confirmar asignacion',
                    f"Asignar {p[3]} numeros en {len(vista['plan']['bloques'])} bloques?",parent=ventana):
                    return
                conexion = conectar()
                try:
                    guardar_plan(conexion,p[0],p[1],vista['plan'],observacion.get().strip())
                finally:
                    conexion.close()
            except (ValueError,sqlite3.Error) as exc:
                messagebox.showerror('No se asigno ningun bloque',str(exc),parent=ventana)
                return
            messagebox.showinfo('Asignacion completada',f'Se asignaron {p[3]} numeros sin repetir.',parent=ventana)
            ventana.destroy()
            self.mostrar_asignaciones()

        ctk.CTkButton(panel,text='Ver propuesta',command=previsualizar).pack(pady=12)
        resumen.pack(pady=5)
        marco_tabla.pack(fill='x',padx=10)
        tabla.pack(side='left',fill='both',expand=True)
        barra.pack(side='right',fill='y')
        confirmar = ctk.CTkButton(panel,text='Confirmar bloques',command=guardar,state='disabled')
        confirmar.pack(pady=15)

    def abrir_asignar_evento(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Asignar a evento")
        ventana.geometry("460x650")
        ventana.resizable(False, False)
        ventana.grab_set()

        eventos = self.obtener_eventos()

        if not eventos:
            messagebox.showerror("Error", "Primero debes crear al menos un evento.")
            ventana.destroy()
            return

        distancias_iniciales = self.obtener_distancias_por_evento(eventos[0])

        if not distancias_iniciales:
            messagebox.showerror(
                "Error",
                "El evento seleccionado no tiene distancias asignadas.\n\n"
                "Primero usa la opcion: Asignar distancia a evento."
            )
            ventana.destroy()
            return

        ctk.CTkLabel(
            ventana,
            text="Asignar numeros a evento",
            font=("Arial", 18, "bold")
        ).pack(pady=(20, 10))

        evento_var = ctk.StringVar(value=eventos[0])
        distancia_var = ctk.StringVar(value=distancias_iniciales[0])

        def actualizar_distancias(evento_seleccionado):
            nuevas_distancias = self.obtener_distancias_por_evento(evento_seleccionado)

            if nuevas_distancias:
                distancia_menu.configure(values=nuevas_distancias)
                distancia_var.set(nuevas_distancias[0])
            else:
                distancia_menu.configure(values=["SIN DISTANCIAS"])
                distancia_var.set("SIN DISTANCIAS")

        ctk.CTkLabel(ventana, text="Evento:").pack(pady=(5, 5))
        ctk.CTkOptionMenu(
            ventana,
            variable=evento_var,
            values=eventos,
            width=280,
            command=actualizar_distancias
        ).pack(pady=5)

        ctk.CTkLabel(ventana, text="Distancia:").pack(pady=(10, 5))
        distancia_menu = ctk.CTkOptionMenu(
            ventana,
            variable=distancia_var,
            values=distancias_iniciales,
            width=280
        )
        distancia_menu.pack(pady=5)

        ctk.CTkLabel(ventana, text="Color:").pack(pady=(10, 5))
        entrada_color = ctk.CTkEntry(ventana, width=240)
        entrada_color.pack(pady=5)

        ctk.CTkLabel(ventana, text="Numero desde:").pack(pady=(10, 5))
        entrada_desde = ctk.CTkEntry(ventana, width=240)
        entrada_desde.pack(pady=5)

        ctk.CTkLabel(ventana, text="Numero hasta:").pack(pady=(10, 5))
        entrada_hasta = ctk.CTkEntry(ventana, width=240)
        entrada_hasta.pack(pady=5)

        ctk.CTkLabel(ventana, text="Observacion:").pack(pady=(10, 5))
        entrada_obs = ctk.CTkEntry(ventana, width=300)
        entrada_obs.pack(pady=5)

        def ejecutar():
            if distancia_var.get() == "SIN DISTANCIAS":
                messagebox.showerror(
                    "Error",
                    "Este evento no tiene distancias asignadas."
                )
                return

            try:
                desde = int(entrada_desde.get())
                hasta = int(entrada_hasta.get())
            except ValueError:
                messagebox.showerror("Error", "Desde y hasta deben ser numericos.")
                return

            color = entrada_color.get().strip().upper()
            observacion = entrada_obs.get().strip()

            if not color:
                messagebox.showerror("Error", "Debes ingresar un color.")
                return

            resultado = self.asignar_evento(
                evento_var.get(),
                distancia_var.get(),
                color,
                desde,
                hasta,
                observacion
            )

            messagebox.showinfo("Resultado", resultado)
            ventana.destroy()
            self.mostrar_asignaciones()

        ctk.CTkButton(
            ventana,
            text="Asignar bloque",
            command=ejecutar
        ).pack(pady=(18, 20))

    def asignar_evento(self, evento, distancia, color, desde, hasta, observacion):
        if desde < 1 or desde > hasta:
            return "El rango debe comenzar en 1 o mas y Desde no puede superar Hasta."

        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT id_evento
        FROM eventos
        WHERE nombre_evento = ?
        """, (evento,))

        fila_evento = cursor.fetchone()
        if fila_evento is None:
            conexion.close()
            return "No existe el evento seleccionado."
        id_evento = fila_evento[0]

        cursor.execute("""
        SELECT id_distancia
        FROM distancias
        WHERE nombre_distancia = ?
        """, (distancia,))

        fila_distancia = cursor.fetchone()
        if fila_distancia is None:
            conexion.close()
            return "No existe la distancia seleccionada."
        id_distancia = fila_distancia[0]

        cantidad_necesaria = hasta - desde + 1

        # Cada número debe venir del MISMO lote físico para evitar mezclas.
        cursor.execute("""
            SELECT id_rango_stock, COUNT(DISTINCT numero) AS cantidad
            FROM numeros_stock
            WHERE tipo_elemento = 'NUMERO' AND color = ?
              AND estado IN ('DISPONIBLE', 'SOBRANTE') AND numero BETWEEN ? AND ?
            GROUP BY id_rango_stock
            HAVING COUNT(DISTINCT numero) = ?
            ORDER BY id_rango_stock
        """, (color, desde, hasta, cantidad_necesaria))
        lotes = [fila[0] for fila in cursor.fetchall()]
        if not lotes:
            conexion.close()
            return "No hay un lote individual con todos los números disponibles."
        if len(lotes) == 1:
            id_lote = lotes[0]
        else:
            id_lote = simpledialog.askinteger(
                "Elegir lote físico",
                "Hay varios lotes con este rango disponible.\n"
                f"IDs disponibles: {', '.join(map(str, lotes))}\n\n"
                "Ingresá el ID del lote que querés asignar:", parent=self
            )
            if id_lote not in lotes:
                conexion.close()
                return "Asignación cancelada: ID de lote no válido."

        # Revalidar dentro de una transaccion: otro proceso pudo asignar stock
        # mientras se elegia el lote en la ventana.
        try:
            conexion.execute("BEGIN IMMEDIATE")
            cursor.execute("""
                SELECT a.id_asignacion, d.nombre_distancia, a.color,
                       a.numero_desde, a.numero_hasta
                FROM asignaciones_evento a
                JOIN distancias d ON d.id_distancia = a.id_distancia
                WHERE a.id_evento = ? AND a.tipo_elemento = 'NUMERO'
                  AND a.estado <> 'CANCELADO'
                  AND a.numero_desde <= ? AND a.numero_hasta >= ?
                ORDER BY a.id_asignacion
            """, (id_evento, hasta, desde))
            conflictos = cursor.fetchall()
            if conflictos:
                detalle = "\n".join(
                    f"Asignacion #{ident} ({dist}, {col or 'SIN COLOR'}): "
                    f"coinciden {max(desde, inicio)} al {min(hasta, fin)}"
                    for ident, dist, col, inicio, fin in conflictos
                )
                conexion.rollback()
                return (
                    "Asignacion bloqueada: hay numeros repetidos en este evento.\n\n"
                    + detalle
                    + "\n\nNo se modifico el stock. Elegi un rango sin cruces "
                    "o cancela la asignacion anterior si corresponde."
                )
            cursor.execute("""
                SELECT COUNT(DISTINCT numero) FROM numeros_stock
                WHERE id_rango_stock = ? AND tipo_elemento = 'NUMERO'
                  AND color = ? AND estado IN ('DISPONIBLE', 'SOBRANTE')
                  AND numero BETWEEN ? AND ?
            """, (id_lote, color, desde, hasta))
            if cursor.fetchone()[0] != cantidad_necesaria:
                conexion.rollback()
                return "El lote ya no tiene todo el rango disponible. Volve a consultar."

            cursor.execute("""
        INSERT INTO asignaciones_evento
            (
                id_evento,
                id_distancia,
                tipo_elemento,
                color,
                numero_desde,
                numero_hasta,
                cantidad,
                estado,
                observacion
            )
        VALUES (?, ?, 'NUMERO', ?, ?, ?, ?, 'ASIGNADO', ?)
        """, (
            id_evento,
            id_distancia,
            color,
            desde,
            hasta,
            cantidad_necesaria,
            observacion
        ))

            id_asignacion = cursor.lastrowid

            cursor.execute("""INSERT OR IGNORE INTO historial_stock_asignado
                SELECT id_asignacion,id_numero_stock,id_rango_stock FROM numeros_stock
                WHERE id_asignacion IS NOT NULL AND id_rango_stock = ?
                  AND numero BETWEEN ? AND ?""", (id_lote,desde,hasta))

            cursor.execute("""
        UPDATE numeros_stock
        SET estado = 'ASIGNADO',
            id_asignacion = ?,
            observacion = ?
        WHERE tipo_elemento = 'NUMERO'
            AND id_rango_stock = ?
            AND color = ?
            AND estado IN ('DISPONIBLE', 'SOBRANTE')
            AND numero BETWEEN ? AND ?
        """, (
            id_asignacion,
            f"Asignado a {evento} - {distancia} (lote #{id_lote})",
            id_lote,
            color,
            desde,
            hasta
        ))

            if cursor.rowcount != cantidad_necesaria:
                raise sqlite3.IntegrityError("La cantidad actualizada no coincide con el rango.")
            cursor.execute("""INSERT OR IGNORE INTO historial_stock_asignado
                SELECT id_asignacion,id_numero_stock,id_rango_stock FROM numeros_stock
                WHERE id_asignacion = ?""", (id_asignacion,))
            conexion.commit()
        except sqlite3.Error as exc:
            conexion.rollback()
            return f"No se pudo asignar el rango: {exc}"
        finally:
            conexion.close()

        return f"Asignacion realizada correctamente con el lote físico #{id_lote}."

    def mostrar_asignaciones(self):
        self.activar_seccion('Asignaciones')
        self.limpiar_contenido()
        self.crear_titulo(
            "Asignaciones",
            "Bloques asignados a eventos y distancias."
        )
        self.crear_acciones([
            ('Asignar por cantidad', self.abrir_asignar_por_cantidad),
            ('Asignar rango manual', self.abrir_asignar_evento),
            ('Exportar asignaciones', self.abrir_exportar_asignaciones),
            ('Finalizar / sobrantes', self.abrir_finalizar_asignacion),
            ('Cancelar asignación', self.abrir_cancelar_asignacion),
            ('Anular por rango', lambda: self.abrir_cambio_por_rango('CANCELAR')),
            ('Usar sobrantes', lambda: self.abrir_cambio_por_rango('USAR_SOBRANTES')),
            ('Actualizar', self.mostrar_asignaciones)
        ])

        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT
            a.id_asignacion,
            e.nombre_evento,
            d.nombre_distancia,
            a.color,
            a.numero_desde,
            a.numero_hasta,
            a.cantidad,
            a.estado,
            COALESCE(a.observacion, ''),
            a.fecha_asignacion
        FROM asignaciones_evento a
        INNER JOIN eventos e
            ON a.id_evento = e.id_evento
        INNER JOIN distancias d
            ON a.id_distancia = d.id_distancia
        ORDER BY a.id_asignacion DESC
        """)

        datos = cursor.fetchall()
        conexion.close()

        columnas = [
            "ID", "Evento", "Distancia", "Color", "Desde",
            "Hasta", "Cantidad", "Estado", "Observacion", "Fecha"
        ]

        self.crear_tabla(columnas, datos)

    def abrir_cambio_por_rango(self, accion):
        cancelar = accion == 'CANCELAR'
        titulo = 'Anular asignaciones por rango' if cancelar else 'Marcar sobrantes como usados'
        with closing(conectar()) as db:
            filas = db.execute("""SELECT DISTINCT e.id_evento, e.nombre_evento,
                d.id_distancia, d.nombre_distancia
                FROM asignaciones_evento a JOIN eventos e ON e.id_evento=a.id_evento
                JOIN distancias d ON d.id_distancia=a.id_distancia
                WHERE a.tipo_elemento='NUMERO' AND a.estado=?
                ORDER BY e.nombre_evento,d.nombre_distancia""",
                ('ASIGNADO' if cancelar else 'SOBRANTE',)).fetchall()
        if not filas:
            messagebox.showinfo(titulo, 'No hay asignaciones elegibles.', parent=self)
            return
        opciones = {f'{e} [{ie}] / {d} [{ides}]': (ie, ides) for ie, e, ides, d in filas}

        ventana = ctk.CTkToplevel(self)
        ventana.title(titulo)
        ventana.geometry('570x450')
        ventana.transient(self)
        ventana.grab_set()
        ctk.CTkLabel(ventana, text=titulo, font=('Arial', 18, 'bold')).pack(pady=(15, 8))
        elegir = 'Elegir evento y distancia'
        destino = ctk.StringVar(value=elegir)
        ctk.CTkOptionMenu(ventana, values=[elegir, *opciones],
                          variable=destino, width=480).pack(pady=5)
        campos = ctk.CTkFrame(ventana, fg_color='transparent')
        campos.pack(pady=5)
        desde = ctk.CTkEntry(campos, placeholder_text='Desde')
        hasta = ctk.CTkEntry(campos, placeholder_text='Hasta')
        desde.pack(side='left', padx=5)
        hasta.pack(side='left', padx=5)
        motivo = ctk.CTkEntry(ventana, width=480, placeholder_text='Motivo del cambio')
        motivo.pack(pady=5)
        resumen = ctk.CTkTextbox(ventana, width=510, height=150, state='disabled')
        resumen.pack(pady=6, fill='both', expand=True, padx=20)
        confirmado = None

        def datos():
            if destino.get() not in opciones:
                raise ValueError('Elegi un evento y distancia.')
            try:
                a, b = int(desde.get()), int(hasta.get())
            except ValueError:
                raise ValueError('Desde y Hasta deben ser numeros enteros.') from None
            return (*opciones[destino.get()], a, b)

        def previsualizar():
            nonlocal confirmado
            confirmado = None
            boton.configure(state='disabled')
            resumen.configure(state='normal')
            resumen.delete('1.0', 'end')
            try:
                clave = datos()
                with closing(conectar()) as db:
                    db.execute('BEGIN')
                    plan = plan_cambio_asignaciones(db, accion, *clave)
                if not plan:
                    raise ValueError('No hay numeros elegibles en ese rango.')
                total = sum(len(s) for _, _, s in plan)
                distintos = len({n for _, _, s in plan for _, n, _, _ in s})
                omitidos = clave[3] - clave[2] + 1 - distintos
                salida = 'Volverán al stock' if cancelar else 'Saldrán de disponibilidad'
                resumen.insert('end', f'{salida}: {total} piezas ({distintos} números distintos).\n'
                                     f'Numeraciones sin cambios: {omitidos}.\n')
                for cab, _, seleccion in plan:
                    bloques = []
                    for _, n, lote, _ in seleccion:
                        if bloques and bloques[-1][0] == lote and bloques[-1][2] + 1 == n:
                            bloques[-1][2] = n
                        else:
                            bloques.append([lote, n, n])
                    tramos = ', '.join(f'{a}–{b} (lote #{lote})' for lote, a, b in bloques)
                    resumen.insert('end', f'Asignación #{cab[0]} · {cab[5] or ""}: {tramos}\n')
                confirmado = clave, plan, total
                boton.configure(state='normal')
            except (ValueError, sqlite3.Error) as exc:
                resumen.insert('end', str(exc))
            finally:
                resumen.configure(state='disabled')

        def aplicar():
            try:
                clave, plan, total = confirmado
                if datos() != clave:
                    raise ValueError('El rango o el evento cambió. Volvé a generar la vista previa.')
                razon = motivo.get().strip()
                if not razon:
                    raise ValueError('Ingresa un motivo para registrar el cambio.')
                if not messagebox.askyesno(titulo, f'¿Confirmás el cambio sobre {total} piezas?',
                                           parent=ventana):
                    return
                cantidad, respaldo = aplicar_cambio_asignaciones(accion, *clave, razon, plan)
            except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
                messagebox.showerror(titulo, str(exc), parent=ventana)
                return
            messagebox.showinfo(titulo, f'{cantidad} piezas actualizadas.\n\nRespaldo: {respaldo}',
                                parent=ventana)
            ventana.destroy()
            self.mostrar_asignaciones()

        acciones = ctk.CTkFrame(ventana, fg_color='transparent')
        acciones.pack(pady=(5, 12))
        ctk.CTkButton(acciones, text='Ver cambios', command=previsualizar).pack(side='left', padx=5)
        boton = ctk.CTkButton(acciones, text='Aplicar cambios', command=aplicar, state='disabled')
        boton.pack(side='left', padx=5)

    def abrir_cancelar_asignacion(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Cancelar asignacion")
        ventana.geometry("400x230")
        ventana.resizable(False, False)
        ventana.grab_set()

        ctk.CTkLabel(
            ventana,
            text="Cancelar asignacion",
            font=("Arial", 18, "bold")
        ).pack(pady=(25, 15))

        ctk.CTkLabel(ventana, text="ID de asignacion:").pack(pady=(5, 5))
        entrada_id = ctk.CTkEntry(ventana, width=220)
        entrada_id.pack(pady=5)

        def ejecutar():
            try:
                id_asignacion = int(entrada_id.get())
            except ValueError:
                messagebox.showerror("Error", "El ID debe ser numerico.")
                return

            respuesta = messagebox.askyesno(
                "Confirmar",
                "Seguro que queres cancelar esta asignacion?"
            )

            if not respuesta:
                return

            resultado = self.cancelar_asignacion(id_asignacion)
            messagebox.showinfo("Resultado", resultado)
            ventana.destroy()
            self.mostrar_asignaciones()

        ctk.CTkButton(
            ventana,
            text="Cancelar asignacion",
            command=ejecutar
        ).pack(pady=20)

    def cancelar_asignacion(self, id_asignacion):
        try:
            with closing(conectar()) as db:
                db.execute('BEGIN')
                asignacion = db.execute("""SELECT id_evento,id_distancia,numero_desde,numero_hasta
                    FROM asignaciones_evento WHERE id_asignacion=? AND estado='ASIGNADO'
                      AND tipo_elemento='NUMERO'""", (id_asignacion,)).fetchone()
                if asignacion is None:
                    return 'No existe una asignacion activa de numeros con ese ID.'
                plan = plan_cambio_asignaciones(db, 'CANCELAR', *asignacion, solo_id=id_asignacion)
            cantidad, respaldo = aplicar_cambio_asignaciones(
                'CANCELAR', *asignacion, 'Cancelacion individual', plan, solo_id=id_asignacion)
        except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
            return f'No se pudo cancelar: {exc}'
        return (f'Asignacion cancelada. Volvieron a su estado anterior (DISPONIBLE o SOBRANTE): {cantidad}.'
                f'\n\nRespaldo: {respaldo}')

    def abrir_finalizar_asignacion(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Finalizar asignacion")
        ventana.geometry("420x310")
        ventana.resizable(False, False)
        ventana.grab_set()

        ctk.CTkLabel(
            ventana,
            text="Finalizar asignacion",
            font=("Arial", 18, "bold")
        ).pack(pady=(25, 10))

        ctk.CTkLabel(ventana, text="ID de asignacion:").pack(pady=(10, 5))
        entrada_id = ctk.CTkEntry(ventana, width=240)
        entrada_id.pack(pady=5)

        ctk.CTkLabel(ventana, text="Ultimo numero usado:").pack(pady=(10, 5))
        entrada_ultimo = ctk.CTkEntry(ventana, width=240)
        entrada_ultimo.pack(pady=5)

        def ejecutar():
            try:
                id_asignacion = int(entrada_id.get())
                ultimo_usado = int(entrada_ultimo.get())
            except ValueError:
                messagebox.showerror(
                    "Error",
                    "ID y ultimo numero usado deben ser numericos."
                )
                return

            respuesta = messagebox.askyesno(
                "Confirmar finalizacion",
                "Seguro que queres finalizar esta asignacion?\n\n"
                "Los numeros usados pasaran a USADO y los restantes a SOBRANTE."
            )

            if not respuesta:
                return

            resultado = self.finalizar_asignacion(id_asignacion, ultimo_usado)
            messagebox.showinfo("Resultado", resultado)
            ventana.destroy()
            self.mostrar_asignaciones()

        ctk.CTkButton(
            ventana,
            text="Finalizar asignacion",
            command=ejecutar
        ).pack(pady=25)

    def finalizar_asignacion(self, id_asignacion, ultimo_usado):
        conexion = conectar()
        cursor = conexion.cursor()

        cursor.execute("""
        SELECT estado, numero_desde, numero_hasta
        FROM asignaciones_evento
        WHERE id_asignacion = ?
        """, (id_asignacion,))

        asignacion = cursor.fetchone()

        if asignacion is None:
            conexion.close()
            return "No existe una asignacion con ese ID."

        estado_actual, numero_desde, numero_hasta = asignacion

        if estado_actual == "CANCELADO":
            conexion.close()
            return "No se puede finalizar una asignacion cancelada."

        if estado_actual in ["USADO", "SOBRANTE"]:
            conexion.close()
            return (
                "Esta asignacion ya fue finalizada.\n\n"
                f"Estado actual: {estado_actual}"
            )

        if ultimo_usado < numero_desde or ultimo_usado > numero_hasta:
            conexion.close()
            return (
                "El ultimo numero usado esta fuera del rango asignado.\n\n"
                f"Rango asignado: {numero_desde} al {numero_hasta}"
            )

        cursor.execute("""
        UPDATE numeros_stock
        SET estado = 'USADO',
            observacion = 'Usado en evento'
        WHERE id_asignacion = ?
            AND numero BETWEEN ? AND ?
        """, (id_asignacion, numero_desde, ultimo_usado))

        usados = cursor.rowcount
        sobrantes = 0

        if ultimo_usado < numero_hasta:
            cursor.execute("""
            UPDATE numeros_stock
            SET estado = 'SOBRANTE',
                observacion = 'Sobrante de evento'
            WHERE id_asignacion = ?
                AND numero BETWEEN ? AND ?
            """, (id_asignacion, ultimo_usado + 1, numero_hasta))

            sobrantes = cursor.rowcount
            nuevo_estado = "SOBRANTE"
        else:
            nuevo_estado = "USADO"

        cursor.execute("""
        UPDATE asignaciones_evento
        SET estado = ?
        WHERE id_asignacion = ?
        """, (nuevo_estado, id_asignacion))

        conexion.commit()
        conexion.close()

        return (
            "Asignacion finalizada correctamente.\n\n"
            f"Numeros usados: {usados}\n"
            f"Numeros sobrantes: {sobrantes}\n"
            f"Estado final de asignacion: {nuevo_estado}"
        )

    def abrir_exportar_asignaciones(self):
        ventana = ctk.CTkToplevel(self)
        ventana.title("Exportar asignaciones")
        ventana.geometry("460x290")
        ventana.transient(self)
        ventana.grab_set()

        with conectar() as conexion:
            eventos = conexion.execute(
                "SELECT id_evento, nombre_evento FROM eventos ORDER BY nombre_evento, id_evento"
            ).fetchall()
        opciones = {f"#{ident} - {nombre}": ident for ident, nombre in eventos}
        seleccion = ctk.StringVar(value="Todos los eventos")
        incluir_canceladas = ctk.BooleanVar(value=False)
        ctk.CTkLabel(ventana, text="Evento", font=("Arial", 16, "bold")).pack(pady=(20, 8))
        ctk.CTkOptionMenu(
            ventana, variable=seleccion,
            values=["Todos los eventos"] + list(opciones), width=370
        ).pack(pady=8)
        ctk.CTkCheckBox(
            ventana, text="Incluir asignaciones canceladas", variable=incluir_canceladas
        ).pack(pady=15)

        def guardar():
            id_evento = opciones.get(seleccion.get())
            archivo = filedialog.asksaveasfilename(
                parent=ventana, title="Guardar rangos asignados",
                defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                initialfile=(f"asignaciones_evento_{id_evento}.csv"
                             if id_evento is not None else "asignaciones_eventos.csv")
            )
            if not archivo:
                return
            try:
                cantidad = self.exportar_asignaciones_csv(
                    archivo, id_evento, incluir_canceladas.get()
                )
            except (OSError, sqlite3.Error, csv.Error) as exc:
                messagebox.showerror("No se pudo exportar", str(exc), parent=ventana)
                return
            messagebox.showinfo(
                "Exportacion completada",
                f"Se exportaron {cantidad} asignaciones.\n\n{archivo}", parent=ventana
            )
            ventana.destroy()

        ctk.CTkButton(ventana, text="Guardar CSV", command=guardar).pack(pady=10)

    def exportar_asignaciones_csv(self, archivo, id_evento=None, incluir_canceladas=False):
        conexion = conectar()
        try:
            filtros = []
            parametros = []
            if id_evento is not None:
                filtros.append("a.id_evento = ?")
                parametros.append(id_evento)
            if not incluir_canceladas:
                filtros.append("a.estado <> 'CANCELADO'")
            where = " WHERE " + " AND ".join(filtros) if filtros else ""
            datos = conexion.execute("""
                SELECT a.id_asignacion, e.nombre_evento, d.nombre_distancia,
                       a.tipo_elemento, COALESCE(a.color, ''),
                       a.numero_desde, a.numero_hasta, a.cantidad, a.estado,
                       COALESCE((
                           SELECT GROUP_CONCAT(l.id_rango_stock, ', ')
                           FROM (SELECT DISTINCT n.id_rango_stock
                                 FROM historial_stock_asignado n
                                 WHERE n.id_asignacion = a.id_asignacion
                                 ORDER BY n.id_rango_stock) l
                       ), ''),
                       COALESCE(a.observacion, ''), a.fecha_asignacion
                FROM asignaciones_evento a
                JOIN eventos e ON e.id_evento = a.id_evento
                JOIN distancias d ON d.id_distancia = a.id_distancia
            """ + where + " ORDER BY e.nombre_evento, d.nombre_distancia, a.numero_desde, a.id_asignacion",
                parametros).fetchall()
        finally:
            conexion.close()

        def celda_segura(valor):
            # Evitar formulas al abrir texto del inventario en Excel.
            if isinstance(valor, str) and valor.lstrip().startswith(('=', '+', '-', '@')):
                return "'" + valor
            return valor

        with open(archivo, "w", newline="", encoding="utf-8-sig") as salida:
            escritor = csv.writer(salida, delimiter=";")
            escritor.writerow([
                "ID asignacion", "Evento", "Distancia", "Tipo", "Color", "Desde",
                "Hasta", "Cantidad", "Estado", "Lotes", "Observacion", "Fecha"
            ])
            escritor.writerows([celda_segura(valor) for valor in fila] for fila in datos)
        return len(datos)

    def exportar_disponibilidad(self):
        archivo = filedialog.asksaveasfilename(
            parent=self, title='Guardar inventario completo',
            defaultextension='.xlsx', filetypes=[('Libro de Excel', '*.xlsx')],
            initialdir=str(DIRECTORIO_PROGRAMA),
            initialfile=f"inventario_zeus_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        )
        if not archivo:
            return
        try:
            cantidades = exportar_inventario_xlsx(archivo)
        except ImportError:
            messagebox.showerror('Falta un componente',
                'No se encontro la libreria openpyxl, necesaria para crear el Excel.\n\n'
                'Volve a compilar Zeus con Compilar_Zeus.cmd o instala openpyxl.', parent=self)
            return
        except PermissionError:
            messagebox.showerror('No se pudo guardar',
                f'Windows no permitio escribir el archivo:\n{archivo}\n\n'
                'Si esta abierto en Excel, cerralo y volve a intentar.', parent=self)
            return
        except Exception as exc:
            messagebox.showerror('No se pudo exportar', f'{exc}', parent=self)
            return
        detalle = '\n'.join(f'{hoja}: {cantidad:,} unidades' for hoja, cantidad in cantidades.items())
        if messagebox.askyesno('Exportacion completada',
                f'Inventario guardado en:\n{archivo}\n\n{detalle}\n\nQueres abrir el archivo ahora?',
                parent=self):
            try:
                if sys.platform == 'win32':
                    os.startfile(archivo)
                else:
                    comando = 'open' if sys.platform == 'darwin' else 'xdg-open'
                    subprocess.Popen([comando, archivo])
            except OSError as exc:
                messagebox.showerror('No se pudo abrir el archivo', str(exc), parent=self)

    def crear_respaldo_manual(self):
        try:
            respaldo = crear_respaldo()
        except Exception as exc:
            messagebox.showerror('Respaldo no creado',
                f'No se pudo generar un respaldo verificado.\n\n{exc}')
            return
        messagebox.showinfo('Respaldo verificado',
            f'Copia creada y verificada correctamente:\n\n{respaldo}')

    def probar_respaldo(self):
        archivo = filedialog.askopenfilename(
            parent=self, title='Elegir respaldo para abrir en modo de prueba',
            initialdir=str(carpeta_respaldos()), filetypes=[('Respaldo SQLite', '*.db')]
        )
        if not archivo:
            return
        try:
            carpeta = preparar_prueba_respaldo(archivo)
        except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
            messagebox.showerror('No se pudo preparar la prueba', str(exc), parent=self)
            return
        try:
            if EMPAQUETADO:
                comando = [sys.executable, '--prueba', str(carpeta)]
                entorno = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1')
            else:
                comando = [sys.executable, str(carpeta / Path(__file__).name)]
                entorno = None
            subprocess.Popen(comando, cwd=carpeta, env=entorno)
        except OSError as exc:
            messagebox.showerror('Copia preparada, no se pudo abrir',
                f'La copia de prueba se encuentra en:\n{carpeta}\n\n{exc}', parent=self)

    def abrir_carpeta_respaldos(self):
        try:
            carpeta = carpeta_respaldos()
            carpeta.mkdir(parents=True, exist_ok=True)
            if sys.platform == 'win32':
                os.startfile(str(carpeta))
            else:
                comando = 'open' if sys.platform == 'darwin' else 'xdg-open'
                subprocess.run([comando, str(carpeta)], check=True, timeout=10)
        except Exception as exc:
            messagebox.showerror('No se pudo abrir la carpeta',
                f'Ubicacion: {carpeta_respaldos()}\n\n{exc}')

    def limpiar_base(self):
        respuesta = messagebox.askyesno(
            "Confirmar limpieza",
            "Esto borrara stock, numeros y asignaciones.\n\n"
            "Los eventos y distancias se conservaran.\n"
            "Se creara y verificara un respaldo antes de borrar.\n\n"
            "Seguro que queres continuar?"
        )

        if not respuesta:
            return

        try:
            respaldo = limpiar_inventario_protegido()
        except Exception as exc:
            messagebox.showerror('Limpieza cancelada',
                f'No se completo la limpieza. Los cambios de borrado se revirtieron.\n\n{exc}')
            return

        messagebox.showinfo(
            "Base limpiada",
            f"Se limpiaron stock, numeros y asignaciones correctamente.\n\nRespaldo previo:\n{respaldo}"
        )

        self.mostrar_inicio()


def ejecutar_app():
    app = AppPMC()
    if app.inicio_correcto:
        app.mainloop()


if __name__ == "__main__":
    try:
        if EMPAQUETADO and sys.argv[1:]:
            if len(sys.argv) != 3 or sys.argv[1] != '--prueba':
                raise ValueError('Argumentos de inicio no validos.')
            seleccionar_base_de_prueba(sys.argv[2])
    except (ValueError, OSError) as exc:
        messagebox.showerror('No se pudo abrir Zeus', str(exc))
    else:
        ejecutar_app()

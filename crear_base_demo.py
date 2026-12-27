"""Crea una base con datos ficticios para probar Zeus sin el inventario real.

Uso: python crear_base_demo.py   (despues: python app_pmc_v2.py)
Nunca reemplaza una base existente.
"""
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import app_pmc_v2 as zeus

ESQUEMA = """
CREATE TABLE eventos (
    id_evento INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre_evento TEXT NOT NULL UNIQUE,
    fecha_evento TEXT
);
CREATE TABLE distancias (
    id_distancia INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre_distancia TEXT NOT NULL UNIQUE
);
CREATE TABLE eventos_distancias (
    id_evento_distancia INTEGER PRIMARY KEY AUTOINCREMENT,
    id_evento INTEGER NOT NULL REFERENCES eventos(id_evento),
    id_distancia INTEGER NOT NULL REFERENCES distancias(id_distancia),
    UNIQUE(id_evento, id_distancia)
);
CREATE TABLE rangos_stock (
    id_rango_stock INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo_elemento TEXT NOT NULL CHECK(tipo_elemento IN ('DORSAL','CHIP','NUMERO')),
    numero_desde INTEGER NOT NULL,
    numero_hasta INTEGER NOT NULL,
    color TEXT,
    estado TEXT NOT NULL DEFAULT 'DISPONIBLE',
    observacion TEXT,
    fecha_carga TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE asignaciones_evento (
    id_asignacion INTEGER PRIMARY KEY AUTOINCREMENT,
    id_evento INTEGER NOT NULL REFERENCES eventos(id_evento),
    id_distancia INTEGER NOT NULL REFERENCES distancias(id_distancia),
    tipo_elemento TEXT NOT NULL,
    color TEXT,
    numero_desde INTEGER NOT NULL,
    numero_hasta INTEGER NOT NULL,
    cantidad INTEGER NOT NULL,
    estado TEXT NOT NULL DEFAULT 'ASIGNADO',
    observacion TEXT,
    fecha_asignacion TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE numeros_stock (
    id_numero_stock INTEGER PRIMARY KEY AUTOINCREMENT,
    id_rango_stock INTEGER NOT NULL,
    tipo_elemento TEXT NOT NULL CHECK(tipo_elemento IN ('DORSAL','CHIP','NUMERO')),
    numero INTEGER NOT NULL, color TEXT,
    estado TEXT NOT NULL DEFAULT 'DISPONIBLE'
        CHECK(estado IN ('DISPONIBLE','ASIGNADO','USADO','SOBRANTE','DESCARTADO')),
    observacion TEXT, id_asignacion INTEGER,
    FOREIGN KEY(id_rango_stock) REFERENCES rangos_stock(id_rango_stock),
    UNIQUE(id_rango_stock, numero)
);
CREATE INDEX idx_stock_busqueda ON numeros_stock(tipo_elemento,color,estado,numero);
"""

DISTANCIAS = ['5K', '10K', '21K', 'NIÑOS']
# (nombre, dias desde hoy, distancias)
EVENTOS = [
    ('CORRIDA DEMO DEL LAGO', 30, ['5K', '10K', '21K']),
    ('CIRCUITO DEMO NOCTURNO', 65, ['5K', '10K']),
    ('DESAFIO DEMO FAMILIAR', 110, ['5K', 'NIÑOS']),
]
# (tipo, desde, hasta, color, observacion)
LOTES = [
    ('NUMERO', 1, 1500, 'ROJO', 'Caja 1'),
    ('NUMERO', 2001, 3200, 'AZUL', 'Caja 2'),
    ('NUMERO', 5001, 5800, 'VERDE', 'Caja 3'),
    ('NUMERO', 500, 799, 'BLANCO', 'Infantil'),
    ('NUMERO', 1201, 1700, 'ROJO', 'Caja 4: comparte numeros con la caja 1'),
    ('DORSAL', 6001, 6600, 'AMARILLO', 'Sin chip'),
    ('CHIP', 1, 1200, None, 'Chips sueltos'),
]
# (evento, distancia, color, cantidad)
ASIGNACIONES = [
    ('CORRIDA DEMO DEL LAGO', '5K', 'ROJO', 600),
    ('CORRIDA DEMO DEL LAGO', '10K', 'AZUL', 450),
    ('CORRIDA DEMO DEL LAGO', '21K', 'VERDE', 300),
    ('CIRCUITO DEMO NOCTURNO', '10K', 'AZUL', 350),
    ('DESAFIO DEMO FAMILIAR', 'NIÑOS', 'BLANCO', 120),
]


def crear_base_demo():
    base = Path(zeus.DB_NAME)
    if base.exists():
        raise SystemExit(f'Ya existe una base y no se modifico: {base}')
    with closing(sqlite3.connect(base)) as db:
        db.executescript(ESQUEMA)
        with db:
            distancias = {n: db.execute('INSERT INTO distancias (nombre_distancia) VALUES (?)', (n,)).lastrowid
                          for n in DISTANCIAS}
            eventos = {}
            for nombre, dias, incluidas in EVENTOS:
                fecha = (date.today() + timedelta(days=dias)).isoformat()
                eventos[nombre] = db.execute(
                    'INSERT INTO eventos (nombre_evento, fecha_evento) VALUES (?,?)', (nombre, fecha)).lastrowid
                db.executemany('INSERT INTO eventos_distancias (id_evento, id_distancia) VALUES (?,?)',
                               [(eventos[nombre], distancias[d]) for d in incluidas])
            for tipo, desde, hasta, color, nota in LOTES:
                lote = db.execute("""INSERT INTO rangos_stock
                    (tipo_elemento,numero_desde,numero_hasta,color,observacion) VALUES (?,?,?,?,?)""",
                    (tipo, desde, hasta, color, nota)).lastrowid
                db.executemany("""INSERT INTO numeros_stock
                    (id_rango_stock,tipo_elemento,numero,color,observacion) VALUES (?,?,?,?,?)""",
                    [(lote, tipo, n, color, nota) for n in range(desde, hasta + 1)])
    # Las tablas auxiliares y las asignaciones usan el mismo codigo que la aplicacion.
    zeus.preparar_disponibilidad()
    with closing(zeus.conectar()) as db:
        for evento, distancia, color, cantidad in ASIGNACIONES:
            plan = zeus.planificar_stock(db, color, cantidad, eventos[evento])
            zeus.guardar_plan(db, eventos[evento], distancias[distancia], plan, 'Datos de demostracion')
    print(f'Base de demostracion creada: {base}')


if __name__ == '__main__':
    crear_base_demo()

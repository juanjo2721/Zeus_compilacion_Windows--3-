import sqlite3
from pathlib import Path

DB_NAME = Path(__file__).resolve().parent / "pmc_inventario_v2.db"

VIEW_SQL = """
CREATE VIEW vista_disponibilidad_stock AS
WITH ordenados AS (
    SELECT id_rango_stock, tipo_elemento, color, estado, numero,
           numero - ROW_NUMBER() OVER (
               PARTITION BY id_rango_stock, tipo_elemento, color, estado
               ORDER BY numero
           ) AS grupo
    FROM numeros_stock
    WHERE estado = 'DISPONIBLE' AND tipo_elemento = 'NUMERO'
)
SELECT id_rango_stock, tipo_elemento, color, estado,
       MIN(numero) AS desde, MAX(numero) AS hasta, COUNT(*) AS cantidad
FROM ordenados
GROUP BY id_rango_stock, tipo_elemento, color, estado, grupo
"""

def actualizar_esquema(ruta=DB_NAME):
    """Quita la unicidad global, conservando la unicidad dentro de cada lote."""
    db = sqlite3.connect(str(ruta))
    try:
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='numeros_stock'").fetchone()
        if not ddl:
            raise RuntimeError("No existe numeros_stock. Inicializá la base antes de migrar.")
        if 'UNIQUE (tipo_elemento, numero, color)' in ddl[0]:
            db.execute('PRAGMA foreign_keys=OFF')
            with db:
                db.execute('DROP VIEW IF EXISTS vista_disponibilidad_stock')
                db.execute("""CREATE TABLE numeros_stock_nueva (
                    id_numero_stock INTEGER PRIMARY KEY AUTOINCREMENT,
                    id_rango_stock INTEGER NOT NULL,
                    tipo_elemento TEXT NOT NULL CHECK(tipo_elemento IN ('DORSAL','CHIP','NUMERO')),
                    numero INTEGER NOT NULL, color TEXT,
                    estado TEXT NOT NULL DEFAULT 'DISPONIBLE'
                        CHECK(estado IN ('DISPONIBLE','ASIGNADO','USADO','SOBRANTE','DESCARTADO')),
                    observacion TEXT, id_asignacion INTEGER,
                    FOREIGN KEY(id_rango_stock) REFERENCES rangos_stock(id_rango_stock),
                    UNIQUE(id_rango_stock, numero)
                )""")
                db.execute("""INSERT INTO numeros_stock_nueva
                    SELECT id_numero_stock,id_rango_stock,tipo_elemento,numero,
                           color,estado,observacion,id_asignacion FROM numeros_stock""")
                db.execute('DROP TABLE numeros_stock')
                db.execute('ALTER TABLE numeros_stock_nueva RENAME TO numeros_stock')
                db.execute('CREATE INDEX IF NOT EXISTS idx_stock_busqueda ON numeros_stock(tipo_elemento,color,estado,numero)')
                db.execute(VIEW_SQL)
        else:
            with db:
                db.execute('DROP VIEW IF EXISTS vista_disponibilidad_stock')
                db.execute(VIEW_SQL)
        db.execute('PRAGMA foreign_keys=ON')
        errores = db.execute('PRAGMA foreign_key_check').fetchall()
        if errores:
            raise RuntimeError(f'Integridad referencial: {errores[:3]}')
    finally:
        db.close()

if __name__ == '__main__':
    actualizar_esquema()
    print('Migración completada.')

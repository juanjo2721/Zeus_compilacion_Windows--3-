"""Pruebas de las fechas de eventos. Uso: python -m unittest"""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app_pmc_v2 as zeus


class FechasDeEventos(unittest.TestCase):
    def test_acepta_los_dos_formatos(self):
        for texto in ('2026-11-21', '21-11-2026', '21/11/2026', ' 21-11-2026 '):
            self.assertEqual(zeus.normalizar_fecha(texto), '2026-11-21')
        self.assertEqual(zeus.normalizar_fecha('1-2-2026'), '2026-02-01')

    def test_rechaza_fechas_invalidas(self):
        for texto in ('', None, '31-02-2026', '21-11-26', '11-21-2026', 'noviembre'):
            with self.assertRaises(ValueError):
                zeus.normalizar_fecha(texto)

    def test_convierte_las_fechas_guardadas_sin_tocar_las_ilegibles(self):
        with tempfile.TemporaryDirectory() as carpeta:
            base = str(Path(carpeta) / 'prueba.db')
            with patch.object(zeus, 'DB_NAME', base):
                with closing(sqlite3.connect(base)) as db, db:
                    db.execute('CREATE TABLE eventos (id_evento INTEGER PRIMARY KEY, fecha_evento TEXT)')
                    db.executemany('INSERT INTO eventos (fecha_evento) VALUES (?)',
                                   [('21-11-2026',), ('2026-01-01',), ('a confirmar',), (None,)])
                zeus.normalizar_fechas_eventos()
                zeus.normalizar_fechas_eventos()  # repetirla no cambia nada
                with closing(sqlite3.connect(base)) as db:
                    fechas = [f for f, in db.execute('SELECT fecha_evento FROM eventos ORDER BY id_evento')]
        self.assertEqual(fechas, ['2026-11-21', '2026-01-01', 'a confirmar', None])


if __name__ == '__main__':
    unittest.main()

"""Pruebas de la ficha que Zeus exporta para Poseidon. Uso: python -m unittest"""
import sqlite3
import unittest
from contextlib import closing

import app_pmc_v2 as zeus


class FichaParaPoseidon(unittest.TestCase):
    def test_lee_los_km_del_nombre(self):
        casos = {'5K': 5, '10 km': 10, '21,1K': 21.1, '42.195 KM': 42.195, 'MEDIA MARATON 21K': 21,
                 'NIÑOS': None, '100 METROS': None, '3 KILOS': None}
        for nombre, km in casos.items():
            self.assertEqual(zeus.km_de_distancia(nombre), km, nombre)

    def test_arma_la_ficha_del_evento_elegido(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE eventos (id_evento INTEGER PRIMARY KEY, nombre_evento TEXT, fecha_evento TEXT);
                CREATE TABLE distancias (id_distancia INTEGER PRIMARY KEY, nombre_distancia TEXT);
                CREATE TABLE eventos_distancias (id_evento INTEGER, id_distancia INTEGER);
                INSERT INTO eventos VALUES (1,'CORRIDA DEMO','2027-06-13'), (2,'OTRA','a confirmar');
                INSERT INTO distancias VALUES (1,'NIÑOS'), (2,'5K'), (3,'10K');
                INSERT INTO eventos_distancias VALUES (1,1), (1,2), (1,3), (2,2);
            """)
            ficha = zeus.ficha_poseidon(db, 1)
            sin_fecha = zeus.ficha_poseidon(db, 2)
            with self.assertRaises(ValueError):
                zeus.ficha_poseidon(db, 99)
        self.assertEqual((ficha['name'], ficha['date']), ('CORRIDA DEMO', '2027-06-13'))
        self.assertEqual([(d['label'], d['km']) for d in ficha['distances']],
                         [('10K', 10), ('5K', 5), ('NIÑOS', None)])
        self.assertEqual(sin_fecha['date'], '')
        self.assertEqual(len(sin_fecha['distances']), 1)


if __name__ == '__main__':
    unittest.main()

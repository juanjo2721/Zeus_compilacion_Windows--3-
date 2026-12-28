"""Pruebas de cancelaciones con sobrantes y de la tabla eventos_distancias. Uso: python -m unittest"""
import contextlib
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app_pmc_v2 as zeus
import crear_base_demo


class ConBaseTemporal(unittest.TestCase):
    def setUp(self):
        carpeta = tempfile.TemporaryDirectory()
        self.addCleanup(carpeta.cleanup)
        self.base = Path(carpeta.name) / 'pmc_inventario_v2.db'
        parche = patch.object(zeus, 'DB_NAME', str(self.base))
        parche.start()
        self.addCleanup(parche.stop)
        with patch.object(crear_base_demo, 'ASIGNACIONES', []), contextlib.redirect_stdout(io.StringIO()):
            crear_base_demo.crear_base_demo()

    def consultar(self, sql, *datos):
        with closing(sqlite3.connect(self.base)) as db, db:
            return db.execute(sql, datos).fetchall()

    def tiene_tabla(self, base):
        with closing(sqlite3.connect(base)) as db:
            return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='eventos_distancias'").fetchall())


class CancelarConSobrantes(ConBaseTemporal):
    """Lote VERDE 5001-5800. El evento 1 usa 5001-5006 y deja 5007-5010 como sobrantes."""

    def setUp(self):
        super().setUp()
        self.origen = self.asignar(evento=1, cantidad=10)
        zeus.AppPMC.finalizar_asignacion(None, self.origen, 5006)

    def asignar(self, evento, cantidad):
        with closing(zeus.conectar()) as db:
            plan = zeus.planificar_stock(db, 'VERDE', cantidad, evento)
            zeus.guardar_plan(db, evento, 1, plan, 'prueba')
        return self.consultar('SELECT MAX(id_asignacion) FROM asignaciones_evento')[0][0]

    def activas(self):
        return [i for i, in self.consultar(
            "SELECT id_asignacion FROM asignaciones_evento WHERE estado='ASIGNADO' ORDER BY 1")]

    def stock(self, desde=5001, hasta=5020):
        return self.consultar("""SELECT numero, estado, id_asignacion FROM numeros_stock
            WHERE color='VERDE' AND numero BETWEEN ? AND ? ORDER BY numero""", desde, hasta)

    def anular_rango(self, evento, desde, hasta):
        with closing(zeus.conectar()) as db:
            plan = zeus.plan_cambio_asignaciones(db, 'CANCELAR', evento, 1, desde, hasta)
        return zeus.aplicar_cambio_asignaciones('CANCELAR', evento, 1, desde, hasta, 'prueba', plan)

    def test_los_sobrantes_vuelven_a_su_evento_de_origen(self):
        antes = self.stock()
        self.asertar_sobrantes(antes)
        zeus.AppPMC.cancelar_asignacion(None, self.asignar(evento=2, cantidad=4))
        self.assertEqual(self.stock(), antes)

    def asertar_sobrantes(self, stock):
        self.assertEqual([n for n, e, a in stock if (e, a) == ('SOBRANTE', self.origen)],
                         [5007, 5008, 5009, 5010])

    def test_una_asignacion_mixta_devuelve_cada_numero_a_su_estado(self):
        antes = self.stock()
        self.asignar(evento=2, cantidad=9)
        for asignacion in self.activas():
            zeus.AppPMC.cancelar_asignacion(None, asignacion)
        self.assertEqual(self.stock(), antes)

    def test_anular_un_tramo_solo_devuelve_ese_tramo(self):
        antes = self.stock(5008, 5009)
        self.asignar(evento=2, cantidad=4)
        self.anular_rango(2, 5008, 5009)
        self.assertEqual(self.stock(5008, 5009), antes)
        self.assertEqual([e for _, e, _ in self.stock(5007, 5010)],
                         ['ASIGNADO', 'SOBRANTE', 'SOBRANTE', 'ASIGNADO'])
        for asignacion in self.activas():
            zeus.AppPMC.cancelar_asignacion(None, asignacion)
        self.asertar_sobrantes(self.stock())

    def test_los_sobrantes_devueltos_se_pueden_marcar_como_usados(self):
        zeus.AppPMC.cancelar_asignacion(None, self.asignar(evento=2, cantidad=4))
        with closing(zeus.conectar()) as db:
            plan = zeus.plan_cambio_asignaciones(db, 'USAR_SOBRANTES', 1, 1, 5007, 5010)
        self.assertEqual(sum(len(s) for _, _, s in plan), 4)

    def test_vuelven_al_ultimo_evento_que_los_dejo_como_sobrantes(self):
        segunda = self.asignar(evento=2, cantidad=4)
        zeus.AppPMC.finalizar_asignacion(None, segunda, 5008)
        zeus.AppPMC.cancelar_asignacion(None, self.asignar(evento=3, cantidad=2))
        self.assertEqual(self.stock(5009, 5010),
                         [(5009, 'SOBRANTE', segunda), (5010, 'SOBRANTE', segunda)])

    def test_el_mensaje_no_dice_que_todo_quedo_disponible(self):
        mensaje = zeus.AppPMC.cancelar_asignacion(None, self.asignar(evento=2, cantidad=4))
        self.assertIn('SOBRANTE', mensaje)


class TablaEventosDistancias(ConBaseTemporal):
    def setUp(self):
        super().setUp()
        self.consultar('DROP TABLE eventos_distancias')

    def test_el_inicio_crea_la_tabla_que_falta(self):
        zeus.inicializar_base_protegida()
        self.assertTrue(self.tiene_tabla(self.base))
        self.assertIn('correctamente', zeus.AppPMC.asignar_distancia_evento(None, 'CORRIDA DEMO DEL LAGO', '5K'))

    def test_el_respaldo_normal_avisa_que_tabla_falta(self):
        with self.assertRaisesRegex(RuntimeError, 'eventos_distancias'):
            zeus.crear_respaldo()

    def test_no_se_prueba_un_respaldo_sin_la_tabla(self):
        anterior = zeus.inicializar_base_protegida()
        self.assertFalse(self.tiene_tabla(anterior))
        with self.assertRaisesRegex(RuntimeError, 'eventos_distancias'):
            zeus.preparar_prueba_respaldo(anterior)


if __name__ == '__main__':
    unittest.main()

"""Testes dos serviços (stdlib unittest — rode com `python -m unittest -v`)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from database import db
from services import AVISO_SAUDE, alerta_service
from services.notifiers import EmailNotifier, WhatsAppNotifier
from services.vacina_service import (
    APLICADA, ATRASADA, FUTURA, PROXIMA, VENCE_HOJE,
    adicionar_meses, calcular_cronograma, carregar_calendario, classificar_dose, descrever_prazo,
)
from services.validacao import normalizar_whatsapp, whatsapp_e164


class TestMotorVacinal(unittest.TestCase):
    def test_calendario_carrega_doses_obrigatorias(self):
        ids = {d.id for d in carregar_calendario()}
        for esperado in ["bcg_unica", "hepb_nascer", "penta_d1", "rota_d2", "menc_d1",
                         "febre_amarela_d1", "triplice_viral_d1", "tetra_viral", "dtp_r2", "varicela_d2"]:
            self.assertIn(esperado, ids)

    def test_adicionar_meses_fim_de_mes(self):
        self.assertEqual(adicionar_meses(date(2025, 1, 31), 1), date(2025, 2, 28))
        self.assertEqual(adicionar_meses(date(2024, 1, 31), 1), date(2024, 2, 29))
        self.assertEqual(adicionar_meses(date(2025, 11, 15), 3), date(2026, 2, 15))

    def test_classificacao(self):
        prazo, inicio = date(2026, 3, 30), date(2026, 2, 13)
        f = lambda hoje, ap=False: classificar_dose(aplicada=ap, inicio_alerta=inicio, prazo_limite=prazo, hoje=hoje)
        self.assertEqual(f(date(2026, 1, 1)), FUTURA)
        self.assertEqual(f(date(2026, 2, 13)), PROXIMA)
        self.assertEqual(f(date(2026, 3, 30)), VENCE_HOJE)
        self.assertEqual(f(date(2026, 3, 31)), ATRASADA)
        self.assertEqual(f(date(2026, 3, 31), True), APLICADA)

    def test_cronograma_com_registro(self):
        nasc = date(2026, 1, 10)
        cron = {d.vacina_id: d for d in calcular_cronograma(
            nasc, {"bcg_unica": {"data_aplicacao": "2026-01-10", "lote": "X1"}}, hoje=date(2026, 3, 1))}
        self.assertEqual(cron["bcg_unica"].status, APLICADA)
        self.assertEqual(cron["hepb_nascer"].status, ATRASADA)
        self.assertTrue(cron["hepb_nascer"].fora_idade_maxima)
        self.assertEqual(cron["penta_d1"].data_prevista, date(2026, 3, 10))
        self.assertEqual(cron["penta_d1"].status, PROXIMA)
        self.assertIn("recomendada em 9 dias", descrever_prazo(cron["penta_d1"]))
        self.assertEqual(cron["febre_amarela_d1"].status, FUTURA)

    def test_whatsapp(self):
        self.assertEqual(normalizar_whatsapp("(11) 98765-4321"), "11987654321")
        self.assertEqual(normalizar_whatsapp("+55 11 98765-4321"), "11987654321")
        self.assertEqual(whatsapp_e164("11987654321"), "5511987654321")
        with self.assertRaises(ValueError):
            normalizar_whatsapp("98765-4321")


class BaseDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "teste.db"

    def tearDown(self):
        self.tmp.cleanup()


class TestPerfis(BaseDB):
    def test_limite_de_4_criancas_por_perfil(self):
        p = db.criar_perfil("Ana", canal_preferido="Nenhum", db_path=self.db_path)
        for i in range(4):
            db.criar_crianca(p, f"Criança {i}", "2026-01-01", db_path=self.db_path)
        with self.assertRaises(db.LimiteCriancasExcedido):
            db.criar_crianca(p, "Quinta", "2026-01-01", db_path=self.db_path)
        # mover uma criança de outro perfil para um perfil cheio também é bloqueado
        p2 = db.criar_perfil("Bia", db_path=self.db_path)
        c = db.criar_crianca(p2, "Outra", "2026-01-01", db_path=self.db_path)
        with self.assertRaises(db.LimiteCriancasExcedido):
            db.atualizar_crianca(c, perfil_id=p, db_path=self.db_path)
        # remover libera a vaga
        db.excluir_crianca(db.listar_criancas(p, self.db_path)[0]["id"], db_path=self.db_path)
        db.criar_crianca(p, "Nova", "2026-01-01", db_path=self.db_path)
        self.assertEqual(db.contar_criancas(p, self.db_path), 4)

    def test_excluir_perfil_remove_criancas_em_cascata(self):
        p = db.criar_perfil("Ana", db_path=self.db_path)
        c = db.criar_crianca(p, "Bebê", "2026-01-01", db_path=self.db_path)
        db.registrar_aplicacao(c, "bcg_unica", "2026-01-01", db_path=self.db_path)
        db.excluir_perfil(p, db_path=self.db_path)
        self.assertEqual(db.listar_criancas(db_path=self.db_path), [])
        self.assertEqual(db.registros_por_crianca(self.db_path), {})

    def test_migracao_banco_v1(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE criancas (id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL,
                data_nascimento TEXT NOT NULL, responsavel TEXT NOT NULL, whatsapp TEXT, email TEXT,
                canal_preferido TEXT NOT NULL DEFAULT 'Nenhum', criado_em TEXT NOT NULL, atualizado_em TEXT NOT NULL);
            CREATE TABLE registros_vacinacao (id INTEGER PRIMARY KEY AUTOINCREMENT,
                crianca_id INTEGER NOT NULL REFERENCES criancas(id) ON DELETE CASCADE, vacina_id TEXT NOT NULL,
                data_aplicacao TEXT NOT NULL, lote TEXT, unidade_saude TEXT, observacao TEXT,
                criado_em TEXT NOT NULL, UNIQUE (crianca_id, vacina_id));
            INSERT INTO criancas VALUES (1,'A','2026-01-01','Mãe','11987654321',NULL,'WhatsApp','x','x');
            INSERT INTO criancas VALUES (2,'B','2025-01-01','Mãe','11987654321',NULL,'WhatsApp','x','x');
            INSERT INTO criancas VALUES (3,'C','2024-01-01','Pai',NULL,'p@x.com','E-mail','x','x');
            INSERT INTO registros_vacinacao VALUES (1,2,'bcg_unica','2025-01-01',NULL,NULL,NULL,'x');
        """)
        conn.commit()
        conn.close()
        perfis = db.listar_perfis(self.db_path)
        self.assertEqual(sorted(p["total_criancas"] for p in perfis), [1, 2])
        mae = next(p for p in perfis if p["responsavel"] == "Mãe")
        self.assertEqual([c["nome"] for c in db.listar_criancas(mae["id"], self.db_path)], ["A", "B"])
        self.assertIn("bcg_unica", db.listar_registros(2, self.db_path))
        # FK do registro continua apontando para `criancas`
        db.excluir_crianca(2, db_path=self.db_path)
        self.assertEqual(db.registros_por_crianca(self.db_path), {})


class TestAlertas(BaseDB):
    def setUp(self):
        super().setUp()
        self.hoje = date(2026, 12, 1)
        self.perfil = db.criar_perfil("Ana Teste", "11987654321", "ana@example.com", "Ambos",
                                      nome="Família Teste", db_path=self.db_path)
        nasc = self.hoje - timedelta(days=30)
        self.c1 = db.criar_crianca(self.perfil, "Bebê Um", nasc.isoformat(), db_path=self.db_path)
        db.registrar_aplicacao(self.c1, "bcg_unica", nasc.isoformat(), db_path=self.db_path)
        # Segunda criança: recomendações dos 2 meses chegam em 5 dias
        self.nasc2 = adicionar_meses(self.hoje, -2) + timedelta(days=5)
        self.c2 = db.criar_crianca(self.perfil, "Bebê Dois", self.nasc2.isoformat(), db_path=self.db_path)
        db.registrar_aplicacao(self.c2, "bcg_unica", self.nasc2.isoformat(), db_path=self.db_path)
        db.registrar_aplicacao(self.c2, "hepb_nascer", self.nasc2.isoformat(), db_path=self.db_path)

    def _notifs(self):
        return {"WhatsApp": WhatsAppNotifier(dry_run=True), "E-mail": EmailNotifier(dry_run=True)}

    def test_mensagem_consolidada_por_perfil(self):
        planejados = alerta_service.planejar_alertas(self.hoje, "dry-run", self.db_path)
        self.assertEqual({a.canal for a in planejados}, {"WhatsApp", "E-mail"})  # 1 por canal, não por criança
        for a in planejados:
            self.assertIn(AVISO_SAUDE, a.mensagem)
            self.assertIn("Bebê Um", a.mensagem)
            self.assertIn("Bebê Dois", a.mensagem)
            self.assertEqual(a.criancas, ["Bebê Um", "Bebê Dois"])
        email = next(a for a in planejados if a.canal == "E-mail")
        self.assertIn("2 crianças", email.assunto)

    def test_idempotencia(self):
        r1 = alerta_service.executar_rotina(self.hoje, db_path=self.db_path, notificadores=self._notifs())
        self.assertEqual(r1.mensagens_simuladas, 2)
        self.assertGreater(r1.doses_notificadas, 0)
        r2 = alerta_service.executar_rotina(self.hoje, db_path=self.db_path, notificadores=self._notifs())
        self.assertEqual(r2.mensagens_simuladas, 0)
        self.assertEqual(r2.duplicados_evitados, r1.doses_notificadas)

    def test_novo_alerta_quando_a_vacina_chega_na_data(self):
        """Antecedência → aviso; dias depois sem mudança → nada; data recomendada → novo aviso."""
        n = lambda dia: alerta_service.executar_rotina(
            dia, db_path=self.db_path, notificadores=self._notifs(), perfil_id=self.perfil)
        n(self.hoje)
        r_meio = n(self.hoje + timedelta(days=2))
        self.assertNotIn("Bebê Dois", " ".join(r_meio.detalhes))
        data_prevista = adicionar_meses(self.nasc2, 2)
        r_data = n(data_prevista)
        self.assertIn("Bebê Dois", " ".join(r_data.detalhes))
        msg = db.listar_log_alertas(perfil_id=self.perfil, db_path=self.db_path)[0]["mensagem"]
        self.assertIn("já pode ser aplicada", msg)

    def test_envio_real_sem_credenciais_gera_erro_e_nao_bloqueia(self):
        notifs = {"WhatsApp": WhatsAppNotifier(dry_run=False), "E-mail": EmailNotifier(dry_run=False)}
        notifs["WhatsApp"].config.evolution_apikey = ""
        notifs["E-mail"].config.host = ""
        r = alerta_service.executar_rotina(self.hoje, db_path=self.db_path, notificadores=notifs)
        self.assertEqual(r.erros, 2)
        planejados = alerta_service.planejar_alertas(self.hoje, "real", self.db_path)
        self.assertTrue(all(a.itens_a_enviar for a in planejados))


if __name__ == "__main__":
    unittest.main()

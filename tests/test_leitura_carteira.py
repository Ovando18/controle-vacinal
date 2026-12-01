"""Testes da leitura da carteira por foto (sem chamar a API: cliente falso)."""
from __future__ import annotations

import io
import json
import unittest
from datetime import date
from types import SimpleNamespace

from services import leitura_carteira as lc

NASC = date(2025, 11, 21)
HOJE = date(2026, 12, 1)


class ClienteFalso:
    """Imita client.beta.messages.create e guarda os parâmetros recebidos."""

    def __init__(self, resposta_json=None, stop_reason="end_turn"):
        self.chamadas = []
        texto = json.dumps(resposta_json or {"nome_crianca": "", "data_nascimento": "", "doses": [],
                                             "observacoes_gerais": ""})
        self._resp = SimpleNamespace(stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=texto)])
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.chamadas.append(kwargs)
        return self._resp


def _png(largura=3000, altura=2000) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (largura, altura), "white").save(buf, format="PNG")
    return buf.getvalue()


def _dose(vid, data, conf="alta", lote="L1"):
    return {"vacina_id": vid, "texto_lido": vid, "data_aplicacao": data, "lote": lote,
            "unidade_saude": "UBS", "confianca": conf, "observacao": ""}


class TestPreparoImagem(unittest.TestCase):
    def test_reduz_e_converte_para_jpeg(self):
        img = lc.preparar_imagem(_png(), "foto.png")
        self.assertEqual(img.media_type, "image/jpeg")
        from PIL import Image

        self.assertLessEqual(max(Image.open(io.BytesIO(img.dados)).size), lc.LADO_MAXIMO_PX)

    def test_arquivo_invalido(self):
        with self.assertRaises(lc.ErroLeituraCarteira):
            lc.preparar_imagem(b"nao e imagem", "x.jpg")


class TestValidacao(unittest.TestCase):
    def test_sugestoes_e_alertas(self):
        bruto = {"nome_crianca": "Laura Souza", "data_nascimento": "2025-11-21", "observacoes_gerais": "", "doses": [
            _dose("bcg_unica", "2025-11-21"),                 # ok -> sugerida
            _dose("hepb_nascer", "2025-11-22"),               # já registrada -> não sugerida
            _dose("penta_d1", "", conf="media"),              # sem data
            _dose("vip_d1", "2026-01-22", conf="baixa"),      # baixa confiança
            _dose("rota_d1", "2024-01-01"),                   # antes do nascimento
            _dose("nao_identificada", "2026-05-15"),          # fora do calendário
            _dose("menc_d1", "2026-02-22"), _dose("menc_d1", "2026-02-23"),  # duplicada
            _dose("xyz_inexistente", "2026-02-22"),           # id inválido
        ]}
        existentes = {"hepb_nascer": {"data_aplicacao": "2025-11-21"}}
        r = lc.validar_leitura(bruto, NASC, existentes, "Laura Souza (fictícia)", HOJE)
        sug = {d.vacina_id for d in r.sugeridas}
        self.assertEqual(sug, {"bcg_unica"})
        por = {d.texto_lido: d for d in r.doses}
        self.assertIn("Já registrada", " ".join(por["hepb_nascer"].alertas))
        self.assertIn("Data não identificada", " ".join(por["penta_d1"].alertas))
        self.assertIn("baixa confiança", " ".join(por["vip_d1"].alertas))
        self.assertIn("anterior ao nascimento", " ".join(por["rota_d1"].alertas))
        self.assertIsNone(por["nao_identificada"].vacina_id)
        self.assertIsNone(por["xyz_inexistente"].vacina_id)
        self.assertEqual(r.avisos, [])  # nome e nascimento conferem

    def test_aviso_nome_e_nascimento_divergentes(self):
        r = lc.validar_leitura({"nome_crianca": "Pedro Lima", "data_nascimento": "2024-03-03",
                                "doses": [], "observacoes_gerais": ""}, NASC, {}, "Laura Souza", HOJE)
        texto = " ".join(r.avisos)
        self.assertIn("nascimento lida", texto)
        self.assertIn("não parece ser o desta criança", texto)

    def test_confirmacao(self):
        itens = [
            {"linha": 1, "vacina_id": "bcg_unica", "data_aplicacao": NASC},
            {"linha": 2, "vacina_id": "bcg_unica", "data_aplicacao": NASC},
            {"linha": 3, "vacina_id": None, "data_aplicacao": None},
            {"linha": 4, "vacina_id": "penta_d1", "data_aplicacao": date(2030, 1, 1)},
        ]
        erros = " ".join(lc.validar_itens_confirmados(itens, NASC, HOJE))
        self.assertIn("Linha 2: dose repetida", erros)
        self.assertIn("Linha 3: selecione", erros)
        self.assertIn("Linha 3: informe a data", erros)
        self.assertIn("Linha 4: a data deve", erros)
        self.assertEqual(lc.validar_itens_confirmados(itens[:1], NASC, HOJE), [])


class TestLeitorClaude(unittest.TestCase):
    def test_requisicao_e_resposta(self):
        cliente = ClienteFalso({"nome_crianca": "", "data_nascimento": "", "observacoes_gerais": "",
                                "doses": [_dose("bcg_unica", "2025-11-21")]})
        leitor = lc.ClaudeLeitorCarteira(modelo="claude-opus-5-5", effort="high", fallbacks="default", client=cliente)
        imgs = [lc.preparar_imagem(_png(800, 600)), lc.preparar_imagem(_png(800, 600))]
        r = lc.ler_carteira(imgs, NASC, {}, leitor=leitor, hoje=HOJE)
        self.assertEqual([d.vacina_id for d in r.sugeridas], ["bcg_unica"])
        p = cliente.chamadas[0]
        self.assertEqual(p["model"], "claude-opus-5-5")
        self.assertEqual(p["fallbacks"], "default")
        self.assertEqual(p["output_config"]["effort"], "high")
        schema = p["output_config"]["format"]["schema"]
        enum = schema["properties"]["doses"]["items"]["properties"]["vacina_id"]["enum"]
        self.assertIn("penta_d1", enum)
        self.assertIn(lc.NAO_IDENTIFICADA, enum)
        blocos = p["messages"][0]["content"]
        self.assertEqual(sum(1 for b in blocos if b["type"] == "image"), 2)
        self.assertEqual(blocos[-1]["type"], "text")
        self.assertIn("2025-11-21", blocos[-1]["text"])

    def test_sem_fallback_quando_desativado(self):
        cliente = ClienteFalso()
        lc.ler_carteira([lc.preparar_imagem(_png(100, 100))], NASC,
                        leitor=lc.ClaudeLeitorCarteira(fallbacks="", client=cliente), hoje=HOJE)
        self.assertNotIn("fallbacks", cliente.chamadas[0])
        self.assertNotIn("betas", cliente.chamadas[0])

    def test_recusa_vira_erro_amigavel(self):
        leitor = lc.ClaudeLeitorCarteira(client=ClienteFalso(stop_reason="refusal"))
        with self.assertRaises(lc.ErroLeituraCarteira):
            lc.ler_carteira([lc.preparar_imagem(_png(100, 100))], NASC, leitor=leitor, hoje=HOJE)

    def test_limites_de_imagens(self):
        leitor = lc.ClaudeLeitorCarteira(client=ClienteFalso())
        with self.assertRaises(lc.ErroLeituraCarteira):
            lc.ler_carteira([], NASC, leitor=leitor)
        img = lc.preparar_imagem(_png(100, 100))
        with self.assertRaises(lc.ErroLeituraCarteira):
            lc.ler_carteira([img] * (lc.MAX_IMAGENS + 1), NASC, leitor=leitor)


class TestDemonstracao(unittest.TestCase):
    def test_demo_gera_doses_ate_hoje(self):
        r = lc.ler_carteira([], NASC, leitor=lc.LeitorDemonstracao(HOJE), hoje=HOJE)
        self.assertTrue(r.simulado)
        self.assertTrue(r.sugeridas)
        self.assertTrue(all(d.data_aplicacao <= HOJE for d in r.doses if d.data_aplicacao))
        self.assertTrue(any(d.vacina_id is None for d in r.doses))


if __name__ == "__main__":
    unittest.main()

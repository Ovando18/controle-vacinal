"""Popula o banco com perfis e crianças fictícias para teste imediato.

    python seed.py            # só popula se o banco estiver vazio
    python seed.py --reset    # apaga tudo e recria os dados fictícios

Cria 2 perfis:
  • "Família Souza"    — 3 crianças (recém-nascida, 1 ano e 4 anos) + 1 vaga livre
  • "Família Oliveira" — 1 criança (4 meses)

As datas são relativas a HOJE, para que sempre existam doses em todos os
status (Aplicada, Vence hoje, Próxima do prazo, Atrasada e Futura).
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta

from database import db
from services.vacina_service import adicionar_meses, calcular_cronograma, resumir_status

ATE_6_MESES = [
    "penta_d1", "vip_d1", "pneumo10_d1", "rota_d1", "menc_d1",
    "penta_d2", "vip_d2", "pneumo10_d2", "rota_d2", "menc_d2",
    "penta_d3", "vip_d3",
]


def _aplicar(crianca_id: int, nasc: date, vacina_ids: list[str], ubs: str, atraso_dias: int = 0) -> None:
    """Registra as doses na data prevista (+ atraso opcional)."""
    previstas = {d.vacina_id: d.data_prevista for d in calcular_cronograma(nasc)}
    for i, vid in enumerate(vacina_ids):
        db.registrar_aplicacao(
            crianca_id,
            vid,
            (previstas[vid] + timedelta(days=atraso_dias)).isoformat(),
            lote=f"LT{nasc.year % 100:02d}{i + 1:03d}",
            unidade_saude=ubs,
        )


def popular(hoje: date | None = None) -> list[int]:
    hoje = hoje or date.today()

    # ---------------- Perfil 1: Família Souza (3 crianças) -----------------
    p1 = db.criar_perfil(
        "Mariana Souza", whatsapp="11987650001", email="mariana.souza@example.com",
        canal_preferido="Ambos", nome="Família Souza",
    )
    # 1) Recém-nascida (30 dias): BCG aplicada; Hepatite B "Vence hoje".
    nasc = hoje - timedelta(days=30)
    c = db.criar_crianca(p1, "Helena Souza (fictícia)", nasc.isoformat())
    _aplicar(c, nasc, ["bcg_unica"], "Maternidade Municipal")

    # 2) ~1 ano: em dia até 6 meses, Febre Amarela ATRASADA, doses dos 12 meses no período.
    nasc = adicionar_meses(hoje, -12) - timedelta(days=10)
    c = db.criar_crianca(p1, "Laura Souza (fictícia)", nasc.isoformat())
    _aplicar(c, nasc, ["bcg_unica", "hepb_nascer"], "Hospital Regional")
    _aplicar(c, nasc, ATE_6_MESES, "UBS Centro", atraso_dias=1)

    # 3) ~4 anos: tudo até 15 meses aplicado, exceto Hepatite A (ATRASADA);
    #    doses dos 4 anos recomendadas em 10 dias (Próxima do prazo).
    nasc = adicionar_meses(hoje, -48) + timedelta(days=10)
    c = db.criar_crianca(p1, "Pedro Souza (fictício)", nasc.isoformat())
    _aplicar(c, nasc, ["bcg_unica", "hepb_nascer"], "Hospital Regional")
    _aplicar(
        c, nasc,
        ATE_6_MESES + ["febre_amarela_d1", "triplice_viral_d1", "pneumo10_reforco", "menc_reforco",
                       "dtp_r1", "vop_r1", "tetra_viral"],
        "UBS Centro", atraso_dias=2,
    )

    # ---------------- Perfil 2: Família Oliveira (1 criança) ---------------
    p2 = db.criar_perfil(
        "Carlos Oliveira", whatsapp="21998760002", email=None,
        canal_preferido="WhatsApp", nome="Família Oliveira",
    )
    # 4) ~4 meses: Pneumo 10 D1 ATRASADA, doses dos 4 meses próximas.
    nasc = adicionar_meses(hoje, -4) + timedelta(days=5)
    c = db.criar_crianca(p2, "Miguel Oliveira (fictício)", nasc.isoformat())
    _aplicar(c, nasc, ["bcg_unica", "hepb_nascer"], "Maternidade Municipal")
    _aplicar(c, nasc, ["penta_d1", "vip_d1", "rota_d1", "menc_d1"], "UBS Jardim das Flores", atraso_dias=3)

    return [p1, p2]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset", action="store_true", help="apaga todos os dados antes de popular")
    args = parser.parse_args()

    caminho = db.inicializar_banco()
    if args.reset:
        db.limpar_banco()
        print("Banco limpo.")
    elif db.listar_perfis():
        print(f"O banco {caminho} já possui perfis cadastrados. Use --reset para recriar os dados fictícios.")
        return

    popular()
    print(f"Banco populado em: {caminho}\n")
    registros = db.registros_por_crianca()
    for p in db.listar_perfis():
        print(f"Perfil #{p['id']} {p['nome']} — {p['responsavel']} "
              f"(alerta: {p['canal_preferido']}, {p['total_criancas']}/{db.MAX_CRIANCAS_POR_PERFIL} crianças)")
        for i, c in enumerate(db.listar_criancas(p["id"]), 1):
            resumo = resumir_status(calcular_cronograma(c["data_nascimento"], registros.get(c["id"], {})))
            texto = ", ".join(f"{k}: {v}" for k, v in resumo.items() if v)
            print(f"   Aba {i}: {c['nome']} (nasc. {c['data_nascimento']}) -> {texto}")


if __name__ == "__main__":
    main()

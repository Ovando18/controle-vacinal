"""Rotina de alertas: varre pendências, aplica idempotência e dispara notificações.

Os alertas são CONSOLIDADOS POR PERFIL: o responsável recebe uma única mensagem
por canal, agrupando as doses de todas as crianças do perfil (até 4).

Pode ser executada pelo agendador (cron / Agendador de Tarefas):

    python -m services.alerta_service              # modo definido no .env (padrão: simulação)
    python -m services.alerta_service --dry-run    # força simulação
    python -m services.alerta_service --real       # força envio real
    python -m services.alerta_service --perfil 2   # apenas um perfil
    python services/alerta_service.py --data 2026-12-15

Ciclo de alertas de cada dose (chave de idempotência gravada em ``log_alertas``):
    1. "Próxima do prazo" (antecedência)  -> 1 aviso quando entra na janela de alerta
    2. "Próxima do prazo" (data chegou)   -> 1 aviso quando a data recomendada chega
    3. "Vence hoje"                       -> 1 aviso no último dia do prazo
    4. "Atrasada"                         -> 1 lembrete por semana (ISO)

    chave = crianca_id : vacina_id : canal : status : janela : modo
"""
from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # permite `python services/alerta_service.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from database import db
from services import AVISO_SAUDE
from services.notifiers import CANAL_EMAIL, CANAL_WHATSAPP, Notificador, criar_notificadores, dry_run_padrao
from services.validacao import formatar_whatsapp
from services.vacina_service import (
    ATRASADA,
    PROXIMA,
    STATUS_ICONES,
    STATUS_ORDEM,
    STATUS_PENDENTES,
    VENCE_HOJE,
    DoseCronograma,
    calcular_cronograma,
    descrever_prazo,
    filtrar_pendencias,
    hoje_local,
    idade_formatada,
    para_data,
)

logger = logging.getLogger(__name__)

CANAIS_POR_PREFERENCIA = {
    "WhatsApp": [CANAL_WHATSAPP],
    "E-mail": [CANAL_EMAIL],
    "Ambos": [CANAL_WHATSAPP, CANAL_EMAIL],
    "Nenhum": [],
}


# --- Idempotência -----------------------------------------------------------
def janela_idempotencia(dose: DoseCronograma, hoje: date) -> str:
    if dose.status == PROXIMA:
        if dose.no_periodo_de_aplicacao:
            return f"prevista-{dose.data_prevista.isoformat()}"
        return f"inicio-{dose.inicio_alerta.isoformat()}"
    if dose.status == VENCE_HOJE:
        return hoje.isoformat()
    if dose.status == ATRASADA:
        ano, semana, _ = hoje.isocalendar()
        return f"{ano}-W{semana:02d}"
    return hoje.isoformat()


def chave_idempotencia(crianca_id: int, dose: DoseCronograma, canal: str, hoje: date, modo: str) -> str:
    return ":".join(
        [str(crianca_id), dose.vacina_id, canal, dose.status, janela_idempotencia(dose, hoje), modo]
    )


# --- Estruturas -------------------------------------------------------------
@dataclass
class ItemAlerta:
    crianca: dict
    dose: DoseCronograma
    chave: str
    ja_enviado: bool = False


@dataclass
class AlertaPlanejado:
    """Uma mensagem (por perfil e canal) agrupando doses de várias crianças."""

    perfil: dict
    canal: str
    destinatario: Optional[str]
    itens: list[ItemAlerta]
    assunto: str = ""
    mensagem: str = ""

    @property
    def itens_a_enviar(self) -> list[ItemAlerta]:
        return [i for i in self.itens if not i.ja_enviado]

    @property
    def criancas(self) -> list[str]:
        return list(dict.fromkeys(i.crianca["nome"] for i in self.itens))

    @property
    def problema(self) -> Optional[str]:
        if not self.destinatario:
            return f"Perfil sem {self.canal} cadastrado"
        return None


# --- Mensagens --------------------------------------------------------------
def _agrupar_por_crianca(itens: list[ItemAlerta]) -> list[tuple[dict, list[DoseCronograma]]]:
    grupos: dict[int, tuple[dict, list[DoseCronograma]]] = {}
    for it in itens:
        grupos.setdefault(it.crianca["id"], (it.crianca, []))[1].append(it.dose)
    for _, doses in grupos.values():
        doses.sort(key=lambda d: (STATUS_ORDEM.index(d.status), d.prazo_limite))
    return list(grupos.values())


def _linha_dose(d: DoseCronograma, marcador: str) -> str:
    return (
        f"{marcador} {STATUS_ICONES.get(d.status, '')} {d.nome_completo} "
        f"(idade recomendada: {d.idade_label.lower()}): {descrever_prazo(d)}"
    )


def montar_mensagem_whatsapp(perfil: dict, itens: list[ItemAlerta], hoje: date) -> str:
    primeiro_nome = (perfil.get("responsavel") or "").split(" ")[0] or "Olá"
    grupos = _agrupar_por_crianca(itens)
    partes = [f"Olá, {primeiro_nome}! 💉", "Lembrete de vacinação:"]
    for crianca, doses in grupos:
        partes += ["", f"👶 *{crianca['nome']}* ({idade_formatada(crianca['data_nascimento'], hoje)})"]
        partes += [_linha_dose(d, "•") for d in doses]
    partes += [
        "",
        "Leve a Caderneta de Vacinação à Unidade Básica de Saúde (UBS) mais próxima.",
        "",
        f"_{AVISO_SAUDE}_",
    ]
    return "\n".join(partes)


def montar_email(perfil: dict, itens: list[ItemAlerta], hoje: date) -> tuple[str, str]:
    grupos = _agrupar_por_crianca(itens)
    alvo = grupos[0][0]["nome"] if len(grupos) == 1 else f"{len(grupos)} crianças"
    n_atrasadas = sum(1 for i in itens if i.dose.status == ATRASADA)
    if n_atrasadas:
        assunto = f"[Vacinação] {alvo}: {n_atrasadas} dose(s) em atraso"
    elif any(i.dose.status == VENCE_HOJE for i in itens):
        assunto = f"[Vacinação] {alvo}: prazo de vacina vence hoje"
    else:
        assunto = f"[Vacinação] {alvo}: vacinas a aplicar em breve"

    corpo = [
        f"Olá, {perfil.get('responsavel') or 'responsável'},",
        "",
        f"Este é um lembrete automático do perfil \"{perfil.get('nome')}\" sobre as vacinas que precisam de atenção:",
    ]
    for crianca, doses in grupos:
        corpo += [
            "",
            f"{crianca['nome']} — nascimento {para_data(crianca['data_nascimento']).strftime('%d/%m/%Y')}, "
            f"{idade_formatada(crianca['data_nascimento'], hoje)}",
            *[_linha_dose(d, "  -") for d in doses],
        ]
    corpo += [
        "",
        "Procure a Unidade Básica de Saúde (UBS) mais próxima levando a Caderneta de Vacinação.",
        "",
        "—",
        AVISO_SAUDE,
    ]
    return assunto, "\n".join(corpo)


# --- Planejamento -----------------------------------------------------------
def doses_alertaveis(cronograma: list[DoseCronograma]) -> list[DoseCronograma]:
    """Pendências que geram alerta automático.

    Doses que passaram da idade máxima permitida pelo PNI não geram alerta
    automático (exigem avaliação profissional), mas continuam visíveis na caderneta.
    """
    return [d for d in filtrar_pendencias(cronograma, STATUS_PENDENTES) if not d.fora_idade_maxima]


def planejar_alertas(
    hoje: Optional[date] = None,
    modo: Optional[str] = None,
    db_path=None,
    perfil_id: Optional[int] = None,
) -> list[AlertaPlanejado]:
    """Monta (sem enviar) os alertas do dia — um por perfil e canal.

    A mensagem contém apenas as doses ainda NÃO notificadas na janela; se todas
    já foram, mostra o conjunto completo (útil para pré-visualização).
    """
    hoje = para_data(hoje) if hoje else hoje_local()
    modo = modo or ("dry-run" if dry_run_padrao() else "real")
    registros = db.registros_por_crianca(db_path)
    criancas = db.listar_criancas(perfil_id, db_path)
    planejados: list[AlertaPlanejado] = []

    for perfil in db.listar_perfis(db_path):
        if perfil_id is not None and perfil["id"] != perfil_id:
            continue
        canais = CANAIS_POR_PREFERENCIA.get(perfil["canal_preferido"], [])
        if not canais:
            continue
        pendencias: list[tuple[dict, DoseCronograma]] = []
        for crianca in (c for c in criancas if c["perfil_id"] == perfil["id"]):
            cron = calcular_cronograma(crianca["data_nascimento"], registros.get(crianca["id"], {}), hoje)
            pendencias += [(crianca, d) for d in doses_alertaveis(cron)]
        if not pendencias:
            continue

        for canal in canais:
            itens = [ItemAlerta(c, d, chave_idempotencia(c["id"], d, canal, hoje, modo)) for c, d in pendencias]
            enviadas = db.chaves_ja_enviadas([i.chave for i in itens], db_path)
            for i in itens:
                i.ja_enviado = i.chave in enviadas
            conteudo = [i for i in itens if not i.ja_enviado] or itens
            alerta = AlertaPlanejado(
                perfil, canal, perfil.get("whatsapp") if canal == CANAL_WHATSAPP else perfil.get("email"), itens
            )
            if canal == CANAL_WHATSAPP:
                alerta.assunto = f"Vacinação — {perfil['nome']}"
                alerta.mensagem = montar_mensagem_whatsapp(perfil, conteudo, hoje)
            else:
                alerta.assunto, alerta.mensagem = montar_email(perfil, conteudo, hoje)
            planejados.append(alerta)
    return planejados


# --- Execução ---------------------------------------------------------------
@dataclass
class RelatorioExecucao:
    data_referencia: date
    modo: str
    mensagens_enviadas: int = 0
    mensagens_simuladas: int = 0
    erros: int = 0
    doses_notificadas: int = 0
    duplicados_evitados: int = 0
    sem_contato: int = 0
    detalhes: list[str] = field(default_factory=list)

    def resumo(self) -> str:
        return (
            f"[{self.data_referencia.isoformat()} | modo={self.modo}] "
            f"enviadas={self.mensagens_enviadas} simuladas={self.mensagens_simuladas} "
            f"erros={self.erros} doses_notificadas={self.doses_notificadas} "
            f"duplicados_evitados={self.duplicados_evitados} sem_contato={self.sem_contato}"
        )


def executar_rotina(
    hoje: Optional[date] = None,
    dry_run: Optional[bool] = None,
    db_path=None,
    notificadores: Optional[dict[str, Notificador]] = None,
    perfil_id: Optional[int] = None,
) -> RelatorioExecucao:
    """Varre pendências do dia e dispara as notificações necessárias."""
    hoje = para_data(hoje) if hoje else hoje_local()
    notificadores = notificadores or criar_notificadores(dry_run=dry_run)
    modo = next(iter(notificadores.values())).modo
    rel = RelatorioExecucao(hoje, modo)

    for alerta in planejar_alertas(hoje, modo, db_path, perfil_id):
        nome = alerta.perfil["nome"]
        a_enviar = alerta.itens_a_enviar
        rel.duplicados_evitados += len(alerta.itens) - len(a_enviar)
        if not a_enviar:
            continue
        if alerta.problema:
            rel.sem_contato += 1
            rel.detalhes.append(f"⚠️ {nome} / {alerta.canal}: {alerta.problema}")
            continue

        resultado = notificadores[alerta.canal].enviar(alerta.destinatario, alerta.assunto, alerta.mensagem)

        gravados = 0
        for item in a_enviar:
            if db.registrar_log_alerta(
                crianca_id=item.crianca["id"],
                vacina_id=item.dose.vacina_id,
                status_dose=item.dose.status,
                canal=alerta.canal,
                destinatario=alerta.destinatario,
                modo=modo,
                resultado=resultado.resultado,
                chave_idempotencia=item.chave,
                detalhe=resultado.detalhe,
                mensagem=alerta.mensagem,
                db_path=db_path,
            ):
                gravados += 1
            else:
                rel.duplicados_evitados += 1

        if resultado.sucesso:
            rel.doses_notificadas += gravados
            if resultado.simulado:
                rel.mensagens_simuladas += 1
            else:
                rel.mensagens_enviadas += 1
            destino = formatar_whatsapp(alerta.destinatario) if alerta.canal == CANAL_WHATSAPP else alerta.destinatario
            criancas = ", ".join(dict.fromkeys(i.crianca["nome"] for i in a_enviar))
            rel.detalhes.append(
                f"{'🧪' if resultado.simulado else '📤'} {nome} / {alerta.canal} → {destino}: "
                f"{len(a_enviar)} dose(s) — {criancas}"
            )
        else:
            rel.erros += 1
            rel.detalhes.append(f"❌ {nome} / {alerta.canal}: {resultado.detalhe}")

    logger.info(rel.resumo())
    return rel


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Rotina diária de alertas de vacinação.")
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument("--dry-run", action="store_true", help="força modo simulação")
    grupo.add_argument("--real", action="store_true", help="força envio real (requer credenciais no .env)")
    parser.add_argument("--data", help="data de referência AAAA-MM-DD (padrão: hoje)")
    parser.add_argument("--perfil", type=int, help="processa apenas o perfil com este id")
    parser.add_argument("--db", help="arquivo SQLite ou URL postgresql:// (padrão: DATABASE_URL ou vacinas.db)")
    parser.add_argument("--resumo", action="store_true",
                        help="imprime só os totais, sem nomes, telefones ou mensagens (use em logs compartilhados)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING if args.resumo else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dry_run = True if args.dry_run else (False if args.real else None)
    rel = executar_rotina(hoje=args.data, dry_run=dry_run, db_path=args.db, perfil_id=args.perfil)
    print(rel.resumo())
    if not args.resumo:
        for linha in rel.detalhes:
            print("  " + linha)
    return 1 if rel.erros else 0


if __name__ == "__main__":
    sys.exit(main())

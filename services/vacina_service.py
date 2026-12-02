"""Motor puro de cálculo do cronograma vacinal.

Este módulo NÃO depende do Streamlit nem do banco de dados: recebe a data de
nascimento e os registros de aplicação e devolve o cronograma classificado.
Assim pode ser reutilizado por uma API (FastAPI), um job agendado ou um app.

Regras de classificação (para doses sem registro de aplicação):

    inicio_alerta = data_prevista - dias_antecedencia_alerta
    prazo_limite  = data_prevista + janela_dias

    hoje == prazo_limite                 -> "Vence hoje"
    hoje >  prazo_limite                 -> "Atrasada"
    inicio_alerta <= hoje < prazo_limite -> "Próxima do prazo"
    hoje <  inicio_alerta                -> "Futura"
"""
from __future__ import annotations

import calendar
import json
import os
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

CALENDARIO_PADRAO = Path(__file__).resolve().parent.parent / "data" / "calendario_vacinal.json"

# --- Status -----------------------------------------------------------------
APLICADA = "Aplicada"
VENCE_HOJE = "Vence hoje"
PROXIMA = "Próxima do prazo"
ATRASADA = "Atrasada"
FUTURA = "Futura"

#: Ordem de prioridade (mais urgente primeiro).
STATUS_ORDEM = [ATRASADA, VENCE_HOJE, PROXIMA, FUTURA, APLICADA]
#: Status que exigem atenção / geram alertas.
STATUS_PENDENTES = (ATRASADA, VENCE_HOJE, PROXIMA)

STATUS_CORES = {
    APLICADA: "#2e7d32",
    VENCE_HOJE: "#e65100",
    PROXIMA: "#f9a825",
    ATRASADA: "#c62828",
    FUTURA: "#757575",
}
STATUS_ICONES = {
    APLICADA: "✅",
    VENCE_HOJE: "⏰",
    PROXIMA: "🟡",
    ATRASADA: "🔴",
    FUTURA: "⚪",
}


# --- Modelos ----------------------------------------------------------------
@dataclass(frozen=True)
class DoseCalendario:
    """Uma linha do Calendário Nacional de Vacinação."""

    id: str
    vacina: str
    dose: str
    idade_label: str
    idade_meses: int
    idade_dias: int
    janela_dias: int
    dias_antecedencia_alerta: int
    idade_maxima_dias: Optional[int] = None
    protege_contra: str = ""
    observacoes: str = ""

    @property
    def nome_completo(self) -> str:
        return f"{self.vacina} — {self.dose}"


@dataclass
class DoseCronograma:
    """Dose do calendário projetada para uma criança específica."""

    vacina_id: str
    vacina: str
    dose: str
    idade_label: str
    data_prevista: date
    inicio_alerta: date
    prazo_limite: date
    status: str
    dias_para_prazo: int
    dias_para_data_prevista: int = 0
    data_limite_idade: Optional[date] = None
    fora_idade_maxima: bool = False
    data_aplicacao: Optional[date] = None
    lote: Optional[str] = None
    unidade_saude: Optional[str] = None
    protege_contra: str = ""
    observacoes: str = ""

    @property
    def nome_completo(self) -> str:
        return f"{self.vacina} — {self.dose}"

    @property
    def pendente(self) -> bool:
        return self.status in STATUS_PENDENTES

    @property
    def no_periodo_de_aplicacao(self) -> bool:
        """A data recomendada já chegou e o prazo ainda não venceu."""
        return self.status == PROXIMA and self.dias_para_data_prevista <= 0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k, v in d.items():
            if isinstance(v, date):
                d[k] = v.isoformat()
        return d


# --- Utilidades de data -----------------------------------------------------
def fuso_app():
    """Fuso do app (APP_TZ, padrão America/Sao_Paulo). Servidores na nuvem rodam em UTC."""
    from zoneinfo import ZoneInfo

    return ZoneInfo(os.getenv("APP_TZ") or "America/Sao_Paulo")


def agora_local() -> datetime:
    return datetime.now(fuso_app()).replace(tzinfo=None)


def hoje_local() -> date:
    """Data de hoje no fuso do app (use no lugar de date.today())."""
    return agora_local().date()


def para_data(valor: Any) -> date:
    """Converte str ISO (AAAA-MM-DD), datetime ou date em ``date``."""
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    if isinstance(valor, str):
        return date.fromisoformat(valor.strip()[:10])
    raise TypeError(f"Valor de data inválido: {valor!r}")


def adicionar_meses(d: date, meses: int) -> date:
    """Soma meses de calendário (31/01 + 1 mês = 28 ou 29/02)."""
    total = d.month - 1 + meses
    ano = d.year + total // 12
    mes = total % 12 + 1
    dia = min(d.day, calendar.monthrange(ano, mes)[1])
    return date(ano, mes, dia)


def idade_formatada(data_nascimento: Any, hoje: Optional[date] = None) -> str:
    nasc = para_data(data_nascimento)
    hoje = hoje or hoje_local()
    if hoje < nasc:
        return "ainda não nasceu"
    meses = (hoje.year - nasc.year) * 12 + (hoje.month - nasc.month)
    if hoje.day < nasc.day:
        meses -= 1
    if meses < 1:
        dias = (hoje - nasc).days
        return f"{dias} dia{'s' if dias != 1 else ''}"
    anos, meses_rest = divmod(meses, 12)
    partes = []
    if anos:
        partes.append(f"{anos} ano{'s' if anos > 1 else ''}")
    if meses_rest:
        partes.append(f"{meses_rest} {'mês' if meses_rest == 1 else 'meses'}")
    return " e ".join(partes)


# --- Calendário -------------------------------------------------------------
@lru_cache(maxsize=8)
def _carregar_calendario_cache(caminho: str) -> tuple[DoseCalendario, ...]:
    with open(caminho, encoding="utf-8") as f:
        bruto = json.load(f)
    doses = bruto["doses"] if isinstance(bruto, dict) else bruto
    campos = DoseCalendario.__dataclass_fields__.keys()
    resultado = []
    ids = set()
    for item in doses:
        dose = DoseCalendario(**{k: item.get(k) for k in campos if k in item})
        if dose.id in ids:
            raise ValueError(f"ID de dose duplicado no calendário: {dose.id}")
        ids.add(dose.id)
        resultado.append(dose)
    return tuple(resultado)


def carregar_calendario(caminho: Optional[str | Path] = None) -> list[DoseCalendario]:
    """Lê o JSON do calendário vacinal (com cache)."""
    return list(_carregar_calendario_cache(str(Path(caminho or CALENDARIO_PADRAO).resolve())))


def carregar_metadata_calendario(caminho: Optional[str | Path] = None) -> dict:
    with open(caminho or CALENDARIO_PADRAO, encoding="utf-8") as f:
        bruto = json.load(f)
    return bruto.get("metadata", {}) if isinstance(bruto, dict) else {}


def obter_dose(vacina_id: str, calendario: Optional[Iterable[DoseCalendario]] = None) -> DoseCalendario:
    for dose in calendario or carregar_calendario():
        if dose.id == vacina_id:
            return dose
    raise KeyError(f"Dose não encontrada no calendário: {vacina_id}")


# --- Motor ------------------------------------------------------------------
def classificar_dose(
    *, aplicada: bool, inicio_alerta: date, prazo_limite: date, hoje: date
) -> str:
    if aplicada:
        return APLICADA
    if hoje == prazo_limite:
        return VENCE_HOJE
    if hoje > prazo_limite:
        return ATRASADA
    if hoje >= inicio_alerta:
        return PROXIMA
    return FUTURA


def calcular_cronograma(
    data_nascimento: Any,
    registros: Optional[Mapping[str, Mapping[str, Any]]] = None,
    hoje: Optional[date] = None,
    calendario: Optional[Iterable[DoseCalendario]] = None,
) -> list[DoseCronograma]:
    """Gera o cronograma individual classificado.

    :param data_nascimento: date ou string ISO.
    :param registros: ``{vacina_id: {"data_aplicacao", "lote", "unidade_saude"}}``.
    :param hoje: data de referência (injetável para testes).
    :param calendario: lista de ``DoseCalendario`` (padrão: JSON do projeto).
    """
    nasc = para_data(data_nascimento)
    hoje = para_data(hoje) if hoje else hoje_local()
    registros = registros or {}
    calendario = list(calendario) if calendario is not None else carregar_calendario()

    cronograma: list[DoseCronograma] = []
    for dose in calendario:
        data_prevista = adicionar_meses(nasc, dose.idade_meses) + timedelta(days=dose.idade_dias)
        inicio_alerta = data_prevista - timedelta(days=dose.dias_antecedencia_alerta)
        prazo_limite = data_prevista + timedelta(days=dose.janela_dias)
        data_limite_idade = (
            nasc + timedelta(days=dose.idade_maxima_dias) if dose.idade_maxima_dias else None
        )

        reg = registros.get(dose.id)
        aplicada = bool(reg)
        status = classificar_dose(
            aplicada=aplicada, inicio_alerta=inicio_alerta, prazo_limite=prazo_limite, hoje=hoje
        )
        cronograma.append(
            DoseCronograma(
                vacina_id=dose.id,
                vacina=dose.vacina,
                dose=dose.dose,
                idade_label=dose.idade_label,
                data_prevista=data_prevista,
                inicio_alerta=inicio_alerta,
                prazo_limite=prazo_limite,
                status=status,
                dias_para_prazo=(prazo_limite - hoje).days,
                dias_para_data_prevista=(data_prevista - hoje).days,
                data_limite_idade=data_limite_idade,
                fora_idade_maxima=bool(
                    not aplicada and data_limite_idade and hoje > data_limite_idade
                ),
                data_aplicacao=para_data(reg["data_aplicacao"]) if reg and reg.get("data_aplicacao") else None,
                lote=(reg or {}).get("lote"),
                unidade_saude=(reg or {}).get("unidade_saude"),
                protege_contra=dose.protege_contra,
                observacoes=dose.observacoes,
            )
        )
    cronograma.sort(key=lambda d: (d.data_prevista, d.vacina, d.dose))
    return cronograma


def resumir_status(cronograma: Iterable[DoseCronograma]) -> dict[str, int]:
    resumo = {s: 0 for s in STATUS_ORDEM}
    for d in cronograma:
        resumo[d.status] += 1
    return resumo


def filtrar_pendencias(
    cronograma: Iterable[DoseCronograma], status: Iterable[str] = STATUS_PENDENTES
) -> list[DoseCronograma]:
    alvo = set(status)
    pend = [d for d in cronograma if d.status in alvo]
    pend.sort(key=lambda d: (STATUS_ORDEM.index(d.status), d.prazo_limite))
    return pend


def descrever_prazo(dose: DoseCronograma) -> str:
    """Texto curto e humano sobre o prazo (usado em tela e mensagens)."""
    n = dose.dias_para_prazo
    if dose.status == APLICADA:
        return f"aplicada em {dose.data_aplicacao.strftime('%d/%m/%Y')}" if dose.data_aplicacao else "aplicada"
    if n == 0:
        return "prazo vence HOJE"
    if n < 0:
        return f"atrasada há {-n} dia{'s' if -n != 1 else ''}"
    prazo = f"prazo até {dose.prazo_limite.strftime('%d/%m/%Y')} ({n} dia{'s' if n != 1 else ''})"
    if dose.status == PROXIMA:
        p = dose.dias_para_data_prevista
        if p > 0:
            return f"recomendada em {p} dia{'s' if p != 1 else ''} ({dose.data_prevista.strftime('%d/%m/%Y')}); {prazo}"
        return f"já pode ser aplicada; {prazo}"
    return prazo

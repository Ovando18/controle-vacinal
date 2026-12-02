"""Painel de Controle Vacinal Infantil (Streamlit).

Este arquivo contém APENAS a camada de interface. Regras de negócio ficam em
``services/`` e persistência em ``database/``.

Organização: cada PERFIL (responsável + contatos + canal de alerta) comporta até
4 crianças, cada uma com sua caderneta em uma aba própria.

    streamlit run app.py
"""
from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from database import db
from services import AVISO_SAUDE, alerta_service
from services import auth_service as auth
from services.notifiers import CANAL_EMAIL, CANAL_WHATSAPP, criar_notificadores, dry_run_padrao
from services.vacina_service import (
    APLICADA,
    STATUS_CORES,
    STATUS_ICONES,
    STATUS_ORDEM,
    STATUS_PENDENTES,
    DoseCronograma,
    calcular_cronograma,
    carregar_metadata_calendario,
    descrever_prazo,
    filtrar_pendencias,
    hoje_local,
    idade_formatada,
)
from services.validacao import formatar_whatsapp, normalizar_email, normalizar_whatsapp
from services import leitura_carteira as lc
from services.vacina_service import carregar_calendario

st.set_page_config(page_title="Controle Vacinal Infantil", page_icon="💉", layout="wide")
try:
    db.inicializar_banco()
except Exception as _exc:  # noqa: BLE001
    st.error(f"Não foi possível conectar ao banco de dados ({db.get_db_path()}). "
             "Confira DATABASE_URL nos Secrets/.env.")
    st.caption(f"{type(_exc).__name__}: {str(_exc)[:300]}")
    st.stop()

PAGINAS = ["📊 Visão Geral", "📒 Cadernetas", "👨‍👩‍👧 Perfil", "🔔 Central de Alertas"]
PAG_CONTA = "👤 Minha conta"
PAG_USUARIOS = "🛡️ Usuários"
DATA_BR = "%d/%m/%Y"
MAX = db.MAX_CRIANCAS_POR_PERFIL


# --- Helpers de UI ----------------------------------------------------------
def aviso_saude(rodape: bool = False) -> None:
    if rodape:
        st.divider()
        st.caption(f"⚕️ {AVISO_SAUDE}")
    else:
        st.info(f"⚕️ {AVISO_SAUDE}")


def fmt_data(d) -> str:
    return d.strftime(DATA_BR) if d else "—"


def fmt_iso(s: str) -> str:
    return date.fromisoformat(s).strftime(DATA_BR)


def rotulo_status(status: str) -> str:
    return f"{STATUS_ICONES.get(status, '')} {status}"


def colorir_status(valor: str) -> str:
    for status, cor in STATUS_CORES.items():
        if isinstance(valor, str) and valor.endswith(status):
            return f"background-color: {cor}22; color: {cor}; font-weight: 600"
    return ""


def tabela_colorida(df: pd.DataFrame, coluna: str = "Status"):
    return df.style.map(colorir_status, subset=[coluna])


COLUNAS = {"Status": st.column_config.TextColumn("Status", width=165)}


def contar(cron: list[DoseCronograma]) -> dict[str, int]:
    return {s: sum(1 for d in cron if d.status == s) for s in STATUS_ORDEM}


def chips_status(cont: dict[str, int]) -> None:
    st.markdown(" &nbsp; ".join(
        f"<span style='background:{STATUS_CORES[s]}22;color:{STATUS_CORES[s]};padding:2px 10px;"
        f"border-radius:12px;font-weight:600;white-space:nowrap'>{STATUS_ICONES[s]} {s}: {cont[s]}</span>"
        for s in STATUS_ORDEM
    ), unsafe_allow_html=True)


def icone_urgencia(cron: list[DoseCronograma]) -> str:
    """Ícone do status mais urgente da criança (usado no título da aba)."""
    for s in STATUS_PENDENTES:
        if any(d.status == s for d in cron):
            return STATUS_ICONES[s]
    return "✅"


def abas(rotulos: list[str], padrao: str | None = None):
    """st.tabs mantendo a aba ativa após um rerun (quando a versão suportar)."""
    try:
        return st.tabs(rotulos, default=padrao if padrao in rotulos else None)
    except TypeError:  # Streamlit sem o parâmetro `default`
        return st.tabs(rotulos)


def validar_contatos(resp: str, whats: str, email: str, canal: str):
    erros, w, e = [], None, None
    if not resp.strip():
        erros.append("Informe o nome do responsável.")
    try:
        w = normalizar_whatsapp(whats)
    except ValueError as ex:
        erros.append(str(ex))
    try:
        e = normalizar_email(email)
    except ValueError as ex:
        erros.append(str(ex))
    if not erros:
        if canal in ("WhatsApp", "Ambos") and not w:
            erros.append("Canal WhatsApp selecionado: informe o número.")
        if canal in ("E-mail", "Ambos") and not e:
            erros.append("Canal E-mail selecionado: informe o e-mail.")
    return erros, w, e


def form_perfil(chave: str, base: dict | None = None):
    base = base or {}
    c1, c2 = st.columns(2)
    nome = c1.text_input("Nome do perfil", value=base.get("nome", ""), placeholder="Ex.: Família Souza",
                         key=f"{chave}_nome", help="Se vazio, usa o nome do responsável.")
    resp = c2.text_input("Nome do responsável *", value=base.get("responsavel", ""), key=f"{chave}_resp")
    whats = c1.text_input("WhatsApp (com DDD)", value=formatar_whatsapp(base.get("whatsapp")),
                          placeholder="(11) 98765-4321", key=f"{chave}_whats")
    email = c2.text_input("E-mail", value=base.get("email") or "", key=f"{chave}_email")
    canal = c1.selectbox("Canal preferido de alerta", db.CANAIS_PREFERIDOS,
                         index=db.CANAIS_PREFERIDOS.index(base.get("canal_preferido", "WhatsApp")),
                         key=f"{chave}_canal")
    return nome, resp, whats, email, canal


def salvar_novo_perfil(nome, resp, whats, email, canal) -> bool:
    erros, w, e = validar_contatos(resp, whats, email, canal)
    for msg in erros:
        st.error(msg)
    if erros:
        return False
    novo = db.criar_perfil(resp, w, e, canal, nome=nome.strip() or None, dono_id=usuario["id"])
    st.session_state["perfil_id"] = novo
    st.session_state["aba_ativa"] = ("vaga", 1)
    return True


# --- Importação da carteira por foto (IA) -----------------------------------
SEM_DOSE = "— selecione a dose —"
ICONE_CONFIANCA = {"alta": "🟢 alta", "media": "🟡 média", "baixa": "🔴 baixa"}


def _como_data(valor) -> date | None:
    from datetime import datetime as _dt

    if valor is None or (not isinstance(valor, str) and pd.isna(valor)):
        return None
    if isinstance(valor, _dt):
        return valor.date()
    if isinstance(valor, date):
        return valor
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError:
        return None


def _texto(valor) -> str:
    return "" if valor is None or (not isinstance(valor, str) and pd.isna(valor)) else str(valor).strip()


def render_importacao_foto(crianca: dict) -> None:
    cid = crianca["id"]
    chave = f"leitura_{cid}"
    nasc = date.fromisoformat(crianca["data_nascimento"])
    rotulos = {d.id: f"{d.vacina} — {d.dose} ({d.idade_label})" for d in carregar_calendario()}
    ids_por_rotulo = {v: k for k, v in rotulos.items()}
    ok_ia, motivo = lc.ia_configurada()

    # Etapa 1 — envio das fotos
    if chave not in st.session_state:
        st.caption(f"Envie fotos nítidas das páginas da caderneta (até {lc.MAX_IMAGENS}). A IA identifica as doses "
                   "já aplicadas e pré-preenche os dados — **nada é gravado sem a sua confirmação**.")
        fotos = st.file_uploader("Fotos da carteira", type=["jpg", "jpeg", "png", "webp"],
                                 accept_multiple_files=True, key=f"up_{cid}")
        modos = ["🤖 Leitura por IA (Claude)", "🧪 Demonstração (sem IA)"]
        modo = st.radio("Modo de leitura", modos, index=0 if ok_ia else 1, horizontal=True, key=f"modo_{cid}")
        usar_ia = modo == modos[0]
        if usar_ia:
            if not ok_ia:
                st.warning(motivo)
            st.caption("🔒 As fotos são enviadas à API da Anthropic somente para esta leitura e não são salvas "
                       "pelo sistema. Elas contêm dados de saúde da criança: envie apenas com autorização do responsável.")
        else:
            st.caption("A demonstração gera dados **fictícios** para testar a tela de confirmação; as fotos não são analisadas.")
        if fotos:
            st.image([f.getvalue() for f in fotos[:lc.MAX_IMAGENS]], width=150)
        desabilitado = usar_ia and (not ok_ia or not fotos)
        if st.button("🔍 Ler carteira", type="primary", disabled=desabilitado, key=f"btn_ler_{cid}"):
            st.session_state["aba_ativa"] = ("crianca", cid)
            try:
                with st.spinner("Lendo a carteira... (pode levar alguns segundos)"):
                    imagens = [lc.preparar_imagem(f.getvalue(), f.name) for f in (fotos or [])]
                    leitor = lc.ClaudeLeitorCarteira() if usar_ia else lc.LeitorDemonstracao(min(hoje, hoje_local()))
                    resultado = lc.ler_carteira(imagens, nasc, db.listar_registros(cid), crianca["nome"], leitor)
            except lc.ErroLeituraCarteira as exc:
                st.error(str(exc))
            else:
                st.session_state[chave] = resultado
                st.rerun()
        return

    # Etapa 2 — revisão e confirmação
    res: lc.ResultadoLeitura = st.session_state[chave]
    origem = "demonstração" if res.simulado else f"IA ({res.modelo})"
    st.info(f"Leitura por {origem}: {len(res.doses)} registro(s) encontrado(s), {len(res.sugeridas)} pré-selecionado(s). "
            "Revise cada linha — corrija dose, data, lote e UBS se preciso, marque **Incluir** e confirme. "
            "Você também pode adicionar linhas para doses que a leitura não encontrou.")
    for aviso in res.avisos:
        st.warning(aviso)
    if res.observacoes_gerais:
        st.caption(f"Observações da leitura: {res.observacoes_gerais}")

    base = pd.DataFrame([{
        "Incluir": d.sugerir_inclusao,
        "Dose": rotulos.get(d.vacina_id or "", SEM_DOSE),
        "Data de aplicação": d.data_aplicacao,
        "Lote": d.lote,
        "UBS": d.unidade_saude,
        "Confiança": ICONE_CONFIANCA.get(d.confianca, d.confianca),
        "Lido na carteira": d.texto_lido,
        "Atenção": " • ".join(d.alertas + ([d.observacao] if d.observacao else [])),
    } for d in res.doses], columns=["Incluir", "Dose", "Data de aplicação", "Confiança", "Atenção",
                                    "Lote", "UBS", "Lido na carteira"])
    editado = st.data_editor(
        base, key=f"editor_{cid}", hide_index=True, width="stretch", num_rows="dynamic",
        column_config={
            "Incluir": st.column_config.CheckboxColumn("Incluir", default=True, width="small"),
            "Dose": st.column_config.SelectboxColumn("Dose", options=[SEM_DOSE, *rotulos.values()],
                                                     default=SEM_DOSE, width="large"),
            "Data de aplicação": st.column_config.DateColumn("Data de aplicação", format="DD/MM/YYYY",
                                                             min_value=nasc, max_value=hoje_local()),
            "Confiança": st.column_config.TextColumn("Confiança", width="small"),
            "Atenção": st.column_config.TextColumn("Atenção", width="large"),
            "Lote": st.column_config.TextColumn("Lote", width="small"),
        },
        disabled=["Confiança", "Lido na carteira", "Atenção"],
    )

    selecionadas = [(i + 1, row) for i, row in editado.iterrows() if bool(row.get("Incluir"))]
    itens = [{
        "linha": n,
        "vacina_id": ids_por_rotulo.get(_texto(row.get("Dose"))),
        "data_aplicacao": _como_data(row.get("Data de aplicação")),
        "lote": _texto(row.get("Lote")),
        "unidade_saude": _texto(row.get("UBS")),
    } for n, row in selecionadas]
    registradas = set(db.listar_registros(cid))
    substituicoes = sum(1 for it in itens if it["vacina_id"] in registradas)

    c1, c2, _ = st.columns([2, 1, 2])
    if c1.button(f"✅ Confirmar e incluir {len(itens)} dose(s)", type="primary", disabled=not itens,
                 key=f"btn_conf_{cid}"):
        st.session_state["aba_ativa"] = ("crianca", cid)
        erros = lc.validar_itens_confirmados(itens, nasc)
        for e in erros:
            st.error(e)
        if not erros:
            obs = "Importado da foto da carteira (" + ("demonstração" if res.simulado else "IA") + ") e confirmado pelo usuário"
            for it in itens:
                db.registrar_aplicacao(cid, it["vacina_id"], it["data_aplicacao"].isoformat(),
                                       it["lote"], it["unidade_saude"], obs)
            del st.session_state[chave]
            st.toast(f"{crianca['nome']}: {len(itens)} dose(s) incluída(s) a partir da foto.", icon="📷")
            st.rerun()
    if c2.button("Descartar leitura", key=f"btn_desc_{cid}"):
        del st.session_state[chave]
        st.session_state["aba_ativa"] = ("crianca", cid)
        st.rerun()
    if substituicoes:
        st.caption(f"⚠️ {substituicoes} dose(s) marcada(s) já estão registradas e serão substituídas pelos dados da foto.")


def render_registro_manual(crianca: dict, cron: list[DoseCronograma]) -> None:
    cid = crianca["id"]
    pendentes = sorted((d for d in cron if d.status != APLICADA),
                       key=lambda d: (STATUS_ORDEM.index(d.status), d.data_prevista))
    if not pendentes:
        st.success("Todas as doses do calendário estão registradas.")
        return
    with st.form(f"form_dose_{cid}", clear_on_submit=True):
        dose_sel = st.selectbox(
            "Dose", pendentes, key=f"dose_sel_{cid}",
            format_func=lambda d: f"{STATUS_ICONES[d.status]} {d.nome_completo} ({d.idade_label})",
        )
        c1, c2 = st.columns(2)
        data_ap = c1.date_input("Data de aplicação", value=min(hoje, hoje_local()), format="DD/MM/YYYY",
                                min_value=date.fromisoformat(crianca["data_nascimento"]),
                                max_value=hoje_local(), key=f"data_ap_{cid}")
        lote = c2.text_input("Lote", key=f"lote_{cid}")
        ubs = st.text_input("Unidade de saúde / UBS", key=f"ubs_{cid}")
        obs = st.text_input("Observação (opcional)", key=f"obs_{cid}")
        if st.form_submit_button("Marcar como Aplicada", type="primary"):
            db.registrar_aplicacao(cid, dose_sel.vacina_id, data_ap.isoformat(), lote, ubs, obs)
            st.session_state["aba_ativa"] = ("crianca", cid)
            st.toast(f"{crianca['nome']}: {dose_sel.nome_completo} registrada!", icon="✅")
            st.rerun()


def render_desfazer(crianca: dict, cron: list[DoseCronograma]) -> None:
    cid = crianca["id"]
    aplicadas = [d for d in cron if d.status == APLICADA]
    if not aplicadas:
        st.caption("Nenhuma dose registrada ainda.")
        return
    dose_rem = st.selectbox("Dose aplicada", aplicadas, key=f"dose_rem_{cid}",
                            format_func=lambda d: f"{d.nome_completo} ({fmt_data(d.data_aplicacao)})")
    if st.button("Remover registro", key=f"btn_rem_{cid}"):
        db.remover_registro(cid, dose_rem.vacina_id)
        st.session_state["aba_ativa"] = ("crianca", cid)
        st.rerun()


# --- Login ------------------------------------------------------------------
def _entrar(u: dict) -> None:
    st.session_state.clear()
    st.session_state["usuario_id"] = u["id"]
    st.rerun()


def tela_acesso() -> None:
    _, centro, _ = st.columns([1, 2, 1])
    with centro:
        st.title("💉 Controle Vacinal Infantil")
        aviso_saude()
        if auth.precisa_configurar_admin():
            st.subheader("🛡️ Configuração inicial")
            st.write("Ainda não existe nenhuma conta. Crie a conta de **administrador**: ela gerencia as "
                     "contas dos responsáveis e tem acesso a todos os perfis.")
            if auth.admin_email_configurado():
                st.caption("Somente o e-mail definido em `ADMIN_EMAIL` pode criar esta conta.")
            else:
                st.warning("`ADMIN_EMAIL` não está definido: quem abrir o app primeiro poderá se tornar "
                           "administrador. Em produção, defina `ADMIN_EMAIL` nos Secrets.")
            with st.form("form_admin_inicial"):
                nome = st.text_input("Seu nome")
                email = st.text_input("E-mail")
                senha = st.text_input("Senha (mín. 8 caracteres, letras e números)", type="password")
                conf = st.text_input("Confirme a senha", type="password")
                if st.form_submit_button("Criar administrador", type="primary"):
                    if senha != conf:
                        st.error("As senhas não conferem.")
                    else:
                        try:
                            _entrar(auth.criar_admin_inicial(email, nome, senha))
                        except auth.ErroAutenticacao as exc:
                            st.error(str(exc))
            return

        abas_login = ["Entrar"] + (["Criar conta"] if auth.cadastro_aberto() else [])
        guias = st.tabs(abas_login)
        with guias[0]:
            with st.form("form_login"):
                email = st.text_input("E-mail")
                senha = st.text_input("Senha", type="password")
                if st.form_submit_button("Entrar", type="primary"):
                    try:
                        _entrar(auth.autenticar(email, senha))
                    except auth.ErroAutenticacao as exc:
                        st.error(str(exc))
            if not auth.cadastro_aberto():
                st.caption("Não tem conta? Peça ao administrador do sistema.")
        if len(guias) > 1:
            with guias[1]:
                with st.form("form_cadastro"):
                    nome = st.text_input("Seu nome")
                    email = st.text_input("E-mail", key="cad_email")
                    senha = st.text_input("Senha (mín. 8 caracteres, letras e números)", type="password",
                                          key="cad_senha")
                    conf = st.text_input("Confirme a senha", type="password")
                    if st.form_submit_button("Criar conta", type="primary"):
                        if senha != conf:
                            st.error("As senhas não conferem.")
                        else:
                            try:
                                auth.cadastrar_usuario(email, nome, senha)
                                _entrar(auth.autenticar(email, senha))
                            except auth.ErroAutenticacao as exc:
                                st.error(str(exc))


usuario = auth.recarregar(st.session_state["usuario_id"]) if st.session_state.get("usuario_id") else None
if usuario is None:
    st.session_state.pop("usuario_id", None)
    tela_acesso()
    st.stop()
admin = auth.eh_admin(usuario)


def pagina_minha_conta() -> None:
    st.header("👤 Minha conta")
    st.markdown(f"**{usuario['nome']}** · {usuario['email']} · "
                f"{'Administrador' if admin else 'Responsável'}")
    with st.form("form_nome"):
        novo_nome = st.text_input("Nome", value=usuario["nome"])
        if st.form_submit_button("Salvar nome") and novo_nome.strip():
            db.atualizar_usuario(usuario["id"], nome=novo_nome.strip())
            st.rerun()
    st.subheader("Trocar senha")
    with st.form("form_senha", clear_on_submit=True):
        atual = st.text_input("Senha atual", type="password")
        nova = st.text_input("Nova senha (mín. 8 caracteres, letras e números)", type="password")
        conf = st.text_input("Confirme a nova senha", type="password")
        if st.form_submit_button("Trocar senha", type="primary"):
            if nova != conf:
                st.error("As senhas não conferem.")
            else:
                try:
                    auth.trocar_senha(usuario["id"], atual, nova)
                    st.success("Senha alterada.")
                except auth.ErroAutenticacao as exc:
                    st.error(str(exc))


def pagina_usuarios() -> None:
    st.header("🛡️ Usuários")
    st.caption("Cada responsável vê apenas os perfis dos quais é dono. Defina o dono de um perfil na página "
               "**👨‍👩‍👧 Perfil**. Administradores veem todos os perfis.")
    usuarios = db.listar_usuarios()
    st.dataframe(pd.DataFrame([{
        "Nome": u["nome"], "E-mail": u["email"],
        "Papel": "Administrador" if u["papel"] == "admin" else "Responsável",
        "Perfis": u["total_perfis"], "Último acesso": (u["ultimo_login"] or "—").replace("T", " "),
    } for u in usuarios]), hide_index=True, width="stretch")

    with st.expander("➕ Nova conta", expanded=False):
        with st.form("form_nova_conta", clear_on_submit=True):
            c1, c2 = st.columns(2)
            nome = c1.text_input("Nome")
            email = c2.text_input("E-mail")
            papel = c1.selectbox("Papel", ["responsavel", "admin"],
                                 format_func=lambda p: "Responsável" if p == "responsavel" else "Administrador")
            if st.form_submit_button("Criar conta", type="primary"):
                temporaria = auth.gerar_senha_temporaria()
                try:
                    auth.cadastrar_usuario(email, nome, temporaria, papel)
                except auth.ErroAutenticacao as exc:
                    st.error(str(exc))
                else:
                    st.success(f"Conta criada. Senha temporária (mostrada só agora): `{temporaria}` — "
                               "envie ao responsável e peça para trocá-la em **Minha conta**.")

    outros = [u for u in usuarios if u["id"] != usuario["id"]]
    if outros:
        with st.expander("✏️ Gerenciar conta"):
            alvo_id = st.selectbox("Conta", [u["id"] for u in outros],
                                   format_func=lambda i: next(f"{u['nome']} ({u['email']})" for u in outros if u["id"] == i))
            alvo = next(u for u in outros if u["id"] == alvo_id)
            c1, c2, c3 = st.columns(3)
            novo_papel = c1.selectbox("Papel", ["responsavel", "admin"], index=0 if alvo["papel"] == "responsavel" else 1,
                                      format_func=lambda p: "Responsável" if p == "responsavel" else "Administrador",
                                      key=f"papel_{alvo_id}")
            if c1.button("Salvar papel", key=f"btn_papel_{alvo_id}"):
                db.atualizar_usuario(alvo_id, papel=novo_papel)
                st.rerun()
            if c2.button("Gerar nova senha", key=f"btn_reset_{alvo_id}"):
                temporaria = auth.gerar_senha_temporaria()
                auth.definir_senha(alvo_id, temporaria)
                st.success(f"Nova senha temporária: `{temporaria}`")
            if c3.checkbox("Confirmo a exclusão", key=f"conf_del_user_{alvo_id}"):
                if c3.button("Excluir conta", type="primary", key=f"btn_del_user_{alvo_id}"):
                    db.excluir_usuario(alvo_id)
                    st.rerun()
            if alvo["total_perfis"]:
                st.caption(f"Ao excluir, os {alvo['total_perfis']} perfil(is) desta conta ficam visíveis só para "
                           "administradores, até que você defina um novo dono.")


# --- Perfis / dados ---------------------------------------------------------
perfis = auth.perfis_do_usuario(usuario)

with st.sidebar:
    st.title("💉 Controle Vacinal")
    st.caption(f"👤 {usuario['nome']}{' · 🛡️ admin' if admin else ''}")
    if st.button("Sair", key="btn_sair"):
        st.session_state.clear()
        st.rerun()
    perfil = None
    if perfis:
        ids = [p["id"] for p in perfis]
        atual = st.session_state.get("perfil_id")
        perfil_id = st.selectbox(
            "Perfil", ids, index=ids.index(atual) if atual in ids else 0,
            format_func=lambda i: next(f"{p['nome']} ({p['total_criancas']}/{MAX})" for p in perfis if p["id"] == i),
        )
        if perfil_id != atual:
            st.session_state.pop("aba_ativa", None)
        st.session_state["perfil_id"] = perfil_id
        perfil = next(p for p in perfis if p["id"] == perfil_id)
    pagina = st.radio("Navegação", PAGINAS + [PAG_CONTA] + ([PAG_USUARIOS] if admin else []),
                      label_visibility="collapsed")
    st.divider()
    hoje = st.date_input("Data de referência", value=hoje_local(), format="DD/MM/YYYY",
                         help="Altere para simular o painel e os alertas em outra data.")
    st.caption(f"Modo de alertas (.env): **{'🧪 Simulação (dry-run)' if dry_run_padrao() else '📤 Envio REAL'}**")
    if admin:
        st.caption(f"Banco: {db.get_db_path()}")
    meta = carregar_metadata_calendario()
    if meta.get("aviso_revisao"):
        with st.expander("ℹ️ Sobre o calendário"):
            st.caption(meta.get("fonte", ""))
            st.caption(meta["aviso_revisao"])

aviso_saude()

if pagina in (PAG_CONTA, PAG_USUARIOS):
    if pagina == PAG_CONTA:
        pagina_minha_conta()
    else:
        pagina_usuarios()
    aviso_saude(rodape=True)
    st.stop()

# Primeiro acesso: nenhum perfil cadastrado.
if perfil is None:
    st.header("👨‍👩‍👧 Crie o primeiro perfil")
    st.write(f"Um perfil reúne o responsável, os contatos para alerta e até **{MAX} crianças**, "
             "cada uma com sua caderneta em uma aba.")
    with st.form("form_primeiro_perfil"):
        dados = form_perfil("primeiro")
        if st.form_submit_button("Criar perfil", type="primary") and salvar_novo_perfil(*dados):
            st.rerun()
    aviso_saude(rodape=True)
    st.stop()

criancas = db.listar_criancas(perfil["id"])
registros = db.registros_por_crianca()
cronos = {c["id"]: calcular_cronograma(c["data_nascimento"], registros.get(c["id"], {}), hoje) for c in criancas}
por_id = {c["id"]: c for c in criancas}


def cabecalho_perfil() -> None:
    contato = " · ".join(x for x in [
        f"📱 {formatar_whatsapp(perfil['whatsapp'])}" if perfil["whatsapp"] else "",
        f"✉️ {perfil['email']}" if perfil["email"] else "",
    ] if x)
    st.caption(f"Perfil **{perfil['nome']}** · Responsável: {perfil['responsavel']} · "
               f"Alertas: {perfil['canal_preferido']} {('· ' + contato) if contato else ''} · "
               f"{len(criancas)}/{MAX} crianças")


# --- 1. Visão Geral ---------------------------------------------------------
if pagina == PAGINAS[0]:
    st.header("📊 Visão Geral")
    cabecalho_perfil()
    total = {s: sum(contar(cr)[s] for cr in cronos.values()) for s in STATUS_ORDEM}

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("👶 Crianças", f"{len(criancas)}/{MAX}")
    c2.metric("✅ Vacinas aplicadas", total[APLICADA])
    c3.metric("🟡 Próximas do prazo", total["Próxima do prazo"])
    c4.metric("⏰ Vencem hoje", total["Vence hoje"])
    c5.metric("🔴 Atrasadas", total["Atrasada"])

    if not criancas:
        st.info("Este perfil ainda não tem crianças. Inclua até 4 na página **📒 Cadernetas**.")
    else:
        st.subheader("Pendências urgentes")
        f1, f2 = st.columns(2)
        filtro_criancas = f1.multiselect("Filtrar por criança", options=list(por_id),
                                         format_func=lambda i: por_id[i]["nome"])
        filtro_status = f2.multiselect("Filtrar por status", options=STATUS_ORDEM, default=list(STATUS_PENDENTES))
        linhas = []
        for cid, cron in cronos.items():
            if filtro_criancas and cid not in filtro_criancas:
                continue
            for d in filtrar_pendencias(cron, filtro_status or STATUS_ORDEM):
                linhas.append({
                    "Criança": por_id[cid]["nome"],
                    "Idade": idade_formatada(por_id[cid]["data_nascimento"], hoje),
                    "Vacina": d.vacina,
                    "Dose": d.dose,
                    "Status": rotulo_status(d.status),
                    "Data prevista": fmt_data(d.data_prevista),
                    "Prazo limite": fmt_data(d.prazo_limite),
                    "Situação": descrever_prazo(d)
                    + (" — fora da idade máxima, avaliar na UBS" if d.fora_idade_maxima else ""),
                    "_ordem": (STATUS_ORDEM.index(d.status), d.prazo_limite),
                })
        if linhas:
            df = pd.DataFrame(linhas).sort_values("_ordem").drop(columns="_ordem")
            st.dataframe(tabela_colorida(df), hide_index=True, width="stretch", column_config=COLUNAS)
        else:
            st.success("Nenhuma pendência para os filtros selecionados. 🎉")

        st.subheader("Resumo por criança")
        st.dataframe(pd.DataFrame([
            {"Aba": i, "Criança": c["nome"], "Idade": idade_formatada(c["data_nascimento"], hoje), **contar(cronos[c["id"]])}
            for i, c in enumerate(criancas, 1)
        ]), hide_index=True, width="stretch")

    if len(perfis) > 1:
        with st.expander("🌐 Todos os perfis" if admin else "🌐 Todos os meus perfis"):
            todas = db.listar_criancas()
            linhas = []
            for p in perfis:
                cont = {s: 0 for s in STATUS_ORDEM}
                for c in (c for c in todas if c["perfil_id"] == p["id"]):
                    for s, n in contar(calcular_cronograma(c["data_nascimento"], registros.get(c["id"], {}), hoje)).items():
                        cont[s] += n
                linhas.append({"Perfil": p["nome"], "Responsável": p["responsavel"],
                               "Crianças": f"{p['total_criancas']}/{MAX}", **cont})
            st.dataframe(pd.DataFrame(linhas), hide_index=True, width="stretch")


# --- 2. Cadernetas (4 abas) -------------------------------------------------
elif pagina == PAGINAS[1]:
    st.header("📒 Cadernetas")
    cabecalho_perfil()

    def render_caderneta(crianca: dict, cron: list[DoseCronograma]) -> None:
        cid = crianca["id"]
        st.markdown(f"#### {crianca['nome']}")
        st.caption(f"Nascimento: {fmt_iso(crianca['data_nascimento'])} · "
                   f"Idade: {idade_formatada(crianca['data_nascimento'], hoje)}")
        chips_status(contar(cron))
        st.write("")

        df = pd.DataFrame([{
            "Idade": d.idade_label,
            "Vacina": d.vacina,
            "Dose": d.dose,
            "Status": rotulo_status(d.status),
            "Data prevista": fmt_data(d.data_prevista),
            "Prazo limite": fmt_data(d.prazo_limite),
            "Situação": descrever_prazo(d),
            "Aplicação": fmt_data(d.data_aplicacao),
            "Lote": d.lote or "—",
            "UBS": d.unidade_saude or "—",
            "Observações": ("⚠️ Passou da idade máxima para esta dose — avaliar com profissional de saúde. "
                            if d.fora_idade_maxima else "") + (d.observacoes or ""),
        } for d in cron])
        st.dataframe(tabela_colorida(df), hide_index=True, width="stretch", column_config=COLUNAS,
                     height=min(38 * (len(df) + 1), 720), key=f"tabela_{cid}")

        st.markdown("##### 💉 Registrar doses aplicadas")
        forma = st.radio("Como deseja registrar?", ["✍️ Registro manual", "📷 Importar foto da carteira (IA)"],
                         horizontal=True, key=f"forma_{cid}", label_visibility="collapsed")
        if forma.startswith("📷"):
            render_importacao_foto(crianca)
            with st.expander("↩️ Desfazer registro"):
                render_desfazer(crianca, cron)
        else:
            col_reg, col_rem = st.columns([3, 2])
            with col_reg:
                render_registro_manual(crianca, cron)
            with col_rem:
                st.markdown("###### ↩️ Desfazer registro")
                render_desfazer(crianca, cron)

        with st.expander("✏️ Editar ou remover esta criança"):
            with st.form(f"form_edit_{cid}"):
                c1, c2 = st.columns(2)
                novo_nome = c1.text_input("Nome", value=crianca["nome"], key=f"ed_nome_{cid}")
                nova_nasc = c2.date_input("Data de nascimento", value=date.fromisoformat(crianca["data_nascimento"]),
                                          min_value=date(2000, 1, 1), max_value=hoje_local(),
                                          format="DD/MM/YYYY", key=f"ed_nasc_{cid}")
                if st.form_submit_button("Salvar"):
                    if not novo_nome.strip():
                        st.error("Informe o nome.")
                    else:
                        db.atualizar_crianca(cid, nome=novo_nome, data_nascimento=nova_nasc.isoformat())
                        st.session_state["aba_ativa"] = ("crianca", cid)
                        st.rerun()
            st.warning("Remover a criança apaga também seus registros de vacinação e histórico de alertas, "
                       "liberando a aba para outra criança.")
            if st.checkbox("Confirmo a remoção", key=f"conf_del_{cid}"):
                if st.button("Remover criança", type="primary", key=f"btn_del_{cid}"):
                    db.excluir_crianca(cid)
                    st.session_state.pop("aba_ativa", None)
                    st.rerun()

    def render_vaga(slot: int) -> None:
        st.markdown(f"#### ➕ Aba {slot} disponível")
        st.caption(f"Inclua uma criança neste perfil ({len(criancas)}/{MAX} usadas). Os alertas serão enviados "
                   f"para os contatos do perfil ({perfil['canal_preferido']}).")
        with st.form(f"form_vaga_{perfil['id']}_{slot}", clear_on_submit=True):
            c1, c2 = st.columns(2)
            nome = c1.text_input("Nome da criança *", key=f"vaga_nome_{slot}")
            nasc = c2.date_input("Data de nascimento *", value=hoje if hoje <= hoje_local() else hoje_local(),
                                 min_value=date(2000, 1, 1), max_value=hoje_local(),
                                 format="DD/MM/YYYY", key=f"vaga_nasc_{slot}")
            if st.form_submit_button("Incluir criança", type="primary"):
                if not nome.strip():
                    st.error("Informe o nome da criança.")
                else:
                    try:
                        novo = db.criar_crianca(perfil["id"], nome, nasc.isoformat())
                    except db.LimiteCriancasExcedido as exc:
                        st.error(str(exc))
                    else:
                        st.session_state["aba_ativa"] = ("crianca", novo)
                        st.toast(f"{nome} incluída na aba {len(criancas) + 1}.", icon="👶")
                        st.rerun()

    # Monta as 4 abas fixas: crianças primeiro, depois vagas livres.
    slots: list[tuple[str, tuple, callable]] = []
    for i, c in enumerate(criancas, 1):
        primeiro = c["nome"].split(" ")[0][:18]
        slots.append((f"{i}. {icone_urgencia(cronos[c['id']])} {primeiro}", ("crianca", c["id"]),
                      lambda c=c: render_caderneta(c, cronos[c["id"]])))
    for i in range(len(criancas) + 1, MAX + 1):
        slots.append((f"{i}. ➕ Vaga livre", ("vaga", i), lambda i=i: render_vaga(i)))

    alvo = st.session_state.get("aba_ativa")
    padrao = next((rot for rot, ident, _ in slots if ident == alvo), None)
    for aba, (_, _, render) in zip(abas([s[0] for s in slots], padrao), slots):
        with aba:
            render()


# --- 3. Perfil --------------------------------------------------------------
elif pagina == PAGINAS[2]:
    st.header("👨‍👩‍👧 Perfil")
    aba_dados, aba_novo, aba_excluir = st.tabs(["✏️ Dados do perfil", "➕ Novo perfil", "🗑️ Excluir perfil"])

    with aba_dados:
        st.caption("Os contatos e o canal de alerta valem para todas as crianças do perfil.")
        with st.form(f"form_perfil_{perfil['id']}"):
            nome, resp, whats, email, canal = form_perfil(f"perfil{perfil['id']}", perfil)
            salvar = st.form_submit_button("Salvar alterações", type="primary")
        if salvar:
            erros, w, e = validar_contatos(resp, whats, email, canal)
            for msg in erros:
                st.error(msg)
            if not erros:
                db.atualizar_perfil(perfil["id"], nome=nome.strip() or resp.strip(), responsavel=resp,
                                    whatsapp=w, email=e, canal_preferido=canal)
                st.success("Perfil atualizado.")
                st.rerun()

        if admin:
            contas = db.listar_usuarios()
            opcoes = [None] + [u["id"] for u in contas]
            rotulo = {u["id"]: f"{u['nome']} ({u['email']})" for u in contas}
            dono = st.selectbox("🔑 Conta com acesso a este perfil", opcoes,
                                index=opcoes.index(perfil.get("dono_id")) if perfil.get("dono_id") in opcoes else 0,
                                format_func=lambda i: rotulo.get(i, "— somente administradores —"),
                                key=f"dono_{perfil['id']}")
            if dono != perfil.get("dono_id"):
                db.atualizar_perfil(perfil["id"], dono_id=dono)
                st.toast("Acesso ao perfil atualizado.", icon="🔑")
                st.rerun()

        st.markdown(f"**Crianças do perfil ({len(criancas)}/{MAX})**")
        if criancas:
            st.dataframe(pd.DataFrame([{
                "Aba": i, "Nome": c["nome"], "Nascimento": fmt_iso(c["data_nascimento"]),
                "Idade": idade_formatada(c["data_nascimento"], hoje),
            } for i, c in enumerate(criancas, 1)]), hide_index=True, width="stretch")
        else:
            st.caption("Nenhuma criança ainda — inclua na página **📒 Cadernetas**.")

    with aba_novo:
        with st.form("form_novo_perfil", clear_on_submit=True):
            dados = form_perfil("novo_perfil")
            if st.form_submit_button("Criar perfil", type="primary") and salvar_novo_perfil(*dados):
                st.rerun()

    with aba_excluir:
        st.warning(f"Excluir **{perfil['nome']}** remove também suas {len(criancas)} criança(s), "
                   "registros de vacinação e histórico de alertas.")
        if st.checkbox("Confirmo a exclusão do perfil", key=f"conf_del_perfil_{perfil['id']}"):
            if st.button("Excluir perfil definitivamente", type="primary"):
                db.excluir_perfil(perfil["id"])
                st.session_state.pop("perfil_id", None)
                st.session_state.pop("aba_ativa", None)
                st.rerun()


# --- 4. Central de Alertas --------------------------------------------------
elif pagina == PAGINAS[3]:
    st.header("🔔 Central de Alertas")
    st.caption("Os alertas são consolidados por perfil: o responsável recebe uma mensagem por canal com as "
               "vacinas de todas as suas crianças. Cada dose gera aviso ao entrar na janela de alerta, quando "
               "chega a data recomendada, no último dia do prazo e semanalmente se atrasar.")

    if admin:
        notifs = criar_notificadores()
        c1, c2, c3 = st.columns(3)
        c1.metric("Modo padrão (.env)", "Simulação" if dry_run_padrao() else "REAL")
        for col, canal in ((c2, CANAL_WHATSAPP), (c3, CANAL_EMAIL)):
            ok, faltando = notifs[canal].configurado()
            extra = f" ({notifs[canal].config.provedor})" if canal == CANAL_WHATSAPP else ""
            col.metric(f"{canal}{extra}", "Configurado" if ok else "Sem credenciais")
            if not ok:
                col.caption("Faltando: " + ", ".join(faltando))

    escopo_id = perfil["id"]
    if admin:
        escopo = st.radio("Escopo", [f"Perfil ativo ({perfil['nome']})", "Todos os perfis"], horizontal=True)
        escopo_id = perfil["id"] if escopo.startswith("Perfil ativo") else None

    if admin:
        aba_prev, aba_exec, aba_log = st.tabs(["👀 Pré-visualização", "▶️ Executar rotina",
                                               "📜 Histórico (log_alertas)"])
    else:
        aba_prev, aba_log = st.tabs(["👀 Pré-visualização", "📜 Histórico (log_alertas)"])
        aba_exec = None

    with aba_prev:
        planejados = alerta_service.planejar_alertas(hoje, "dry-run" if dry_run_padrao() else "real",
                                                     perfil_id=escopo_id)
        if not planejados:
            st.success("Nenhum alerta para a data de referência (ou perfil com canal 'Nenhum').")
        for a in planejados:
            novos = len(a.itens_a_enviar)
            if a.problema:
                estado = f"⚠️ {a.problema}"
            elif novos:
                estado = f"🆕 {novos} dose(s) a notificar"
            else:
                estado = "✔️ já notificado nesta janela"
            destino = formatar_whatsapp(a.destinatario) if a.canal == CANAL_WHATSAPP else (a.destinatario or "—")
            with st.expander(f"{'📱' if a.canal == CANAL_WHATSAPP else '✉️'} {a.perfil['nome']} · {a.canal} → "
                             f"{destino} · {', '.join(a.criancas)} · {estado}"):
                if a.canal == CANAL_EMAIL:
                    st.markdown(f"**Assunto:** {a.assunto}")
                st.code(a.mensagem, language=None, wrap_lines=True)

    if aba_exec is not None:
        with aba_exec:
            st.markdown("Executa a mesma rotina do agendador diário: varre pendências, ignora o que já foi "
                        "notificado (chave de idempotência) e grava o resultado em `log_alertas`.")
            modo_exec = st.radio("Modo de execução", ["Simulação (dry-run)", "Envio real (usa credenciais do .env)"],
                                 index=0, horizontal=True)
            real = modo_exec.startswith("Envio real")
            confirmado = True
            if real:
                st.warning("As mensagens serão enviadas de verdade aos responsáveis.")
                confirmado = st.checkbox("Confirmo o envio real")
            if st.button("Executar rotina de alertas", type="primary", disabled=not confirmado):
                with st.spinner("Processando..."):
                    rel = alerta_service.executar_rotina(hoje=hoje, dry_run=not real, perfil_id=escopo_id)
                st.success(rel.resumo())
                for linha in rel.detalhes:
                    st.write(linha)
                if not rel.detalhes:
                    st.info("Nada novo para enviar — alertas desta janela já foram registrados.")

    with aba_log:
        log = db.listar_log_alertas(perfil_id=escopo_id)
        if not log:
            st.caption("Nenhum alerta registrado ainda.")
        else:
            df = pd.DataFrame(log)[["criado_em", "perfil_nome", "crianca_nome", "vacina_id", "status_dose", "canal",
                                    "destinatario", "modo", "resultado", "detalhe", "chave_idempotencia"]]
            df.columns = ["Data/hora", "Perfil", "Criança", "Dose", "Status da dose", "Canal", "Destinatário",
                          "Modo", "Resultado", "Detalhe", "Chave de idempotência"]
            st.dataframe(df, hide_index=True, width="stretch")
            st.download_button("⬇️ Exportar CSV", df.to_csv(index=False).encode("utf-8-sig"),
                               "log_alertas.csv", "text/csv")

aviso_saude(rodape=True)

# 💉 Controle Vacinal Infantil

Painel em **Python + Streamlit + SQLite** para acompanhar a vacinação infantil com base no
**Calendário Nacional de Vacinação (PNI / Ministério da Saúde)**, com alertas automáticos por
**WhatsApp** e **E-mail** (modo simulação por padrão).

> ⚕️ **Aviso:** Este sistema é uma ferramenta auxiliar de organização e lembrete. Ele não substitui a
> Caderneta de Vacinação oficial, a avaliação de um profissional de saúde nem as atualizações vigentes
> do Programa Nacional de Imunizações (PNI/Ministério da Saúde).

## Perfis e cadernetas (até 4 crianças)

- Um **perfil** reúne o responsável, os contatos (WhatsApp/e-mail) e o canal de alerta.
- Cada perfil comporta **até 4 crianças**, exibidas em **4 abas fixas** na página **📒 Cadernetas**:
  cada aba é a caderneta de uma criança (linha do tempo, registro/desfazer dose, edição); abas vazias
  mostram o formulário para incluir uma criança. O ícone da aba indica a situação mais urgente
  (🔴 atrasada, ⏰ vence hoje, 🟡 próxima, ✅ em dia).
- O limite de 4 é garantido no código (`LimiteCriancasExcedido`) e por *trigger* no SQLite.
- Bancos da versão anterior (contatos dentro de `criancas`) são **migrados automaticamente**:
  crianças com o mesmo responsável e contatos viram um único perfil.

## 📷 Importar a carteira por foto (IA)

Na aba de cada criança, em **Registrar doses aplicadas**, escolha:

- **✍️ Registro manual**: uma dose por vez (data, lote, UBS).
- **📷 Importar foto da carteira (IA)**: envie até 4 fotos das páginas da caderneta. O Claude (visão + saída
  estruturada em JSON) identifica as doses **já aplicadas** e pré-preenche dose, data, lote e unidade. Você
  **revisa numa tabela editável**, corrige o que for preciso, pode adicionar linhas e só então confirma. Nada é
  gravado sem confirmação.

Validações antes da confirmação (`services/leitura_carteira.py`):
- a dose precisa existir no calendário (a IA só pode responder IDs do `calendario_vacinal.json`);
- a data deve estar entre o nascimento e hoje; leituras de baixa confiança, doses repetidas e doses já
  registradas chegam **desmarcadas** e com o motivo na coluna *Atenção*;
- avisa se o nome ou a data de nascimento lidos na carteira não batem com o cadastro.

Configuração: `ANTHROPIC_API_KEY` no `.env` (opcional: `LEITURA_IA_MODELO`, `LEITURA_IA_EFFORT`,
`LEITURA_IA_FALLBACKS`). Sem chave, o modo **🧪 Demonstração** gera dados fictícios para testar o fluxo.
Cada leitura consome tokens da API da Anthropic (cobrados na sua conta).

**Privacidade:** a foto da caderneta contém dados de saúde da criança. As imagens são enviadas à API da
Anthropic apenas no momento da leitura e não são salvas pelo sistema; o banco guarda só as doses confirmadas.
Use com autorização do responsável e observe a LGPD.

## Estrutura

```
controle-vacinal/
├── app.py                      # Interface Streamlit (somente UI)
├── seed.py                     # perfis e crianças fictícias para teste
├── data/calendario_vacinal.json
├── database/db.py              # SQLite: perfis, crianças, registros, log + migração
├── services/
│   ├── __init__.py             # AVISO_SAUDE
│   ├── vacina_service.py       # Motor puro: cronograma e status
│   ├── alerta_service.py       # Rotina diária (CLI) + idempotência
│   ├── notifiers.py            # WhatsApp (Evolution/Twilio/Meta) e SMTP, dry-run por padrão
│   ├── leitura_carteira.py     # Leitura da foto da caderneta com IA + validação
│   └── validacao.py            # Normalização de WhatsApp/e-mail
├── tests/                      # unittest (a IA é simulada; nenhuma chamada real)
├── .github/workflows/testes.yml  # CI no GitHub Actions
├── requirements.txt
└── .env.example
```

`services/` e `database/` **não importam Streamlit** — podem ser reutilizados diretamente por uma API
FastAPI (ex.: `GET /criancas/{id}/cronograma` → `calcular_cronograma(...)`) ou por um PWA.

## Regras de status

Para cada dose: `data_prevista = nascimento + idade`, `prazo_limite = data_prevista + janela_dias`,
`inicio_alerta = data_prevista − dias_antecedencia_alerta`.

| Status | Condição |
|---|---|
| ✅ Aplicada | existe registro em `registros_vacinacao` |
| ⏰ Vence hoje | hoje = prazo limite |
| 🔴 Atrasada | hoje > prazo limite |
| 🟡 Próxima do prazo | início do alerta ≤ hoje < prazo limite |
| ⚪ Futura | hoje < início do alerta |

Doses que passaram da **idade máxima** do PNI (ex.: Rotavírus, Hepatite B ao nascer) continuam aparecendo
como *Atrasada* na caderneta, mas **não geram alerta automático** — exigem avaliação profissional.

## Alertas: quando são enviados

Os alertas são **consolidados por perfil**: o responsável recebe **uma mensagem por canal** listando,
criança por criança, as doses que precisam de atenção. Cada dose gera aviso conforme avança no prazo:

1. **Próxima do prazo (antecedência)** → ao entrar na janela de alerta (ex.: 15 dias antes da data recomendada);
2. **Próxima do prazo (data chegou)** → quando a data recomendada chega ("já pode ser aplicada");
3. **Vence hoje** → no último dia do prazo;
4. **Atrasada** → 1 lembrete por semana (ISO).

Cada dose notificada grava em `log_alertas` a chave
`crianca:vacina:canal:status:janela:modo`, protegida por índice único (só para resultados
`simulado`/`enviado` — falhas não bloqueiam nova tentativa). Uma mensagem só é enviada quando há
pelo menos uma dose nova a notificar no perfil.

Como o `modo` faz parte da chave, testes em simulação não impedem o envio real depois.

## ⚠️ Revisão do calendário

`data/calendario_vacinal.json` é uma **base inicial**. Revise conforme as notas técnicas vigentes do MS. Pontos
já sinalizados no arquivo:

- **VOP aos 15 meses e 4 anos**: desde 2024 o MS substituiu a VOP por reforço com VIP (15 meses) e retirou a dose dos 4 anos. Mantidas apenas como referência, com observação.
- **Meningocócica C – reforço 12 meses**: verificar se a nota técnica vigente indica MenACWY.
- **Pneumo 10 e Rotavírus aos 6 meses**: não fazem parte do esquema atual (Pneumo: 2, 4 + reforço 12m; Rotavírus: 2 e 4 meses), por isso não foram incluídas.
- Incluído o **reforço de Febre Amarela aos 4 anos**.
- Fora do escopo inicial: Influenza (anual, 6m–<6a), COVID-19, campanhas, HPV/MenACWY de adolescentes, esquemas de recuperação (catch-up) e intervalos mínimos entre doses.
- `janela_dias` e `dias_antecedencia_alerta` são **parâmetros operacionais** do sistema, não normas do PNI.

## Instalação e uso

Veja os comandos abaixo (Linux/macOS; no Windows use `.venv\Scripts\activate`).

```bash
cd controle-vacinal
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # opcional — sem .env tudo roda em simulação
python seed.py --reset        # 2 perfis fictícios (3 crianças + 1 vaga livre; 1 criança)
streamlit run app.py          # http://localhost:8501
```

Rotina de alertas pela linha de comando:

```bash
python -m services.alerta_service            # usa ALERTAS_DRY_RUN do .env (padrão: simulação)
python -m services.alerta_service --dry-run  # força simulação
python -m services.alerta_service --real     # força envio real
python -m services.alerta_service --data 2026-12-15   # simula outra data
python -m services.alerta_service --perfil 1          # apenas um perfil
```

Testes: `python -m unittest -v`

### Envio real

No `.env`: `ALERTAS_DRY_RUN=false`, escolha `WHATSAPP_PROVIDER` (`evolution`, `twilio` ou `meta`) e preencha as
credenciais correspondentes e o SMTP. A Central de Alertas mostra quais variáveis estão faltando (sem exibir valores).
Na **Meta Cloud API**, mensagens iniciadas pela empresa fora da janela de 24h exigem **template aprovado**.

## Agendamento diário

**Linux/macOS (cron)** — todo dia às 08:05:

```cron
5 8 * * * cd /caminho/controle-vacinal && .venv/bin/python -m services.alerta_service >> logs/alertas.log 2>&1
```

(crie a pasta antes com `mkdir -p logs`; edite o cron com `crontab -e`).

**Windows (Agendador de Tarefas)** — no PowerShell:

```powershell
schtasks /Create /TN "AlertasVacinacao" /SC DAILY /ST 08:05 /TR "cmd /c cd /d C:\caminho\controle-vacinal && .venv\Scripts\python.exe -m services.alerta_service >> logs\alertas.log 2>&1"
```

O código de saída é `1` quando houve erro de envio, útil para monitoramento.

## Publicar no GitHub

O projeto já é um repositório git com commit inicial na branch `main`. Crie um repositório **vazio** no
GitHub (sem README/licença) e rode:

```bash
git remote add origin https://github.com/SEU-USUARIO/controle-vacinal.git
git push -u origin main
```

O `.gitignore` já exclui `.env` (credenciais) e `*.db` (dados de saúde). O workflow
`.github/workflows/testes.yml` roda os testes a cada push.

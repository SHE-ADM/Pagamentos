# SKILL: cobranca-vencidos

## O que faz

Consulta títulos vencidos no Firebird 5 (views `VW_PSQ_FIN_REC_BAN` e
`VW_PSQ_FIN_REC_BAN_004`), envia e-mail de cobrança HTML por SMTP (Locaweb) para cada
cliente e registra o resultado no Supabase: `cobranca_envios_log` (enviados) e
`cobranca_erros_log` (falhas).

**Regra de negócio central:** cada `document_id` (campo `TITULO` no Firebird) é cobrado
**uma única vez**. Antes de enviar, o script consulta `cobranca_envios_log`; se o título já
constar ali, pula. `cobranca_erros_log` não bloqueia: o título é tentado de novo enquanto
estiver na janela.

⚠️ **Se a consulta de duplicidade falhar, o script registra um aviso e envia** (`already_sent`
devolve `False`). Nessa condição um título já cobrado pode ser cobrado de novo.

Regras de falha, aviso ao representante, validação de e-mail e deploy: skill
`deploy-producao` (`.claude/skills/deploy-producao/pipelines.md`).

---

## Arquitetura

```
Windows Task Scheduler (10:00 diário)  →  scheduler/run_cobranca.ps1
        │
        ▼
skills/cobranca-vencidos/scripts/run.py
        │
        ├── Firebird 5 (fdb / firebirdsql)
        │     └── VW_PSQ_FIN_REC_BAN  UNION ALL  VW_PSQ_FIN_REC_BAN_004
        │         WHERE FIN_STATUS_NO = 'VENCIDO' AND VCT_DATA >= CURRENT_DATE - 7
        │         (exclui grupos econômicos listados na query; uma linha por título)
        │
        ├── Supabase REST (httpx)
        │     ├── GET  company                                  → remetente padrão e nome
        │     ├── GET  cobranca_envios_log?document_id=eq.X     → dedup
        │     ├── POST cobranca_envios_log                      → sucesso
        │     └── POST cobranca_erros_log                       → falha
        │
        └── SMTP Locaweb (smtplib + STARTTLS), uma conexão por lote
              └── HTML com assinatura inline (assets/signature.png)

Reenvio manual: tela /cobranca/erros → server/app.py (Flask) → scripts/resend.py
```

---

## Estrutura de arquivos

```
skills/cobranca-vencidos/
├── SKILL.md                     ← este arquivo
├── scripts/
│   ├── run.py                   ← lote diário (chamado por scheduler/run_cobranca.ps1)
│   ├── resend.py                ← reenvio manual a partir de cobranca_erros_log
│   ├── send_core.py             ← núcleo comum: validação, envio, classificação e log
│   ├── db_firebird.py           ← conexão e query Firebird
│   ├── email_sender.py          ← composição e envio SMTP (também usado pelo alerta do leitor)
│   ├── failure_notify.py        ← resumo de falhas definitivas ao representante (Cc)
│   ├── supabase_log.py          ← dedup e gravação dos logs
│   └── template.py              ← HTML do e-mail
├── references/
│   ├── migration.sql            ← ponteiro para supabase/migrations/037_create_cobranca_logs.sql
│   ├── task_scheduler_setup.md  ← configuração manual do Agendador
│   └── env_reference.md         ← documentação das variáveis do .env
└── assets/
    └── signature.png            ← assinatura do e-mail
```

---

## Dependências Python

Fonte de verdade: `server/requirements.txt`, instalado no ambiente `py -3`.

| Pacote | Uso |
|---|---|
| `fdb` | Driver Firebird; requer o Firebird Client nativo |
| `httpx` | Supabase REST (não é pinado: vem como dependência de `anthropic`) |
| `python-dotenv` | Carregar o `.env` |

`smtplib` e `ssl` são da biblioteca padrão.

```powershell
py -3 -m pip install -r server\requirements.txt

# Sem o Firebird Client nativo, db_firebird.py usa o driver em Python puro:
py -3 -m pip install firebirdsql
```

---

## Configuração `.env`

No `.env` da raiz do projeto. Descrição de cada variável em
[references/env_reference.md](references/env_reference.md).

```env
# === Firebird ===
FB_HOST=localhost
FB_PORT=3050
FB_DATABASE=C:\Sheild\FBird\SHE-ERP.fdb
FB_USER=SYSDBA
FB_PASSWORD=<senha>
FB_CHARSET=WIN1252

# === Supabase ===
SUPABASE_URL=https://xxxx.supabase.co
SUPABASE_SERVICE_KEY=<service_role key>

# === SMTP transacional Locaweb ===
SMTP_HOST=smtplw.com.br
SMTP_PORT=587
SMTP_USER=<usuario do painel SMTP>
SMTP_PASSWORD=<senha ou token do painel SMTP>
SMTP_FROM_ADDR=financeiro@envio.otimotex.com.br

# Pausa em segundos entre envios (padrão 10; 0 desliga)
COBRANCA_SEND_DELAY_SECONDS=10
```

Host, porta e credenciais SMTP vêm **só do `.env`**. Da tabela `company` (`sk_company = 1`)
saem o e-mail e o nome da empresa: o e-mail é o remetente quando `SMTP_FROM_ADDR` está vazio
e vira `Reply-To` quando os dois diferem. Sem `SMTP_FROM_ADDR` no subdomínio `envio`, a
Locaweb reescreve o remetente.

---

## Execução manual

Na raiz do projeto:

```powershell
# Simulação: consulta o Firebird, sem enviar e-mail. Não grava no Supabase, salvo o erro
# firebird_falha quando a própria consulta falha
py -3 skills\cobranca-vencidos\scripts\run.py --dry-run

# Envio real
py -3 skills\cobranca-vencidos\scripts\run.py

# Mesmo envio pelo wrapper do Agendador, com log em logs\cobranca\
.\scheduler\run_cobranca.ps1
.\scheduler\run_cobranca.ps1 -DryRun
```

🔴 Com `DEV_MODE=false` (produção), o envio real vai para os clientes. O `--dry-run` não consulta
o histórico de envios: ele lista também os títulos que o envio real pularia.

Exit code: `0` quando as únicas falhas são de cadastro (`email_ausente`, `email_invalido`);
`1` em falha operacional.

---

## Reenvio manual

A tela `/cobranca/erros` reenvia linhas selecionadas pelo Flask local (`resend.py`). O site
publicado não tem Flask.

🔴 O reenvio monta o e-mail com os **dados gravados na linha de erro**, sem consultar o
Firebird. Corrigir o cadastro do cliente **não** altera a linha: um erro `email_ausente` ou
`email_invalido` continua falhando no reenvio. Depois de corrigir o e-mail no Firebird, quem
cobra é o lote (`run.py`), enquanto o título estiver na janela de 7 dias.

---

## Migration Supabase

`supabase/migrations/037_create_cobranca_logs.sql` cria as duas tabelas.

---

## Agendamento

Em produção a tarefa é `\Sheild\Pagamentos - Cobrança Vencidos`, às 10:00, registrada por
`scheduler\setup-cobranca-task.ps1` (PowerShell como Administrador).

---

## Modo de desenvolvimento (e-mail de teste)

Com `DEV_MODE=true`, os envios vão para as caixas de teste, qualquer que seja o destinatário do
Firebird. Em produção: `DEV_MODE=false` e as variáveis `DEV_OVERRIDE_*` comentadas.

```env
DEV_MODE=true
DEV_OVERRIDE_EMAIL=ricardo@otimotex.com.br
DEV_OVERRIDE_CC_EMAIL=ricardo@sheild.com.br
```

⚠️ O envio de teste **grava em `cobranca_envios_log`**, na base compartilhada com a produção: o
título testado passa a constar como enviado e não é mais cobrado do cliente.

# Code Review — Features (2026-11-28, 2º passe)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (passo de ataque + verificação adversarial)
Delta: 22 arquivos alterados (+1042/−399) e 5 novos (`scripts/error_log_guard.py`, migration 155, 3 testes; 1.345 linhas). Os relatórios untracked de `docs/review/` ficaram fora.
Régua: CLAUDE.md (global, workspace e projeto), `docs/knowledge/pipeline-extracao.md`, skills `pipeline-extracao` e `scripts-manutencao`
Gates: pytest 2440 passed · paridade de deploy 34/34 (cópia do DEV) · ruff (F): arquivos novos e de teste sem achado; 1 F811 anterior em `read_emails.py:2188` (linha fora do delta) · EOL sem diferença · lint/typecheck/testes TS não executados (diff sem TypeScript)
Verificação adversarial: 2 contestações; 0 confirmados, 2 enfraquecidos, 0 refutados

Revisados o código do delta (extração, linha digitável, envio de anexo, reprocessadores, janela de
leitura), a migration 155 e a documentação. 33 mutantes em cópia isolada ficaram vermelhos. Um fuzz de
60 mil combinações no pós-processamento do tier 2 não gerou exceção. Nenhum bloqueante e nenhum
recomendado.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
Nenhum

### 🔵 Opcionais
- [skills/email-reader/scripts/read_emails.py:1284] `[verificado, rebaixado]` A leitura do corpo do erro (`e.read()`) em `_publish_object` não é protegida. Reproduzido: `IncompleteRead` escapa de `_publish_attachments`, o e-mail é registrado como `falha` com os nomes originais, não conferidos, e não é relido; `ConnectionResetError` vira erro do anexo. Rebaixado: exige queda de conexão entre o cabeçalho e um corpo minúsculo, o desfecho é visível e o HEAD tinha a mesma leitura. A recusa passou a ser caminho rotineiro. Correção: ler o corpo dentro de `try`.
- [skills/email-reader/scripts/read_emails.py:1292] `[verificado, rebaixado]` Objeto idêntico já existente é reaproveitado sem renovar a data de escrita, da qual depende a carência de 24 h da purga (`purge_orphan_attachments.py:120`). Rebaixado: o reaproveitamento exige o mesmo nome e os mesmos bytes (reprocesso sem cache local, `retry_extraction`), a purga é manual e precisa coincidir entre o envio e a gravação da conta, e há backup diário. Mitigação sem código: não purgar durante reprocessamento.
- [scripts/error_log_guard.py:20] O bucket é fixo em `attachments`, enquanto o leitor usa `SUPABASE_STORAGE_BUCKET`; com outro valor, nenhum erro de anexo seria removido (falha para o lado seguro).
- [skills/email-reader/scripts/read_emails.py:7395] A docstring promete "só nomes conferidos", mas com o Storage fora o nome com hash fica sem publicação (não aponta para outro documento; a documentação descreve o caso corretamente).
- [skills/email-reader/scripts/read_emails.py:7389] O desvio `isinstance(published, Path)` atende apenas dublês de teste.

## Pendências (trabalho incompleto)
- Commit e PR do delta; produção e banco (migration 155) estão à frente do repositório remoto — recomendada (exige pedido explícito)
- [progress.md] Falta o primeiro anexo enviado em produção pela versão nova e um caso real de falha de leitura — opcional
- Anteriores, fora do delta, já registrados em `progress.md` ou no review de 28/11: `Emails.tsx` separa anexos por vírgula; `varredura_historica` iguala anexo por tamanho; `retry_extraction` extrai arquivo local divergente do Storage; anexo de link não baixado fora de `attachment_names`; linha de arrecadação após sequência longa de dígitos — recomendadas

## Drift código × documentação
- `docs/knowledge/pipeline-extracao.md:252-259` ainda descreve o dicionário `KEYWORDS` e a ordem dos buckets dele, removidos neste delta junto com `classify_document` — decisão pendente do usuário

## Não coberto
- `tests/test_text_reading_failure.py`, `tests/test_retry_error_log.py` e os diffs de `test_reprocess_conferencia.py`, `test_poison_attachment.py` e `test_poison_email_isolation.py` não foram lidos linha a linha; `test_attachment_no_overwrite.py` foi lido em parte. A força deles foi medida pelos mutantes.
- Gates de frontend/TS não executados.
- Produção não acessada; paridade conferida só no DEV.
- Nenhuma chamada real ao Claude, ao Storage, ao IMAP ou ao banco; a migration 155 não foi reconferida no banco.
- `fetch_errors` de `retry_extraction.py` não pagina (anterior).

## Correções aplicadas
Nenhuma correção aplicável: não há bloqueante nem recomendado. Os dois itens enfraquecidos não são
corrigidos automaticamente. O working tree de código está igual ao do início do review. Nada foi
commitado.

## Correções a pedido (mesmo dia, após o relatório)

Pedido do Ricardo: resolver os achados, os defeitos anteriores e a leitura pendente dos testes.
O texto acima descreve o estado encontrado e não foi reescrito.

| # | Item | Desfecho | Observação |
|---|---|---|---|
| O1 | `e.read()` sem proteção no envio | ✅ corrigido | `_http_error_detail`, também nas duas gravações vizinhas |
| O2 | Objeto reaproveitado fora da carência da purga | ✅ corrigido | leitor reenvia sem upsert ao vincular a conta; purga reconfere antes de cada lote |
| O3 | Bucket fixo na guarda de erros | ✅ corrigido | `SUPABASE_STORAGE_BUCKET` |
| O4 | Docstring de `_publish_attachments` | ✅ corrigido | |
| O5 | Desvio `isinstance` só para dublês | ✅ removido | dublês passam a devolver o caminho |
| D1 | Drift do `KEYWORDS` | ✅ documentação atualizada | |
| P1 | `/emails` separava por vírgula | ✅ corrigido | `lib/attachmentNames.ts` |
| P2 | Varredura igualava anexo por tamanho | ✅ corrigido | compara os bytes |
| P3 | `retry_extraction` extraía arquivo divergente | ✅ corrigido | pula o e-mail inteiro |
| P4 | Link não baixado fazia o conjunto parecer completo | ✅ corrigido | anexo de link nunca resolve o erro do e-mail |
| P5 | Arrecadação depois de número longo | ✅ corrigido | passada extra com os cinco DVs; 249 PDFs do cache, 0 mudança |
| P6 | `fetch_errors` sem paginação | ✅ corrigido | |
| P7 | F811 em `read_emails.py` | ✅ corrigido | |
| P8 | Status nulo em `reprocess_message` | ✅ corrigido | não grava e sai com 1 |

Ataque independente sobre o diff das correções: 3 defeitos demonstrados, os três corrigidos
(conjunto parcial no `retry`; bucket errado lido como objeto ausente; purga ignorando e-mail que
virou `pendente`/`falha` durante a execução). A 2ª rodada foi validada por teste e mutante, **sem
novo atacante**.

**Leitura pendente:** os três testes novos e os três diffs de teste foram lidos por inteiro, sem
defeito novo.

Gates finais: pytest 2471 (baseline 2440) · frontend-vite 934, lint, typecheck e prune verdes (antes
das correções de Python da 2ª rodada, que não tocam TypeScript) · paridade 34/34 após regravar o
manifesto · mutantes em cópia isolada: 18 na 1ª rodada (2 sobreviveram, testes reforçados,
vermelhos) e 3 na 2ª, todos vermelhos.

**Continua em aberto:** 2 avisos F401 anteriores e não listados (`backfill_fiscal_documents.py`,
`supabase_log.py`); execução de 75 s sem causa; se algum `storage_key` fiscal antigo ou anexo de
conta aponta para outro documento (não medido); `e2e` não executado; 8ª cópia em produção, commit e
PR. A janela entre a reconferência da purga e o DELETE do lote é mínima, mas não é zero.

Nada foi commitado.

**Atualização (mesmo dia):** a 8ª cópia foi feita pelo Ricardo, com paridade 34/34 e SHA-256 de
`read_emails.py`, `extract_pdf.py` e do manifesto conferidos na tela (o `febraban.py`, pela
paridade). Falta uma execução do Email Reader depois da cópia; commit e PR seguem pendentes.
A execução das 16:15 terminou com exit 0 (1 e-mail novo, conta pelo corpo; sem anexo).
Às 16:25 o primeiro anexo passou pelo envio novo (conta 2768; objeto no bucket conferido). O Ricardo
confirmou a conta como correta.

## Pendências resolvidas depois (mesmo dia)

| Item | Desfecho |
|---|---|
| Anexo ou registro fiscal apontando para outro documento | medido: contas 521 e 2373 exibiam documento de outra conta; corrigidas, com a 1591, pela migration 156 (autorizada) |
| Execução de 75 s | tempo gasto na gravação do log na máquina de produção; origem no sistema operacional não determinada |
| 2 avisos F401 | removidos; manifesto de deploy regravado (`supabase_log.py`) |
| `e2e` em navegador | não executado: a regra do projeto veda rodar no ambiente do agente |
| Janela da purga | fechada: 2ª conferência depois do DELETE, com restauração; 9 mutantes vermelhos |

Gates: pytest 2479 passed (antes 2471) · ruff (F) sem achado · paridade 34/34 na cópia do DEV.

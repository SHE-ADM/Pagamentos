# Code Review — Features (2026-11-27, 2º passe)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (passo de ataque + verificação adversarial)
Delta: 16 arquivos alterados (+512/−346), 3 novos (`scripts/error_log_guard.py`, `tests/test_retry_error_log.py`, `tests/test_text_reading_failure.py`). Os relatórios untracked em `docs/review/` ficaram fora.
Régua: CLAUDE.md (global, workspace e projeto), `docs/knowledge/pipeline-extracao.md`, skills `pipeline-extracao` e `scripts-manutencao`
Gates: pytest 2373 passed · paridade de deploy 34/34 (cópia do DEV) · ruff (F) limpo nos arquivos de código tocados · EOL LF · lint/typecheck/testes TS não executados (diff sem TypeScript)
Verificação adversarial: 2 contestações; 1 confirmado, 1 enfraquecido, 0 refutados

Revisados a remoção da contingência por regex, a releitura de JSON, a adoção do código do texto no
registro do Vision, a linha digitável quebrada, os dois reprocessadores, os testes e a documentação.
Nenhum bloqueante. Uma lacuna de teste confirmada e uma perda de correção determinística de alcance
reduzido.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
- [tests/test_reprocess_conferencia.py:128] `[verificado]` O teste não prova que os erros antigos são listados antes do reprocessamento.
  Falha:     `_list_error_ids` movido para depois de `process_message` → o script lista e apaga o erro que a própria execução gravou; o documento fica sem conta e sem registro, com a suíte verde.
  Evidência: mutante em cópia isolada, 12 passed no arquivo; o contestador confirmou que nenhum outro teste da suíte o pega. `process_message` é mockado e não entra em `chamadas`; a asserção só prova "GET antes do PATCH".
  Correção:  registrar `process_message` na mesma lista e exigir o GET dos erros antes dele.
  Regra:     CLAUDE.md § Todo componente tem teste ("Teste que promete uma garantia tem de entregá-la")
  Veredito:  CONFIRMADO

### 🔵 Opcionais
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2362] `[verificado, rebaixado]` quando a leitura do texto falha, o registro do Vision não recebe `apply_beneficiario_final`, e a data impressa só vence quando o código do texto é adotado (não quando o Vision já leu o mesmo código, `own == code`). No HEAD o fallback aplicava as duas. Sonda: grava 08/12 e a securitizadora, contra 18/12 e o beneficiário final na leitura de texto. Rebaixado porque exige JSON inválido 2× **e** o Vision errar campos que o prompt já pede. **Não aplicar `apply_text_due_date` sem filtro**: em guia de arrecadação ele sobrepõe a data-limite do modelo pelo vencimento do tributo (sonda do contestador). Forma segura: beneficiário final sempre; data impressa só se o código do registro for o do texto, bancário e fora de guia, seguida de `_settle_due_date_dependents`. O ramo `own == code` também não tem teste (mutante com a suíte do arquivo verde).
- [tests/test_text_reading_failure.py:306] a variável `corpo` e a asserção do seu tamanho não participam do cenário.

## Pendências (trabalho incompleto)
- Commit do delta pendente; produção está à frente do repositório remoto — recomendada (exige pedido explícito)
- [progress.md:224] falta um caso real de falha de leitura em produção — opcional

## Drift código × documentação
- `scripts/reprocess_message.py` diverge de `.claude/skills/scripts-manutencao/SKILL.md:44`: a skill diz que só saem erros "cujo documento foi relido" e que nenhum sai se a gravação de um erro novo falhar. O script apaga todos os anteriores quando o status não é `falha`, sem conferir a releitura (ex.: download do link que falhou), e `process_message` apaga o marcador `erro_api` independentemente da guarda (comportamento anterior). A regra descrita vale para `retry_extraction.py` — decisão pendente sua.

## Não coberto
- Gates de frontend/TS não executados.
- Produção não acessada; paridade conferida só no DEV.
- Medições no bucket e no banco citadas na documentação não foram repetidas.
- Nenhuma chamada real ao Claude; os cenários de extração usam o modelo simulado.
- `fetch_errors` de `retry_extraction.py` não pagina (anterior; não exercido com mais de 1.000 linhas).

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| R1 | Teste não prova a listagem antes do reprocessamento | ✅ corrigido | `tests/test_reprocess_conferencia.py`; mutante vermelho (1 failed) e revertido em cópia isolada |

Gates após a correção: pytest 2373 · paridade 34/34 · ruff (F) limpo no arquivo corrigido
Baseline (Passo 3):    pytest 2373 · paridade 34/34
Re-review do diff da correção: sem achado novo. Nenhum arquivo de produção mudou, então o manifesto
não foi regravado.

Não corrigido por decisão sua: o drift, os 2 opcionais (o primeiro rebaixado pela contestação) e as
pendências. Nada foi commitado.

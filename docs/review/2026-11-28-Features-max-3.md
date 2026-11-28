# Code Review — Features (2026-11-28, 3º passe)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (passo de ataque + verificação adversarial)
Delta: 43 arquivos alterados (+1660/−501) e 9 novos (+1.769 linhas: `attachmentNames.ts` e teste, `scripts/error_log_guard.py`, migrations 155 e 156, 4 testes Python). Os relatórios untracked de `docs/review/` ficaram fora.
Régua: CLAUDE.md (global, workspace e projeto), `docs/knowledge/`, skills do projeto
Gates: pytest 2479 passed · Vitest frontend-vite 934, api-backend 620, shared 53, portal-next 2 · lint 0 · typecheck OK · prune 0 · ruff (F) nos `.py` do delta sem achado · vulture (60%) 4 itens, nenhum em linha do delta · paridade 34/34 na cópia do DEV · sem CRLF nos arquivos do delta · e2e não executado (a regra do projeto veda o navegador no ambiente do agente)
Verificação adversarial: 1 contestação; 1 confirmado, 0 enfraquecidos, 0 refutados

O delta passou por dois reviews max no mesmo dia. Este passe concentrou o ataque no que foi
alterado depois do último deles (restauração na purga, migration 156) e repassou o código do
delta. Um recomendado, reproduzido por execução, na restauração da purga. Nenhum bloqueante.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
- [scripts/purge_orphan_attachments.py:326] `[verificado]` A falha na conferência feita depois do DELETE só restaura o lote quando é `RestError`.
  Falha:     leitura truncada nessa 2ª conferência (`http.client.IncompleteRead` ou JSON cortado, que `rest_get` não converte) → `_apagar_em_lotes` loga "Falha no lote" e devolve None → o lote fica apagado, nada é restaurado nem gravado em `logs/purge_restore_*`, e as cópias em memória se perdem; objeto que ganhou referência durante o DELETE some do bucket.
  Evidência: execução com a leitura real de `rest_get` e `urlopen` simulado: nos dois casos `retorno=None apagados=['a.pdf', 'b.pdf'] restaurados=[]`. O ramo do DELETE (linha 322) já trata essas classes.
  Correção:  restaurar o lote em qualquer exceção do bloco pós-DELETE, com `log.exception`.
  Regra:     docstring do módulo ("RECONFERE DEPOIS DE APAGAR"); CLAUDE.md global, recurso/estado consistente em caminho de erro.
  Veredito:  CONFIRMADO (probabilidade baixa: exige a falha de leitura e uma referência nova na mesma janela; há exit 1, registro das chaves e backup diário)

### 🔵 Opcionais
- [scripts/purge_orphan_attachments.py:298] O nome da cópia em disco admite 200 caracteres; somado ao caminho do projeto pode passar de 260 no Windows sem caminho longo habilitado. A falha é logada e resta o backup (não reproduzido).
- [scripts/supabase_rest.py:63] `rest_get` não converte `HTTPException`/`ValueError` em `RestError`; nos demais chamadores o script encerra com traceback (anterior ao delta).

## Pendências (trabalho incompleto)
- Commit e PR do delta; produção e banco (migrations 155 e 156) estão à frente do repositório remoto — recomendada (exige pedido explícito)
- Já registradas em `progress.md`: registros fiscais 1449 e 1450 apontam para objeto ausente; e2e das rotas protegidas a conferir no CI; casos reais ainda não exercitados em produção (nome ocupado, objeto reaproveitado, falha de leitura) — opcional
- Marcadores `TODO`/`FIXME`, testes pulados e código de debug no delta: nenhum

## Drift código × documentação
- `scripts/purge_orphan_attachments.py` diverge por omissão de `CLAUDE.md` § Comandos: o texto diz que cada lote é reconferido "antes de apagar" e não cita a 2ª conferência com restauração (a skill `scripts-manutencao` e a docstring citam) — decisão pendente do usuário

## Não coberto
- Testes Python do delta não foram relidos linha a linha neste passe (lidos nos passes anteriores); só trechos de `test_purge_recent_objects.py` e `test_reprocess_conferencia.py`.
- Diffs de `docs/knowledge/pipeline-extracao.md`, `docs/deploy/historico-deploys.md`, `docs/db/historico-migrations.md` e da skill `pipeline-extracao` não foram relidos.
- Mutantes e fuzz dos passes anteriores não foram repetidos.
- Nenhuma chamada real ao Claude, ao Storage, ao IMAP ou ao banco; migrations 155 e 156 revisadas pelo texto, sem reconferência no banco.
- Produção não acessada; paridade conferida só no DEV.

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| R1 | Falha pós-DELETE fora de `RestError` não restaurava o lote | ✅ corrigido | `except Exception` com `log.exception`; teste novo com `IncompleteRead` e `ValueError`, vermelho com o mutante (`except RestError`), mutante revertido e conferido |

Gates após a correção: pytest 2480 (+1) · ruff (F) sem achado nos 2 arquivos · paridade 34/34
Baseline (Passo 3): pytest 2479 · ruff (F) sem achado · paridade 34/34
TypeScript não foi tocado pela correção (gates do Passo 3 valem).
Re-review do diff da correção: sem achado novo.

Não corrigido por decisão sua: drift do `CLAUDE.md`, opcionais, commit/PR.
Sem deploy: a purga roda só no DEV (fora do manifesto).
Nada foi commitado.

**Atualização (mesmo dia, a pedido):** o drift do `CLAUDE.md` foi resolvido e a correção R1 foi
registrada em `progress.md`, `docs/knowledge/pipeline-extracao.md` e na skill `scripts-manutencao`.

# Code Review — Features, `reprocess_classification_overrides.py` e delta 158/159 (2026-11-30)

## Resumo
Alvo: `reprocess_classification_overrides.py` (`.claude/skills/scripts-manutencao/SKILL.md`, nota sobre o
script; `docs/knowledge/pipeline-extracao.md`, classificação contábil forçada). Sem plano ou checklist próprio.
Modo: max (ataque + adversarial)
Delta: 12 arquivos alterados (+307/−27) e 3 novos de código (migrations 158 e 159, teste), além do relatório
`max-2`. O script-alvo **não está no delta**: os achados sobre ele são anteriores a esta mudança.
Régua: `CLAUDE.md` global, do workspace e do projeto; skills `migrations-supabase` e `scripts-manutencao`
Gates: pytest 2526 · `npm test` 620 + 954 + 2 + 53 · lint exit 0 · typecheck exit 0 · prune exit 0 ·
e2e não executado (exige navegador) · SonarCloud não executado (roda no CI)
Verificação adversarial: 7 contestações; 4 confirmados, 3 enfraquecidos, 0 refutados

Nenhum bloqueante. No delta, um recomendado (migration 158 editada depois de aplicada). No script-alvo, três
recomendados e quatro opcionais.

**Medição somente leitura** (toda requisição diferente de GET bloqueada; 2.633 contas em 2026-11-30): uma
execução sem `--dry-run` alteraria **8 contas** e faria 38 write-backs, dos quais 34 sem efeito, 1 sobre
cadastro vazio e **3 sobrescrevendo** a classificação atual (sk 1052, 1237 e 1249). Nenhuma conta do sk 1204 e
nenhuma da cadeia de reembolso (sk 1262) casa regra forçada hoje.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
- [scripts/reprocess_classification_overrides.py:84] O write-back fica com a primeira classificação lida do histórico e é coletado mesmo de conta que não muda. `[verificado]`
  Falha:     o cadastro volta a uma classificação antiga: sk 1237 de 3/55 (igual à conta 1769, a mais nova com regra) para 3/2; sk 1249 de 3/33 (conta 2483; write-back de 2026-11-13 na trilha) para 3/42; sk 1052 de 9/61 para 3/48.
  Evidência: `setdefault` sobre leitura sem `order=`; linha 116 coleta sem olhar o retorno de `_apply_account_change`; o pipeline grava a cada conta nova (vale a última). Nos três fornecedores nenhuma conta com regra mudaria.
  Correção:  coletar só de conta que muda; definir qual conta prevalece é decisão de negócio.
  Veredito:  CONFIRMADO
- [scripts/reprocess_classification_overrides.py:147] O script relata sucesso que não verificou. `[verificado]`
  Falha:     PATCH do fornecedor com HTTP 500 → aviso, seguido de linha de sucesso, contagem cheia e exit 0. "Fornecedores atualizados" é `len(writebacks)`: conta os sem mudança (34 de 38 hoje) e aparece sem o prefixo de dry-run.
  Evidência: `main()` executado com dublês; retorno de `update_supplier_classification` ignorado; linha 149.
  Correção:  contar só os `True`, pular valor igual, exit diferente de zero em falha, prefixo no resumo.
  Regra:     `CLAUDE.md` global, "nunca silenciar erro" e exit code de falha.
  Veredito:  CONFIRMADO
- [scripts/reprocess_classification_overrides.py:108] A isenção da cadeia de reembolso não existe no script. `[verificado]`
  Falha:     conta do sk 1262 com assunto de transporte ou tipo `cte` → 4/339 na conta e no cadastro; as contas seguintes da cadeia herdam esse padrão. No pipeline ela fica inalterada.
  Evidência: `apply_forced_classification` retorna cedo para `SUPPLIER_SIGNAL_FIXED_CHAIN`; o script chama `resolve_forced_classification` direto. Reproduzido com dublês. Zero contas casam hoje.
  Correção:  pular a cadeia antes de resolver (a marca é efêmera: definir o critério), com teste que execute `reclassify_accounts`.
  Regra:     `CLAUDE.md` do projeto, cadeia de reembolso.
  Veredito:  CONFIRMADO
- [supabase/migrations/158_classificacao_por_valor.sql:42] A 158 foi editada depois de aplicada, mudando o efeito da reexecução. `[verificado]`
  Falha:     a versão que rodou religava a marca ao reexecutar; a do arquivo não. O git não guarda a versão aplicada, e o histórico ("reexecução = UPDATE 0") descreve a antiga sem registrar a edição.
  Evidência: aplicação às 15:30 e edição às 16:55 de 2026-11-30 (transcrições das sessões); banco sem divergência de estado.
  Correção:  decidir entre restaurar o SQL aplicado ou registrar a exceção em `docs/db/historico-migrations.md`.
  Regra:     `.claude/skills/migrations-supabase/SKILL.md`, "Migration já aplicada é IMUTÁVEL".
  Veredito:  CONFIRMADO

### 🔵 Opcionais
- [scripts/reprocess_classification_overrides.py:70] `[verificado, rebaixado]` Contas existentes são reescritas sem destacar intervenção humana. Hoje as contas 1624, 1627, 1633, 1669, 1713 e 1714 (sem assunto nem descrição, indício de lançamento manual) iriam do plano 34 para o 49 pelo fallback do tipo `dar / dare`. As contas 1758 e 1855 voltariam de 34 para 11: a troca 11→34 coincide com a troca de fornecedor no formulário (compatível com preenchimento automático), então voltar ao 11 pode ser o correto.
- [scripts/reprocess_classification_overrides.py:76] `[verificado, rebaixado]` A linha de conta do dry-run não imprime `sk_supplier`, e a nota da skill manda conferir o sk 1204. O sinal existe só no bloco de write-back (`supplier sk=1204`), que também aparece quando nada muda.
- [scripts/reprocess_classification_overrides.py:99] `[verificado, rebaixado]` Paginação sem `order=` sobre três páginas. Oito leituras não perderam nem repetiram linha; a ordem retornada não é a de id e pode mudar entre o dry-run e a aplicação.
- [scripts/reprocess_classification_overrides.py:79] `[verificado, rebaixado]` Falha no PATCH de conta aborta o laço, sem resumo, sem write-back e sem registrar o id. A falha é visível e a reexecução recupera, salvo erro persistente.
- [scripts/reprocess_classification_overrides.py:64] PATCH sem condição sobre o par lido: edição feita entre a leitura e a gravação é sobrescrita.

## Pendências (trabalho incompleto)
- Nenhum teste executa o script (`tests/` não o cita) — recomendada
- Frontend e schema do delta não publicados; decisão do usuário registrada em `max-2`: deixar como está — opcional
- Nenhuma inclusão real do sk 1204 conferida desde a aplicação (registrado em `progress.md`) — opcional

## Drift código × documentação
- Docstring do script ("So altera a conta quando a classificacao diverge da atual") não menciona que o write-back sai também de conta sem mudança — decisão pendente do usuário
- Docstring do script diz usar a "mesma logica/fonte unica da extracao"; o script não aplica a isenção da cadeia de reembolso — decisão pendente do usuário

## Não coberto
- e2e de acessibilidade e SonarCloud não executados; baseline contra `HEAD` não estabelecido.
- `ContaForm.tsx` revisado pelos trechos do diff, não o arquivo inteiro.
- Migrations 158/159 não reexecutadas (exigiria escrita na base compartilhada).
- O script não foi executado em modo de escrita. A medição usa o código do script com a rede restrita a GET.
- Concorrência de dois UPSERTs do mesmo `gmail_message_id` sob a 159 não foi provocada.

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| R1 | Write-back com a primeira classificação | ⏸️ adiado | fora do delta e define regra de negócio (qual conta prevalece) |
| R2 | Sucesso não verificado | ⏸️ adiado | fora do delta |
| R3 | Cadeia de reembolso sem isenção | ⏸️ adiado | fora do delta; exige definir o critério |
| R4 | 158 editada após aplicada | ⏸️ adiado | artefato aplicado: decisão do usuário |

Gates após a correção: não se aplica (nenhum código alterado)
Baseline (Passo 3):    pytest 2526 · `npm test` 620 + 954 + 2 + 53 · lint/typecheck/prune exit 0
Re-review do diff da correção: não se aplica

Nada foi commitado.

## Segunda rodada (2026-11-30) — R1 a R4 por pedido do usuário

R1 trata do write-back da classificação **forçada** (sk 1052, 1237 e 1249 na medição). A regra por valor
(migrations 158/159) segue exclusiva do sk 1204 e não foi alterada.

| # | Desfecho | O que mudou |
|---|---|---|
| R1 | ✅ corrigido | o cadastro só é gravado quando a conta mais recente (maior id) que casa uma regra muda; leitura com `order=id` (cobre também o opcional da paginação) |
| R2 | ✅ corrigido | só grava e conta o que difere; falha não gera linha de sucesso, retém as contas do fornecedor e sai com exit 1; resumo marca o dry-run; fornecedores são gravados antes das contas |
| R3 | ✅ corrigido | sk 1262 pulado por inteiro (228 contas na medição) |
| R4 | ✅ exceção registrada | `docs/db/historico-migrations.md` |

Achado na revisão da própria correção, corrigido: com a regra nova, uma conta do sk 1204 afetada podia não
aparecer no bloco de fornecedores; a linha de conta passou a mostrar o `sk` (cobre o opcional do dry-run).
Reproduzido por teste e mutante, sem contestação independente. A rodada também não teve revisão independente.

Gates: pytest 2539 (+13) · 15 mutantes, 15 vermelhos, arquivo restaurado · `npm test`, lint, typecheck e
prune não repetidos (nenhum arquivo TypeScript mudou nesta rodada).
`--dry-run` somente leitura sobre a versão final: 8 contas a alterar (todas do sk 1354), 0 fornecedores.

Limites conhecidos: fornecedor de funcionário (trigger 070 zera o valor) conta como atualizado; falha na
leitura do cadastro leva a gravar sem a marca `[SOBRESCREVE]`; a conta mais recente define o cadastro mesmo
cancelada.

Seguem em aberto: reescrita de contas existentes sem destacar intervenção humana (1624, 1627, 1633, 1669,
1713 e 1714), PATCH de conta sem tratamento de erro nem condição sobre o par lido.

**Decisão sobre a execução (2026-11-30):** o usuário optou por **não aplicar** o script. Novo
`--dry-run` repetiu as 8 contas e 0 fornecedores. A leitura da trilha não mostrou mudança de plano
nas seis sem assunto e mostrou, na 1758 e na 1855, 11→34 junto da troca de fornecedor (sk 1→1354).
Nada gravado.

## Terceira rodada (2026-11-30) — limites conhecidos, por pedido do usuário

| Limite | Desfecho | O que mudou |
|---|---|---|
| Funcionário contado como atualizado | ✅ corrigido | detectado antes da gravação (espelho do predicado da 070, com teste de paridade) e relatado à parte; par 0/0 devolvido pelo banco também não conta |
| Falha de leitura gravava sem `[SOBRESCREVE]` | ✅ corrigido | leitura estrita: falha ou cadastro ausente retém o fornecedor e as contas, exit 1; a gravação usa `return=representation` e exige uma linha com o par enviado |
| Conta cancelada definia o cadastro | ✅ corrigido | só conta não cancelada define o cadastro; a cancelada segue reclassificada |
| Achado ao corrigir: falha ao ler o plano de contas virava "sem regra" | ✅ corrigido | plano carregado de uma vez; falha ou plano vazio aborta antes de gravar (antes, uma conta mais antiga podia passar a definir o cadastro) |

O script deixou de usar `supplier_defaults` e `update_supplier_classification` do leitor, que não distinguem
falha de ausência. `read_emails.py` não mudou.

Gates: pytest 2552 (+13) · 27 mutantes, 27 vermelhos, arquivo restaurado (a primeira passada deixou vivos
"cadastro ausente" e "`status_id` fora do `select`"; os testes foram endurecidos) · `--dry-run` somente
leitura: 8 contas, 0 fornecedores, sem falhas. `npm test`, lint, typecheck e prune não repetidos. Sem revisão
independente.

Seguem em aberto: reescrita de contas existentes sem destacar intervenção humana (a restrição de execução da
skill continua valendo) e PATCH de conta sem tratamento de erro nem condição sobre o par lido.

## Quarta rodada (2026-11-30) — exclusão das 8 contas, por pedido do usuário

A restrição documental virou código: `_HELD_ACCOUNT_IDS` exclui 1624, 1627, 1633, 1669, 1713, 1714,
1758 e 1855. A saída lista as excluídas que a regra mudaria; elas contam como "não muda" na escolha da
conta mais recente, de modo que uma conta anterior não grava o cadastro. A exclusão é por id.

Gates: 5 testes novos, vermelhos antes da correção · arquivo de teste do script 31 verdes · 13 mutantes,
13 vermelhos, arquivo restaurado · `--dry-run` somente leitura: 8 excluídas, 0 contas e 0 fornecedores a
gravar. `npm test`, lint, typecheck e prune não repetidos. Sem revisão independente.

Seguem em aberto: reescrita de outras contas existentes sem destacar intervenção humana e PATCH de conta
sem tratamento de erro nem condição sobre o par lido.

Nada foi commitado.

# Code Review — Features, migration 158 (classificação por valor) (2026-11-30)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (ataque + adversarial)
Delta: 5 arquivos alterados (+143/−21) e 2 novos (migration 158, 188 linhas; teste, 52 linhas)
Régua: `CLAUDE.md` do workspace e do projeto, skills do repositório, `.gitattributes`
Gates: pytest 2520 · `npm test` 620 + 948 + 2 + 53 · lint exit 0 · typecheck exit 0 · prune exit 0 · e2e não executado (exige navegador) · SonarCloud não executado (roda no CI)
Verificação adversarial: 2 contestações; 1 confirmado, 1 enfraquecido, 0 refutados

Nenhum bloqueante. No banco, conferido somente em leitura: trigger e função ativas, ACL da função restrita a
`postgres`, `supplier` sem escrita para `anon`/`authenticated`, só o sk 1204 marcado, nenhuma linha de
sonda residual e nenhum par inconsistente com o cadastro nas contas do sk 1204.

**Premissa a confirmar (regra de negócio, não é defeito do código):** o replay da regra sobre as 18 contas
não canceladas do sk 1204, usando a classificação atual das anteriores, deixa **13 em branco (0/0)** e
classifica 5 (4 iguais à atual, 1 diferente). A maioria dos valores desse fornecedor não se repete. Antes da
158 essas 13 receberiam o padrão do cadastro. O replay não mede o futuro; mede o histórico disponível.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
- [tests/test_classificacao_por_valor_migration.py:13] A guarda lê só o arquivo da 158, mas o docstring promete travar "uma migration posterior". `[verificado]`
  Falha:     uma 159 que redefina `fn_set_classification_by_amount` sem `status_id <> 9`, ou recrie a trigger como `BEFORE INSERT OR UPDATE`, ou a remova → suíte verde.
  Evidência: `_SQL` aponta para o nome fixo; a contestação aplicou uma 159 mutante numa cópia e o teste não falhou.
  Correção:  derivar função e trigger da ÚLTIMA definição em todas as migrations, e reprovar `DROP` sem recriação.
  Regra:     `CLAUDE.md` §2 — "Teste que promete uma garantia tem de entregá-la".
  Veredito:  CONFIRMADO

### 🔵 Opcionais
- [apps/frontend-vite/src/components/organisms/ContaForm.tsx:197] `[verificado, rebaixado]` `resetSupplier` não incrementa `supplierReqRef`; um `getSupplier` que responda depois do POST oculta os selects com o fornecedor limpo. Janela muito estreita, sem dano a dado (o submit exige fornecedor). Correção de uma linha.
- [supabase/migrations/158_classificacao_por_valor.sql:80] No UPSERT do reprocessamento, quando o payload leva o par, a conta existente recebe o valor da trigger (a mais recente de mesmo valor, ou 0/0 se a única referência for ela própria cancelada). Antes recebia o padrão do cadastro; o cabeçalho já avisa.
- [skills/email-reader/scripts/read_emails.py:5073] Para fornecedor marcado, a classificação forçada (tributo/transporte) é sobreposta na conta, mas o write-back ainda grava o par forçado no cadastro. Sem efeito prático no sk 1204; relevante ao marcar outro fornecedor.
- [apps/frontend-vite/src/components/organisms/ContaForm.tsx:248] Se `getSupplier` falhar num fornecedor marcado, os selects ficam visíveis e a escolha é trocada pelo banco sem aviso.
- [apps/frontend-vite/src/components/organisms/ContaForm.tsx:346] `role="status"` inserido já com conteúdo pode não ser anunciado por leitor de tela.
- [supabase/migrations/158_classificacao_por_valor.sql:38] Reexecutar a migration religa a marca do sk 1204 mesmo que tenha sido desligada de propósito.

## Pendências (trabalho incompleto)
- Frontend e schema ainda não publicados (o delta não está commitado); o banco já aplica a regra, então a tela de produção mostra selects cuja escolha é sobreposta para o sk 1204 — recomendada

## Drift código × documentação
- Trigger 158 diverge de `docs/knowledge/api-crud.md` (§ classificação default, a partir da linha 436): a seção descreve o prefill e o write-back sem a exceção do fornecedor marcado — decisão pendente do usuário
- Trigger 158 diverge de `CLAUDE.md` e `docs/knowledge/pipeline-extracao.md` (classificação forçada com "precedência máxima"): para fornecedor marcado a trigger vence — decisão pendente do usuário
- `CLAUDE.md` diz "Só INSERT"; o cabeçalho da 158 registra que o UPSERT de reprocessamento também é afetado — decisão pendente do usuário

## Não coberto
- e2e de acessibilidade e SonarCloud não executados.
- Testes novos do `ContaForm` não foram validados por mutante neste review.
- Comportamento da trigger não reexecutado (exigiria escrita na base compartilhada); vale o registro de aplicação da migration.
- Baseline contra `HEAD` não estabelecido; todos os gates passaram no estado revisado.

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| R1 | Guarda não enxergava migration posterior | ✅ corrigido | `tests/test_classificacao_por_valor_migration.py` mede a última definição da função e o último evento da trigger; mutantes em cópia isolada ficaram vermelhos (função sem filtro, com `$$` e com marcador nomeado; `INSERT OR UPDATE`; `DROP TRIGGER`; `DISABLE TRIGGER`; `DROP FUNCTION`) |

Gates após a correção: pytest 2521 (+1)
Baseline (Passo 3):    pytest 2520 · `npm test` 620 + 948 + 2 + 53 · lint/typecheck/prune exit 0 (a correção só tocou teste Python)
Re-review do diff da correção: 1 achado novo (redefinição com `$function$` escapava do regex), corrigido e coberto por mutante; não passou por contestação independente, porque foi reproduzido pelo mutante.
Limite da guarda: não detecta `DISABLE TRIGGER ALL/USER` nem comentário em bloco.

## Segunda rodada (2026-11-30) — itens não corrigidos

| Item | Desfecho |
|---|---|
| `resetSupplier` não invalidava a busca em voo | ✅ corrigido |
| UPSERT de reprocessamento trocava o par de conta existente | ✅ migration 159, aplicada com autorização do usuário |
| Write-back do par forçado em fornecedor marcado | 📄 mantido e documentado: consultar a marca no leitor ou na API duplicaria a regra |
| Falha de `getSupplier` sem aviso | ✅ aviso na tela e `console.error` |
| Região `role="status"` inserida já com conteúdo | ✅ região sempre montada |
| Reexecução da 158 religava a marca | ✅ a marca só nasce junto com a coluna |
| Três divergências código × documentação | ✅ `CLAUDE.md`, `api-crud.md`, `pipeline-extracao.md` |
| Guarda cega a `DISABLE TRIGGER ALL/USER` e comentário em bloco | ✅ coberto, com casos sintéticos |
| Testes do `ContaForm` sem validação por mutante | ✅ 11 defeitos plantados, 11 vermelhos |
| Comportamento da trigger não reexecutado | ✅ 158 e 159 executadas em cluster descartável; sondas da 159 verdes na base compartilhada |
| e2e de acessibilidade e SonarCloud | ⬜ não executados (navegador e CI) |
| Publicação do delta | ➖ decisão do usuário (2026-11-30): deixar como está |
| Premissa de negócio (valores que não se repetem ficam 0/0) | ✅ aceito pelo usuário (2026-11-30) para o sk 1204; a regra é exclusiva desse fornecedor |

Gates da segunda rodada: pytest 2525 (+4) · `npm test` 620 + 954 (+6) + 2 + 53 · lint/typecheck/prune exit 0.
A segunda rodada não passou por revisão independente.
Depois dela entrou uma guarda (a trigger só escreve centro e plano), validada por mutante: pytest
2526 (+1).

Nada foi commitado.

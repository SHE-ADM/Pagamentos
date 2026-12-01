# Code Review — Features (2026-12-01)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (ataque + adversarial)
Delta: 8 arquivos alterados, 0 novos, +139/−12 linhas
Régua: CLAUDE.md (global, workspace, projeto) + skill pipeline-extracao
Gates: pytest 2598 passed, 1 skipped · npm test 620+954+2+53 passed · lint 0 · typecheck OK · prune OK · paridade 34/34 · hashes de febraban.py e manifesto conferem · vulture e e2e não executados (vulture exige alvo; e2e exige navegador)
Verificação adversarial: 1 contestação; 0 confirmados, 1 enfraquecido, 0 refutados
Mutantes (cópia isolada): 7 de 7 vermelhos (sem `read > iss`, `>=`, sem guarda `iss`, teto 2, teto 0, guia ignorada, presumido ignorado).
Medição (somente leitura, 1.580 contas com código): os números do doc se confirmam. Só 5 trocas pelo fator sobre data lida posterior à emissão (17, 20, 29, 31 e 33 dias); os casos de 1 dia são as contas 2838-2841, e as demais têm origem diferente (guia, prorrogação, sk 1262). As quatro contas estão com vencimento no dia 23.
Veredito: mudança correta e bem travada; sem bloqueantes nem recomendados.

## Achados
### 🔴 Bloqueantes
Nenhum
### 🟡 Recomendados
Nenhum
### 🔵 Opcionais
- [skills/email-reader/scripts/read_emails.py:8083] [verificado, rebaixado] A REEMISSAO não consulta a política: uma 2ª leitura do mesmo boleto sem `issue_date` ou sem `due_date` devolve o fator (dia 24) e `new_due > old_due` regrava o vencimento, inclusive em conta paga. A nota "Vencimento gravado 23…" passa a contradizer a coluna. Rebaixado porque exige não determinismo do Vision no reenvio, o impacto é de 1 dia e o padrão já existia para prorrogações. Correção possível: não regravar quando o barcode é idêntico, a nova data é o fator e a diferença é de ≤1 dia.
- [febraban.py:593-603] "Emissão conhecida", na gravação, pode ser a data de recebimento do e-mail (fallback). Só importa no caminho do corpo, com data escrita no texto. Sem impacto medido.

## Pendências
Nenhuma.

## Drift código × documentação
Nenhum.

## Não coberto
- Produção: cópia e agendamentos não verificáveis daqui (a skill não executa nada lá).
- `_apply_text_due_to_vision` não recebe a exceção de 1 dia (documentado; nenhum caso medido).
- Boleto novo com esse defeito ainda não observado.

## Correções aplicadas (Passo 8, a pedido do usuário)

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| O1 | Reemissão regravava o fator 1 dia à frente | ✅ corrigido | `_is_factor_echo` (read_emails.py) + `febraban.reissue_echoes_emitter_skew`; `ReemissaoEcoCallSiteTest` e `EcoDoFatorNaReemissaoTest`; 4 mutantes vermelhos |
| O2 | "Emissão conhecida" pode ser a data de recebimento | ⏸️ adiado | Sem impacto medido; mudar seria regra de negócio |

Gates após a correção: pytest 2607 (+9) · paridade 34/34 após `--update` do manifesto.
Pendente do usuário: copiar `read_emails.py`, `febraban.py` e o manifesto para a produção. Nada foi commitado.

Atualização posterior (2026-12-01): a cópia para a produção foi feita pelo usuário, com paridade 34/34 e hashes conferidos (ver `docs/deploy/historico-deploys.md`, 5º deploy).

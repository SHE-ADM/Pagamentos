# Code Review — Features (2026-11-26, 2º passe)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (passo de ataque + verificação adversarial)
Delta: 8 arquivos alterados (+251/−56), 1 teste novo (278 linhas). Os relatórios de 25/11 e 26/11 (untracked) ficaram fora do delta.
Régua: CLAUDE.md (global, workspace e projeto), docs/knowledge/pipeline-extracao.md, skill `pipeline-extracao`
Gates: pytest 2351 passed · paridade de deploy 34/34 (cópia do DEV) · EOL LF · lint/typecheck/testes TS não executados (diff sem TypeScript)
Verificação adversarial: 3 contestações; 2 confirmados, 1 parcialmente enfraquecido (metade confirmada), 0 refutados

Revisados a releitura de JSON, o valor da contingência por regex, o `.docx` sem valor, a linha
digitável quebrada, o manifesto, o teste novo e a documentação. Nenhum bloqueante. Um defeito de
valor anterior a este diff e duas lacunas de teste.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:605] `[verificado]` Sem código de barras utilizável, a contingência por regex grava como valor o primeiro número do texto (anterior ao diff).
  Falha:     JSON malformado 2× e sem código → "001-9 … R$ 716,14" grava R$ 1,00; "Pedido 4587 … R$ 716,14" grava R$ 458,00; "vencimento 10/12/2026 …" grava R$ 10,00. A conta é salva; o Vision de tier 2 não roda.
  Evidência: execução com o modelo simulado, igual no HEAD e na árvore de trabalho; em `read_emails` a única validação é `if not payload.get("amount")`.
  Correção:  decidir a regra (ex.: na contingência exigir centavos ou "R$"; sem isso, valor vazio → Vision).
  Veredito:  CONFIRMADO
- [skills/pdf-contas-pagar/scripts/febraban.py:264] `[verificado]` Nenhum teste trava os critérios de escolha de `_best_broken_line`.
  Falha:     trocar o retorno por `(plausible,)`, só pelo DV, ou inverter a prioridade mantém a suíte verde; a regressão escolheria o bloco errado (código e valor errados).
  Evidência: 3 mutantes com 2351 passed. A única fixture com vários blocos é rejeitada pelos dois critérios ao mesmo tempo.
  Correção:  dois casos em que os critérios divergem.
  Regra:     CLAUDE.md § Todo componente tem teste (validação por mutante)
  Veredito:  CONFIRMADO
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2583] `[verificado]` A guarda "registro de falha passa intacto" de `_docx_tier2_amount` não tem teste.
  Falha:     sem a guarda, resposta truncada ou 2 pagáveis num `.docx` com imagem trocam a falha explícita por 1 registro lido da imagem.
  Evidência: mutante com 2351 passed; execução mostrou a troca por `docx_vision`.
  Correção:  caso de teste com `_failure_record` e imagem com valor.
  Veredito:  CONFIRMADO

### 🔵 Opcionais
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2596] `[verificado, rebaixado]` a chamada a `_adopt_arrecadacao_barcode` em `_docx_tier2_amount` é inalcançável: código adotável já teria preenchido o valor em `apply_arrecadacao_amount` (0 casos em 40.221 códigos aceitos).
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2593] a troca pelo registro da imagem descarta o código de barras lido no texto do `.docx`, e a imagem pode ser outro documento (o tier 2 do PDF também troca o registro inteiro).
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2107] JSON malformado numa resposta com N pagáveis cai no regex e grava 1 conta (anterior ao diff; dedução do código, não executada).
- [tests/test_regex_fallback_amount.py:56] linhas 56 e 66 com continuação de linha colapsada em espaços.

## Pendências (trabalho incompleto)
- [progress.md:54] 3ª cópia para produção sem conferência de SHA-256 — recomendada (passo manual seu)
- Commit do delta pendente — opcional (exige pedido explícito)

## Drift código × documentação
- `extract_pdf.py` diverge de `CLAUDE.md` § Pipeline de extração: o texto diz que na contingência o valor sai do código de barras, "nunca do 1º número do texto"; sem código, ou com código recusado, sai do 1º número (o próprio teste `test_sem_valor_impresso_a_autorrefutacao_continua_valendo` afirma R$ 1,00). A skill e `docs/knowledge/pipeline-extracao.md` têm a mesma frase sem a ressalva completa — decisão pendente sua.

## Não coberto
- Gates de frontend/TS não executados.
- Paridade e SHA-256 conferidos só no DEV; produção não foi acessada.
- Medição própria restrita ao cache local (76 PDFs com linha bancária, 76 códigos adotados; 7 ilegíveis). A medição do bucket citada na documentação não foi repetida.
- Custo da releitura (2ª chamada paga, inclusive resposta em prosa no Vision) não medido.
- Frequência real dos cenários dos achados em produção não medida.

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| R1 | Contingência por regex grava o 1º número do texto | ⏸️ adiado | anterior ao diff e muda regra de negócio (quando aceitar um valor sem código) |
| R2 | Critérios de `_best_broken_line` sem teste | ✅ corrigido | 2 casos novos; 3 mutantes vermelhos |
| R3 | Guarda de registro de falha no `.docx` sem teste | ✅ corrigido | 1 caso novo; 1 mutante vermelho |

Gates após a correção: pytest 2354 (+3) · paridade 34/34
Baseline (Passo 3):    pytest 2351 · paridade 34/34
Mutantes aplicados em cópia isolada; nenhum arquivo de produção mudou nesta correção (hashes
conferidos), então o manifesto não precisou ser regravado.
Re-review do diff da correção: sem achado novo (a 1ª versão da fixture não exercia a escolha entre
blocos; os 2 testes ficaram vermelhos e foi acrescentada a linha de ruído).

Não corrigido por decisão sua: R1, o drift, os 4 opcionais e a conferência de SHA-256.
Nada foi commitado.

## R1 — resolvido a pedido (26–27/11)

| Item | Desfecho |
|---|---|
| R1 — contingência grava o 1º número do texto | ✅ corrigido: `extract_amount` aceita só total rotulado e inequívoco; senão, vazio |
| Drift do `CLAUDE.md`, da skill e do documento de extração | ✅ atualizado para o comportamento novo |
| Manifesto de deploy | ✅ regravado |

Medição que definiu a regra (cache local, 98 páginas com gabarito): 1º número 97 erradas; só exigir
centavos 12 erradas (a recomendação inicial deste review, descartada); regra adotada 65 certas,
33 sem valor, 0 erradas.

Versão final no bucket (somente leitura, 2.415 PDFs, 26 ilegíveis): por página, 536 certas, 484 sem
valor, 1 divergente (a fatura imprime R$ 2.771,03 e o código de barras traz R$ 2.771,09). Documentos
sem código utilizável com conta vinculada: 683; 210 com valor, os 210 conferem; 473 sem valor.

Ataque independente em 2 rodadas:
- 1ª: encargo, subtotal, parcial e número partido lidos como total; corrigidos por veto de contexto.
- 2ª: o veto descartava um total e deixava outro passar sozinho (defeito introduzido pela 1ª
  correção); corrigido contando a quantia vetada como divergência. Em vez de 3ª rodada, a
  propriedade "veto só tira certeza" foi testada em 300.000 textos aleatórios, 0 violações.
- Desempenho: linha com 20.000 espaços levava 9 s; hoje milissegundos.

Gates finais: pytest 2372 · 19/19 mutantes vermelhos (cópia isolada) · paridade 34/34 · diagnóstico
do editor em `extract_pdf.py` sem avisos · gates TS não executados.

Riscos residuais:
- instrução com redação não prevista, sendo o único total rotulado do documento;
- boleto sem valor impresso com outra quantia sozinha na célula do valor;
- milhar partido do tipo "1 7.616,14" (indistinguível da coluna de quantidade);
- vencimento, fornecedor e CNPJ da contingência continuam sendo palpites do regex (fora do R1).

Pendente: commit e cópia para produção de `extract_pdf.py` e `deploy-manifest.json`.

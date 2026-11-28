# Code Review — Features (2026-11-26)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (passo de ataque + verificação adversarial)
Delta: 2 arquivos alterados (+46/−8), 1 teste novo (149 linhas). O relatório anterior (`2026-11-25-Features-max.md`, untracked) ficou fora do delta.
Régua: CLAUDE.md (workspace + projeto), docs/padrao-execucao.md (via CLAUDE.md)
Gates: pytest 2334 passed · paridade de deploy 34/34 · EOL LF · lint/typecheck TS não executados (diff só Python)
Verificação adversarial: 1 contestação; 1 confirmado, 0 enfraquecidos, 0 refutados

Revisados o retry de JSON malformado, o uso do valor do código de barras no fallback por regex, o
manifesto e o teste novo. Um recomendado: a segunda barreira recusa códigos corretos em PDFs reais.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:1861] `[verificado]` `barcode_self_refuted` usa como referência dois palpites do regex (1º número e 1ª data do texto) e recusa códigos de barras corretos.
  Falha:     JSON malformado 2× → fallback regex → boleto de R$ 322,61 gravado como R$ 260,00; boleto de R$ 987,66 (1ª data lida `0108-01-06`) gravado como R$ 618,00. Nada adiante corrige o valor.
  Evidência: medição sobre `data/pdfs_inbox`: todos os códigos com DV válido têm o valor impresso no texto; a barreira recusa 6 PDFs (4 códigos distintos). Subagente reproduziu de ponta a ponta. Em 3 deles (BRASPRESS) o próprio fator é implausível, então trocar a data de referência não os recupera.
  Correção:  valor do código impresso no texto (formato BR, com fronteira numérica) confirma o código; `barcode_self_refuted` só decide quando ele não está impresso. `barcode_dv_refuted` segue incondicional.
  Regra:     comentário em `build_record_from_json` e CLAUDE.md § Pipeline de extração: a autorrefutação vale no caminho visual; no texto ela custaria códigos bons.
  Veredito:  CONFIRMADO (não é regressão: o HEAD gravava o mesmo palpite; o diff fica incompleto nesses casos)

### 🔵 Opcionais
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:1864] código recusado com valor divergente não gera nota de divergência, só o "conferir valores" genérico.
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2071] código recuperado pelo Vision depois do `build_record_regex` não substitui o palpite (`apply_barcode_amount` só preenche valor ausente).
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:1964] o caminho visual não relê quando o JSON vem malformado; o documento vira registro de falha (reprocessável).

## Pendências (trabalho incompleto)
Nenhum marcador, stub ou teste pulado no delta. A pendência do review de 25/11 (teste de erro não retentado) foi atendida.

## Drift código × documentação
Nenhum.

## Não coberto
- Gates de frontend/TS não executados (fora do delta).
- Custo do retry (2ª chamada em JSON malformado) não medido em produção.
- A medição usa o cache local de PDFs, não o acervo inteiro; a contagem de códigos distintos difere entre os dois métodos usados (77 por arquivo no script do review, 86 por página no subagente).
- Risco teórico: a junção frouxa de `extract_linha_digitavel` (padrão 4) produzir um bloco errado com DV válido e valor também impresso. Nenhum caso encontrado em 4.991 mutantes.

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| R1 | Autorrefutação recusa códigos corretos no fallback regex | ✅ corrigido | `_amount_printed_in_text` + `build_record_regex`; 3 testes novos; 4 mutantes vermelhos e revertidos |

Gates após a correção: pytest 2337 (+3) · paridade 34/34 (manifesto regravado)
Baseline (Passo 3):    pytest 2334 · paridade 34/34
Medição no cache local: valor do código adotado em 77/77 boletos com DV válido (antes 71/77)
Re-review do diff da correção: sem achado novo

Não corrigido por decisão sua: os 3 opcionais.
Nada foi commitado.

## Segunda rodada — riscos residuais (a pedido)

Os "Não corrigido" acima foram tratados depois do deploy da primeira correção.

| Item | Desfecho |
|---|---|
| Código recusado sem nota de divergência | corrigido (`_apply_regex_barcode_amount`) |
| Código recuperado pelo Vision não disputava o valor | corrigido (registro regex montado depois da busca do código) |
| Caminho visual não relia JSON malformado | corrigido (`_request_json`, fonte única com o caminho de texto) |
| Linha quebrada aceitava o 1º bloco de 14 dígitos | endurecido (`_best_broken_line`: DV geral e faixa de valor) |

Gates: pytest 2346 (+9) · paridade 34/34 (manifesto regravado) · 7 mutantes vermelhos e revertidos
Cache local: 628 textos, 0 diferenças na linha digitável extraída; 7 arquivos ilegíveis fora da medição
Residual: no fallback regex, código recusado não preenche mais valor ausente (em `pdf_text` o tier 2 lê o papel;
em `docx_text` a conta fica sem valor); corrupção com DV, valor e fator plausíveis segue indetectável.
Pendente: commit e nova cópia para produção.

## Terceira rodada — itens em aberto (a pedido)

A "Pendente: nova cópia para produção" da segunda rodada foi cumprida (34/34 e SHA-256 conferidos).

| Item em aberto | Desfecho |
|---|---|
| `.docx` ficava sem valor após código recusado | corrigido (`_docx_tier2_amount`: tenta a imagem embutida) |
| Medição só no cache local | feita no bucket: 2.380 PDFs, 3.126 textos, 25 ilegíveis, 0 diferença na linha digitável; 1.028/1.028 códigos com DV válido adotados (1.025 com o valor impresso) |
| Gates de frontend/TS não executados | typecheck e lint exit 0; `npm test` com 2 falhas no `AiChatWidget` em paralelo; `frontend-vite` em série 147 arquivos / 926 testes aprovados; demais workspaces aprovados |
| Conta 2678 não conferida | R$ 716,14 no banco (somente leitura); única conta de contingência existente |
| Documentação do comportamento | skill `pipeline-extracao`, `historico-deploys.md`, `progress.md` |

Gates: pytest verde (+5 casos de `.docx`) · paridade 34/34 (manifesto regravado) · 4 mutantes vermelhos e revertidos
Sem solução em código: corrupção com DV, valor e fator plausíveis não é detectável.
Não medido: frequência da releitura paga em produção (só o log de lá a mostra).
Pendente: 3ª cópia para produção e commit (exige pedido explícito).

## Atualização documental

3ª cópia: paridade 34/34 exibida em produção; SHA-256 ainda não conferido. `CLAUDE.md` e
`docs/knowledge/pipeline-extracao.md` atualizados. Commit pendente (exige pedido explícito).

# Code Review — Features (2026-11-25)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (passo de ataque + verificação adversarial)
Delta: 2 arquivos alterados, 1 novo, +29/−8 linhas (+87 do teste novo)
Régua: CLAUDE.md (workspace + projeto), docs/padrao-execucao.md (via CLAUDE.md)
Gates: pytest 2328 passed · paridade de deploy 34/34 · EOL LF · lint/typecheck TS: não executados (diff só Python)
Verificação adversarial: 1 contestação; 0 confirmados, 1 enfraquecido, 0 refutados
Revisados: retry de JSON malformado em `extract_fields_with_claude`, sobrescrita do valor pelo barcode em `build_record_regex`, manifesto e teste novo. Veredito: sem bloqueante nem recomendado; um achado opcional.

## Achados

### 🔴 Bloqueantes
Nenhum

### 🟡 Recomendados
Nenhum

### 🔵 Opcionais
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:1853] `[verificado, rebaixado]` O valor do barcode sobrescreve o valor lido por regex sem checar `barcode_dv_refuted`.
  Falha: texto com "Valor do Documento R$ 716,14" e linha digitável de DV refutado (valor 10×) → `amount=7161.4` (medido), antes 716.14. Rebaixado porque só ocorre no fallback regex (Claude falhou), exige linha corrompida em `pdf_text` (CLAUDE.md: DV refutado é quase só `pdf_vision`) e a conta sai com a nota "conferir valores".
  Correção: `if bc_amount and not barcode_dv_refuted(rec["barcode"])` + caso de teste.

## Pendências (trabalho incompleto)
- tests/test_regex_fallback_amount.py — falta caso provando que erro que não seja `JSONDecodeError` (ex.: `VisionTruncatedError`) NÃO é retentado, como o comentário do código afirma — opcional

## Drift código × documentação
Nenhum.

## Não coberto
- Retry dobra a chamada à API em JSON malformado (custo, sem teto além de 2); aceito, não medido em produção.
- Mutantes validados: removida a sobrescrita → 2 testes vermelhos; `JSON_PARSE_ATTEMPTS=1` → 1 vermelho. Arquivo restaurado e paridade reconferida.
- Nenhum gate de frontend/TS executado (fora do delta).

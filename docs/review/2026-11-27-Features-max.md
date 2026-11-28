# Code Review — Features (2026-11-27): riscos residuais da contingência

## Resumo
Alvo: riscos residuais do review de 26/11 (valor, vencimento, fornecedor e CNPJ deduzidos do texto)
Modo: correção a pedido, com ataque adversarial independente e validação por mutante
Decisão do usuário (27/11): **remover a contingência por regex**
Medição que a sustentou (banco, somente leitura): de 1.365 contas vindas de texto, 1 saiu da
contingência — a 2678, gravada com R$ 1,00 no lugar de R$ 716,14.

Antes desta rodada, a 4ª cópia foi conferida em produção: paridade 34/34 e SHA-256 idêntico.

## O que mudou
- Leitura de texto que falha → registro de falha → Vision no PDF → falhando, `extracao_falhou`.
- Removidos: `build_record_regex`, `extract_amount` e seus vetos, `extract_date`, `extract_cnpj`,
  `extract_supplier_name`, `extract_invoice_number`, `extract_payment_method`,
  `classify_document`/`KEYWORDS` e `febraban.extract_barcode` (sem outro consumidor).
- `_adopt_text_barcode`: o código impresso no texto entra no registro único do Vision só com DV não
  refutado e valor igual.
- `reprocess_message.py`: apaga somente os erros que existiam antes da execução.

## Achados do ataque adversarial
| # | Achado | Origem | Desfecho |
|---|---|---|---|
| A1 | `reprocess_message.py` apagava o erro gravado pela própria execução | script anterior; alcançável por esta mudança | ✅ corrigido |
| A2 | Código adotado mantinha a data imposta pelo código descartado, com nota falsa | desta mudança | ✅ corrigido |
| A3 | Data presumida (hoje) vencia o fator de boleto atrasado | desta mudança, achado na 2ª rodada | ✅ corrigido (verificado por teste e mutante; sem 3ª rodada do atacante) |
| A4 | `.docx` com leitura falha não tenta a imagem embutida | decisão de desenho | mantido: falha visível; a imagem pode ser outro documento |
| A5 | Duas linhas novas sem teste | desta mudança | ✅ coberto |

## Itens abertos, tratados a pedido (3ª e 4ª rodadas)

| Item | Desfecho |
|---|---|
| `retry_extraction.py` apagava erros de arquivo não relido | ✅ arquivo: só se relido; e-mail e API: só com todos os anexos e conta gravada |
| Reprocessadores apagavam o antigo mesmo sem gravar o novo | ✅ `scripts/error_log_guard.py` |
| `_strip_json_fences` quadrático | ✅ sem regex no final (0,37 s com 20 mil espaços antes) |
| Data presumida vencia o fator no texto bem-sucedido (anterior) | ✅ corrigido |
| Código próprio válido do Vision substituído por outro (boleto e guia de 44) | ✅ preservado, com nota |
| Importação `timedelta` sem uso; comentário com nome antigo | ✅ limpos |
| `.docx` com leitura falha não usa a imagem | ❌ implementado e **retirado**: gerava conta parcial ou híbrida |
| `.docx` sem valor lia a imagem (publicado na 3ª cópia) | ✅ **removido**: imagem alheia virava conta; volta ao comportamento commitado |
| Linha de arrecadação escondida por número longo (anterior) | ⏸️ **adiado**: a correção criava falso pagável; 0 diferença em 2.429 PDFs |
| Complexidade e literais duplicados apontados pelo editor (anteriores) | ⏸️ não são defeitos; refatoração ampla fora de escopo |

Residual novo conhecido: link cujo download falhou não consta em `attachment_names`, então o
conjunto "completo" não o cobre (anterior). No tier 2 do PDF, dois boletos de mesmo valor numa
página só e Vision sem código: o 1º código do texto é adotado, como no caminho de texto.

Gates finais: pytest 2373 · paridade 34/34 · ruff (F) limpo nos arquivos tocados · mutantes das
rodadas 3 e 4 vermelhos (versão final: 11/11) · gates TS não executados.

## Gates (2ª rodada)
pytest e paridade: ver a saída da sessão. Mutantes em cópia isolada: 27/27 vermelhos.
Adoção em PDFs reais do cache: 108/108 páginas com código conferido, 0 adoções com valor errado.
Gates de frontend/TS não executados (diff sem TypeScript).

## Riscos residuais
- Com a IA falhando no texto **e** no Vision, a conta não nasce sozinha: fica em `/erros` para
  reprocesso. O corpo do e-mail segue como fallback e pode gerar uma conta a partir dele
  (comportamento já existente para qualquer falha de anexo).
- Em `.docx`, a falha de leitura do texto é final.
- Cada falha de leitura passa a custar uma chamada ao Vision.
- Dentro do Vision, vencimento e fornecedor continuam sendo leitura do modelo, como em todo PDF
  escaneado.

## Publicação
5ª cópia (`extract_pdf.py`, `febraban.py`, `deploy-manifest.json`) em produção em 27/11: paridade
34/34 e SHA-256 dos três arquivos conferidos na tela; Email Reader executou às 15:00 com resultado
`0`. Os scripts de reprocessamento rodam só no desenvolvimento.
Commit pendente (exige pedido explícito).

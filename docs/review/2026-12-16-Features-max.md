# Code Review — Features, PDF com camada de texto cifrada (2026-12-16)

## Resumo
Alvo: nenhum (review do diff completo)
Modo: max (passo de ataque + verificação adversarial)
Delta: 8 arquivos alterados (+241/−8) e 1 novo (`tests/test_unreadable_text_layer.py`, 317 linhas)
Régua: `CLAUDE.md` (global, workspace e projeto), skills `pipeline-extracao` e `testes-e-gates`
Gates: pytest 2700 passed, 1 skipped · vulture 10 apontamentos, nenhum em `extract_pdf.py` · paridade do manifesto 34/34 · gates JS não executados (nenhum arquivo JS/TS no delta) · SonarCloud não executado (roda no CI)
Verificação adversarial: 12 contestações; 5 confirmados, 1 enfraquecido, 0 refutados

O desvio de página cifrada ao Vision resolve o caso 3261. A segunda defesa (releitura quando o valor
não está ancorado) introduz três regressões contra o `HEAD`: conta que deixa de ser criada, conta com
valor de uma dedução e sem código de barras, e bypass da retenção de guia federal suspeita. As três
foram reproduzidas por execução. **O código com esses três defeitos está em produção desde 2026-12-16**
(`docs/deploy/historico-deploys.md`). Veredito: corrigir e copiar para a produção.

## Achados

### 🔴 Bloqueantes

- **B1** [skills/pdf-contas-pagar/scripts/extract_pdf.py:2950] Leitura visual com valor **zero** é considerada ancorada e substitui o registro. `[verificado]`
  Falha:     texto com "Desconto 0,00", valor do texto 332,70 não impresso, Vision devolve `amount: 0` → registro com 0,00 e sem código → o leitor grava `sem_valor` e **não cria a conta**. No `HEAD`, a conta era criada com o código.
  Evidência: executado nas três lentes e contra o `HEAD`; de ponta a ponta por `extract_and_store_accounts` com banco mockado (`saved=[]`). `amount_printed_in_text(0, 'Desconto 0,00') == True`. O prompt manda devolver 0 em campo de valor em branco.
  Correção:  exigir valor > 0 em todo registro visual antes de considerá-lo ancorado.
  Regra:     CLAUDE.md § Pipeline de extração ("preservar a conta: perda silenciosa é pior que linha a revisar").
  Veredito:  CONFIRMADO (3/3)

- **B2** [skills/pdf-contas-pagar/scripts/extract_pdf.py:2950-2954] Valor visual **contradito pelo código de DV íntegro** é aceito por estar impresso em qualquer lugar do texto. `[verificado]`
  Falha:     código de 445,45, texto com "Outras deducoes 12,34", Vision devolve 12,34 → conta de **R$ 12,34, `barcode` nulo**, sem a ressalva "confira antes de pagar". Perdem-se a 1ª impressão da dedup e a fonte do vencimento.
  Evidência: executado; `saved=[('boleto', 12.34, None)]`. O `or` das âncoras deixa a presença no texto vencer o código, e `_adopt_bank_barcode` recusa o código por divergência de valor.
  Correção:  havendo código bancário de DV íntegro no registro de texto, a substituição exige que algum registro visual confirme o valor dele.
  Regra:     CLAUDE.md § Pipeline de extração (código como fonte determinística; dedup, impressão 1).
  Veredito:  CONFIRMADO (3/3)

- **B3** [skills/pdf-contas-pagar/scripts/extract_pdf.py:2923-2962] A substituição descarta o código que faz o leitor **reter guia federal com boleto de banco**. `[verificado]`
  Falha:     registro de texto `darf` ou `das` com código bancário, valor não impresso, Vision sem código e com outro valor impresso → `is_bank_slip_on_federal_guide` passa de True para False: **a guia suspeita de fraude vira conta**, sem linha `guia_suspeita` em `/erros`.
  Evidência: executado; `HEAD`: `held=True`, nenhuma conta. Working tree: `saved=[('das', 300.0, None)]`, `held=False`. As exceções de `extract_pdf.py:1829` e `1907` só preservam código lido pelo próprio Vision.
  Correção:  registro de texto de guia federal (ou `tributo`, que o assunto pode reclassificar) com boleto de banco não entra na substituição.
  Regra:     CLAUDE.md § Pipeline de extração ("Guia FEDERAL com boleto de banco é RETIDA").
  Veredito:  CONFIRMADO (3/3)

### 🟡 Recomendados

- **R1** [skills/pdf-contas-pagar/scripts/extract_pdf.py:2959] O registro visual substituto não recebe `apply_beneficiario_final` nem `apply_boleto_document_number`, que o caminho irmão `_tier2_vision` aplica. `[verificado]`
  Falha:     boleto securitizado com "Beneficiário Final" e Nº do Documento impressos no texto, valor não impresso, Vision com valor impresso → conta no nome da securitizadora e com o Nosso Número em `invoice_number`.
  Evidência: executado; `HEAD`: `CREDOR REAL LTDA / 11222333000181 / 778899`. Working tree: `SECURITIZADORA XYZ SA / 99888777000166 / NN123456`.
  Correção:  com um único registro visual, aplicar os dois overrides sobre `doc_text`.
  Regra:     CLAUDE.md § Tipo de documento e classificação ("Beneficiário Final vence"; "`invoice_number` de boleto = Nº do Documento da ficha").
  Veredito:  CONFIRMADO

- **R2** [skills/pdf-contas-pagar/scripts/extract_pdf.py:2269-2273] Uma única página cifrada desliga o split de um carnê inteiro, sem retorno ao split se a leitura visual falhar. `[verificado]`
  Falha:     12 páginas pagáveis legíveis + 1 página longa cifrada, leitura visual do documento truncada → **0 contas** e 1 registro `falha`. No `HEAD`, 12 contas. A docstring em `:1378` afirma "nunca perde o documento".
  Evidência: executado contra o `HEAD` com `VisionTruncatedError` injetado. Não medido: com que frequência 12 pagáveis estouram `VISION_MAX_TOKENS=8000`.
  Correção:  exige decisão. Cair no split quando o Vision falha grava as N legíveis, mas o pagável da página cifrada some sem registro (o motivo de o desvio vir antes do split); manter como está perde as N de forma visível. A terceira via (split + página cifrada isolada ao Vision) é desenho novo.
  Veredito:  CONFIRMADO

### 🔵 Opcionais

- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2944] Mesmo valor nas duas leituras mantém o texto sem comparar o vencimento; uma data visual divergente, já paga, é descartada sem nota. `[verificado, rebaixado]`: o registro gravado é idêntico ao do `HEAD`, não é regressão.
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2581] `amount_printed_in_text` não tem fronteira à direita dos centavos e o `\s` cruza linha: casa 445,45 em "445,4567" e em "Carteira 4\n45,45".
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2269] `has_unreadable_text_page` acrescenta uma extração de texto completa de todas as páginas de todo PDF, além da que `_payable_pages` já faz.
- [skills/pdf-contas-pagar/scripts/extract_pdf.py:2618] O fechamento da docstring de `_text_read_incomplete` foi parar na coluna 0, alteração acidental.

## Pendências (trabalho incompleto)
- Nenhum marcador, stub ou teste pulado no delta.
- [tests/test_unreadable_text_layer.py:206] `AmountAnchorTest` não tem caso de valor visual zero, de valor contradito pelo código, de guia federal nem de Beneficiário Final: por isso B1, B2, B3 e R1 passaram com a suíte verde — recomendada, fecha junto com as correções.

## Drift código × documentação
- `extract_pdf.py:1378` diz "Falso positivo custa uma leitura visual; nunca perde o documento"; o comportamento medido em R2 é perda das contas quando o Vision falha — decisão pendente do usuário.
- `.claude/skills/pipeline-extracao/SKILL.md` e `docs/knowledge/pipeline-extracao.md` descrevem "a leitura visual só substitui o registro com todos os valores ancorados" sem as exceções que B1, B2 e B3 exigem — sincronizar depois de aceitar as correções.
- `progress.md:142` ("Paridade verificada") continua datada de 2026-12-04, enquanto a linha acima registra deploy e paridade em 2026-12-16 — decisão pendente do usuário.

## Não coberto
- Nenhuma chamada à API real nem reprocessamento de PDF real: o comportamento do modelo foi simulado. A frequência em produção de B1, B2 e B3 não foi medida.
- As medições citadas nos docs (1.513 PDFs, 5 disparos, 9 de 1.548 contas) não foram refeitas.
- O estado da máquina de produção e os SHA-256 registrados em `historico-deploys.md` foram lidos, não verificados.
- Não foi consultado o banco para saber se alguma conta de 2026-12-16 passou pelo caminho de substituição.

---

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| B1 | Valor visual zero ancorado por "Desconto 0,00" | ✅ corrigido | `_vision_reading_anchored` exige valor > 0; `test_zero_vision_amount_is_not_anchored_by_a_blank_field` |
| B2 | Valor impresso vencia o código de DV íntegro | ✅ corrigido | `_vision_reading_anchored` exige um registro que confirme o código; `test_printed_figure_does_not_beat_the_sound_barcode` |
| B3 | Bypass da retenção de guia federal | ✅ corrigido | `_may_be_held_as_fake_guide` antes da releitura; `test_bank_slip_on_a_federal_guide_keeps_the_evidence_that_holds_it` e `test_generic_tax_guide_with_a_bank_slip_is_left_to_the_reader` |
| R1 | Beneficiário Final e Nº do Documento perdidos | ✅ corrigido | overrides aplicados ao registro visual único; `test_replacement_keeps_the_printed_final_beneficiary_and_document_number` |
| R2 | Página cifrada desliga o split do carnê | ⏸️ adiado | decisão sua: os dois consertos mínimos trocam um modo de perda por outro; a via sem perda é desenho novo |

Gates após a correção: pytest 2705 passed, 1 skipped (+5) · vulture 10, inalterado · manifesto regravado, 34/34
Baseline (Passo 3):    pytest 2700 passed, 1 skipped · vulture 10 · 34/34
Validação por mutante: 6 de 6 vermelhos (zero, código, guia federal, `tributo`, Beneficiário Final, Nº do Documento). A primeira rodada achou o teste do zero fraco; ele ganhou o caso sem código.
Re-review do diff da correção: sem achado novo.

Não corrigido por decisão sua: R2, os 4 opcionais e os 3 itens de drift.
Pendente fora do repositório: copiar `extract_pdf.py` (`4c1aacba525d`) e `deploy-manifest.json` (`e347f3a3d2bd`) para a produção.
Nada foi commitado.

### Desdobramento (mesma data)

- R2 implementado a pedido, pela via sem perda: com ≥ 2 boletos legíveis, cada página cifrada é lida à parte pelo Vision, no fim da lista e com `UNREADABLE_PAGE_NOTE`. pytest 2708 passed, 1 skipped (+3); 12 de 12 mutantes vermelhos.
- Os hashes da linha "Pendente fora do repositório" acima ficaram superados. Copiado para a produção: `extract_pdf.py` `f0915bae402e`, manifesto `1eafc0b74a58`, conferidos pelo usuário contra o DEV.
- Drift resolvido: a docstring de `is_unreadable_page_text` deixou de prometer "nunca perde o documento"; a skill `pipeline-extracao` e `docs/knowledge/pipeline-extracao.md` descrevem as guardas da releitura e o split; `progress.md` traz a paridade de 16/12. Os 4 opcionais seguem em aberto em `progress.md`.
- Achado que este review não pegou, apontado depois pela revisão automática do PR (P2) e reproduzido: o substituto visual sem vencimento nascia com a data do fator, perdendo a prorrogação impressa. Corrigido com `_restore_printed_due_date` e 9 testes (pytest 2717 passed, 1 skipped; 8 de 8 mutantes vermelhos) e copiado para a produção: `extract_pdf.py` `67b253ba1da6`.
- Conferido no banco depois das cópias: nenhuma conta nem linha de `/erros` passou pela releitura do valor enquanto os defeitos estiveram em produção.

# Code Review — Features (2026-12-04)

## Resumo
Alvo: vencimento com dia e mês trocados (contas 2941 e 3022)
Modo: max (ataque + adversarial, 2 revisores independentes)
Delta: leitor, extrator, `febraban.py`, manifesto, testes (2 arquivos novos) e documentação
Régua: CLAUDE.md (global, workspace, projeto) + skill pipeline-extracao
Gates: pytest 2667 passed, 1 skipped (após os opcionais) · paridade 34/34 · vulture com 7 avisos de 60% em funções não alteradas · suítes Node, lint e typecheck não executados (nenhum arquivo TS alterado) · SonarCloud não consultado
Mutantes: 8 vermelhos em `test_damsp_due_date.py` · 15 vermelhos em `test_bank_line_recovery.py` (8 da correção, 5 dos achados deste review, 2 da revisão automática)
Medição em documentos reais (sem gravar), repetida após as correções: 13 anexos de 22 contas visuais abertas sem código; 21 recuperaram o código; nas 22 o vencimento gravado foi confirmado
Veredito: sem bloqueante em aberto.

## Achados

### 🔴 Bloqueantes
- [extract_pdf.py, `_recover_bank_barcodes`] [verificado] O vencimento decidido pelo código descartado sobrevivia ao código recuperado, como se fosse prorrogação. ✅ corrigido (`_undo_discarded_barcode_due_date`).
- [extract_pdf.py, `_recover_bank_barcodes`] [verificado] A data presumida (data da extração) vencia o fator de um boleto atrasado. ✅ corrigido (`_clear_presumed_due_date`).

### 🟡 Recomendados
- [extract_pdf.py, `_bank_line_for`] [verificado] A linha de outra parcela de mesmo valor podia ser adotada. ✅ corrigido (boleto de mesmo valor sem linha conferida veta, salvo com a mesma data).
- [scheduler/deploy-manifest.json] [verificado] Manifesto desatualizado em relação ao código corrigido. ✅ regravado.
- [skill pipeline-extracao e docs/knowledge] [verificado] Documentação contradizia a releitura bancária nova. ✅ atualizada.

### 🔵 Opcionais
- [extract_pdf.py, `_apply_reread_due_date`] A troca de dia e mês podia levar a data para antes da emissão. ✅ corrigido.
- [extract_pdf.py, `_lost_bank_code`] Chave de documento fiscal no campo do código disparava releitura paga. ✅ corrigido.
- [tests/conftest.py] A neutralização das releituras pagas não cobria teste que importasse o extrator só dentro do corpo. ✅ corrigido: o fixture importa o extrator; sonda em processo isolado vermelha no conftest antigo.
- [extract_pdf.py, `_due_date_needs_check`] NF-e ou NFS-e escaneada com data ambígua pagava a releitura da data. ✅ corrigido: documento fiscal sem código não confere (com código, combinado a boleto, continua); mutante vermelho.
- [tests/test_damsp_due_date.py, tests/test_browser_print_guia.py] Casos que passam pelo extrator dependem da data corrente e do limite de 730 dias; quebravam com o relógio adiantado: medido, **6 casos** falhavam entre jun/2028 e jun/2029. ✅ corrigido com o fixture opt-in `fixed_clock`; verde com o relógio em 2029 e 2031.

## Achado da revisão do Vercel Agent
- [extract_pdf.py, `_bank_line_for`] Outro boleto de mesmo valor sem linha **e sem data** legíveis não vetava, e a linha válida podia ser a dele. Reproduzido offline. O mesmo descarte existia na conferência de data por valor (`_slip_due_date`). ✅ corrigidos os dois, com testes e mutantes vermelhos.
- SonarCloud, 1 observação menor (`python:S6659`, comparação de prefixo em `apply_damsp_due_date`). ✅ corrigido.

## Pendências
- ✅ `extract_pdf.py` e o manifesto (correção dos opcionais) copiados para a produção em 2026-12-07; paridade 34/34.
- ✅ (anterior) `extract_pdf.py` e o manifesto (ajuste do veto) copiados para a produção em 2026-12-07; paridade 34/34 conferida pela saída enviada.
- Duas parcelas de mesmo valor com as duas linhas perdidas ficam sem código de barras.
- Data errada e não ambígua em boleto cujo código o modelo nem tentou ler não tem conferência.
- Nenhum lote real processado pela releitura em produção.

## Drift código × documentação
Nenhum conhecido.

## Não coberto
- Produção: cópia e paridade conferidas pela saída enviada pelo usuário; nada é executado lá a partir daqui.

## Dados
- Conta 3022: vencimento, código de barras e observação corrigidos.
- 21 contas em aberto: código de barras gravado e observação de descarte removida, sem alterar vencimento nem situação (relidas após a gravação). Valores anteriores em `logs/backup-barcodes-2026-12-04.json`, na máquina de desenvolvimento.
- Conta 2997: segue sem código; vencimento confirmado pela releitura.

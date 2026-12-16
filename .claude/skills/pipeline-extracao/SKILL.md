---
name: pipeline-extracao
description: >-
  Trabalhar no pipeline de extração de contas a pagar do projeto `pagamentos` — leitura IMAP,
  download de anexo/link, extração por Claude (texto, Vision, .docx), resolução de fornecedor e
  empresa, deduplicação e o status final do e-mail. Cobre as regras que decidem se um documento
  vira conta (fatura+boleto, seguradora, CT-e, não-pagáveis), a autoridade do código de barras
  sobre o vencimento, o guard anti-SSRF do download por link e as armadilhas de robustez que já
  perderam dinheiro em silêncio. Acione SEMPRE que o usuário disser "boleto não extraiu", "e-mail
  ficou em falha", "conta duplicada", "fornecedor errado", "mexer no read_emails/extract_pdf",
  "vencimento errado", "anexo ignorado", ou citar o pipeline de e-mail — mesmo sem dizer "skill".
---

# Pipeline de extração — `pagamentos`

**Casos reais, medições e o histórico de cada regra:** [docs/knowledge/pipeline-extracao.md](../../../docs/knowledge/pipeline-extracao.md).
**Reprocessar/backfill/purga:** skill `scripts-manutencao`. **Publicar:** skill `deploy-producao`.

## Onde mexer

🔴 **`run_reader()` (`skills/email-reader/scripts/read_emails.py`) é a única fonte de verdade da
leitura** — o CLI e o `server/app.py` chamam a mesma função. Nunca duplique lógica no Flask.
`read_emails.py` carrega o `.env` da raiz; `server/app.py` insere o caminho no `sys.path`.

⚠️ **O Flask não tem auto-reload** — reinicie depois de mexer no pipeline. Só no DEV: em produção não há
Flask, e a tarefa agendada lê o arquivo a cada run.

## Ordem de precedência da extração

```
anexo PDF  →  anexo imagem  →  anexo .docx  →  PDF por link  →  imagem inline  →  corpo do e-mail
```

🔴 **O corpo é fallback SÓ quando o anexo não respondeu por nenhum pagável.** O gate é
`attachment_account`, que é `True` tanto para conta NOVA quanto para boleto **deduplicado**. Usar
`accounts_saved == 0` fazia o corpo criar conta espúria com vencimento divergente.

## O que vira conta (as seis regras de decisão)

| Regra | Decisão | Sinal |
|---|---|---|
| **Fatura + boleto no mesmo e-mail** | só o **boleto** vira conta | **barcode + VALOR**, nunca `document_type` |
| **Extrato/demonstrativo/relatório** junto de boleto | descartado mesmo com valor distinto — **exceto com título próprio** | nome/descrição (`_is_statement_document`) + isenção de `_has_own_bank_title` |
| **Seguradora** | só gera conta com linha digitável válida | contexto detectado **só pelo ASSUNTO** |
| **CT-e / transporte** | só o **boleto** gera conta; CT-e sem boleto ⇒ `ignorado` | `_is_boleto_barcode`, não `document_type` |
| **NF-e / NFS-e pura** | não gera conta (`SKIP_ACCOUNT_TYPES`) | exceto **combinada com boleto** no mesmo PDF ⇒ re-rotulada `boleto` |
| **Não-pagáveis** (baixa de recebível, assinatura, marketing) | `skipped_nonpayable` ⇒ e-mail `ignorado`, não `falha` | conservador: só com `amount<=0` **e** sem barcode |
| **Guia federal com boleto de banco** (DAS/DARF/GPS) | **retida**: nenhuma conta, `guia_suspeita` em `/erros`, e-mail `falha` | `febraban.is_bank_slip_on_federal_guide` (44 dígitos, moeda 9, não começa em '8') |

### Guia federal com boleto de banco — RETIDA (decisão do usuário, 30/11/2026)

A guia federal só se recolhe por arrecadação ou PIX; com linha de banco é forte sinal de golpe.

- 🔴 **A retenção vem ANTES de `_finalize_supplier`** — a RPC anexaria o remetente ao cadastro da
  "Receita Federal" (limpeza na migration 157).
- 🔴 **Nada a contorna depois:** sem corpo, ALURA nem lembrete; a linha suspeita não conta como boleto
  real (não descarta a fatura vizinha; `_is_held_attachment_row` é a fonte única das duas decisões); releitura de e-mail já retido não cria conta de guia federal
  sem código; `retry_extraction`, `reprocess_link_emails` e `reprocess_body_emails` mantêm `falha`.
- 🔴 **O extrator conserva o código mesmo com DV refutado** (`barcode_self_refuted` e
  `_discard_dv_refuted_barcode`): apagado, o documento nasceria conta.
- 🔴 **Nem a releitura do valor não ancorado o apaga:** guia federal ou `tributo` (o assunto ainda
  pode torná-la federal) com boleto de banco não vai ao Vision (`_may_be_held_as_fake_guide`). A 1ª
  versão trocava o registro por um visual sem código, e a guia virava conta (review, 16/12/2026).
- **Quem decide o tipo no anexo é o próprio documento:** um `boleto` reclassificado como DAS só pelo
  assunto não é retido (`_UNDECIDED_DOC_TYPES` deixa o assunto decidir só sobre vazio/outro/tributo).
  No corpo, citar honorários ou mensalidade libera (`_FEE_SLIP_HINT_RE`).
- ⚠️ **Passa pela regra:** guia classificada como `boleto`; `tributo` visual com DV refutado; corpo
  que cite honorários ou mensalidade; concessionárias (fora de propósito — há contas pagas assim).
- Guia legítima retida por engano: lançar manualmente. Testes: `tests/test_suspect_federal_guide.py`.

🔴 **A guarda de VALOR preserva o 2º boleto escaneado.** O descarte da fatura só vale para a linha
sem boleto próprio **cujo valor COINCIDE** com um boleto real do e-mail. Valor **distinto** é
outra dívida e é mantido mesmo sem barcode — é o que salva o boleto cujo Vision não leu a linha
digitável (caso LMED). Bias intencional: **preservar a conta**; perda silenciosa é pior que uma
linha a revisar.

🔴 **CARNÊ: valor idêntico em todas as parcelas — a guarda de valor sozinha as APAGA.** A isenção
(`_has_own_bank_title`) tem DOIS sinais, cada um suficiente: **NOSSO NÚMERO próprio e distinto** dos
boletos reais do e-mail (título registrado no banco) **ou CÓDIGO DE BARRAS DESCARTADO** (a linha
TINHA instrumento de pagamento e o extrator o recusou por não confiar nele). Fatura, extrato e
relatório não têm nenhum dos dois. O segundo sinal cobre a parcela escaneada cujo Vision corrompeu
o código **e** cujo nosso número o modelo não leu — era metade da perda da NF 1724. Caso de origem: RAINHA
MARIA, NF 1724 (22/09/2026) — 10 parcelas de R$ 25.092,00 em anexos separados; o Vision leu as
nove imagens corretamente, seis tiveram o código descartado por corrupção e viraram "fatura".
**R$ 150.552,00 perdidos**, e-mail `extraído`, nada em `/erros`. A isenção é ESTREITA: fatura sem
nosso número, ou que repita o do boleto, segue descartada.

🔴 **A isenção vale nas DUAS regras que julgam por sinal fraco: VALOR e EXTRATO.** A de extrato
decide pelo NOME DO ARQUIVO/descrição e só se protegia sozinha enquanto a linha tinha barcode
(`if _is_boleto_barcode(...): return False`) — desde que o visual passou a DESCARTAR o código
refutado, um boleto escaneado chamado "relatorio_cobranca.pdf" perderia o código e seria apagado
pelo nome. O extrato de verdade (caso Correios id 605) não tem nosso número nem código: segue fora.

🔴 **DEAD-MAN SWITCH só na regra da SEGURADORA** (`_warn_discarded_payable`), a única que NÃO
isenta — ela exige linha digitável válida por decisão de negócio (kit digital = fatura + boleto com
valores diferentes). Ali o descarte permanece, então vira linha em `/erros` com o payload cru.
⚠️ **Nas regras de valor e de extrato não há switch, e a ausência é deliberada:** a condição de
entrada já é a NEGAÇÃO EXATA da isenção, então ele seria **inalcançável** — código que nunca roda
parece proteção sem ser. Ali o pagável é PRESERVADO, que é melhor do que reportado.

🔴 **`extract_and_store_accounts` roda em DOIS PASSOS** — não regredir para o loop anexo-a-anexo,
que era cego ao resto do e-mail. Passo 1 extrai todos os anexos e coleta as linhas; Passo 2 grava,
já sabendo se existe boleto real e quais valores ele tem. Isso torna a regra **independente da
ordem** dos anexos.

🔴 **Seguradora: contexto SÓ pelo assunto.** Ampliar para `supplier_name` ou domínio do remetente
**destruiria contas que existem hoje** — "Porto Seguro" é fornecedor legítimo de vários ramos
(contas 348, 58 e 617 sobrevivem exatamente por isso).

## Vencimento — o código de barras é autoritativo, com exceções (prorrogação, guia, fator adiantado)

O fator de vencimento (posições 6–9) é escrito pelo emissor e é imune à inversão dia/mês que o
Vision comete ao ler a data impressa. Mas ele só manda quando o barcode é **confiável**:

| Gate | Regra | Caso |
|---|---|---|
| 1 | o **valor embutido** no barcode bate com o `amount` (tol. 1 centavo) | id 463: barcode embaralhado por OCR ditou uma data impossível |
| 2 | `vencimento >= emissão` | id 473/474: boleto securitizado com fator **stale** |

🔴 **Passados os gates, quem arbitra fator × data lida é `febraban.barcode_due_date_supersedes` —
FONTE ÚNICA, consultada pelos DOIS call sites.** O fator vence quando a data lida: **falta**; é
**anterior à emissão**; é a **inversão dia/mês** do fator (id 435); é **anterior** a ele (leitura
de campo vizinho — "Data do Documento", "Data Processamento"; **exceção:** exatamente 1 dia antes e
**posterior à emissão conhecida** é fator adiantado pelo EMISSOR e vence a impressa —
`_EMITTER_FACTOR_SKEW_MAX_DAYS`, contas 2838-2841); ou está a **mais de 60 dias** depois
(4× a folga medida — acima disso, um dígito de MÊS trocado seria acolhido como prorrogação). 🔴 **E
vence SEMPRE quando o vencimento é PRESUMIDO** (marca do caminho do corpo): presumido é palpite, não
papel — submetê-lo à política devolvia "prorrogação" para a data do e-mail e apagava a marca que
permitiria a um lembrete corrigir depois. Fora disso vence a data **IMPRESSA**, e a divergência vai para
`processing_notes` (`due_date_extension_note`) — nunca silenciosa.

🔴 **FATOR ADIANTADO PELO EMISSOR** (contas 2838-2841, 01/12/2026): as fichas imprimem dia 23 e as
linhas digitáveis codificam o dia 24, com DV e valor corretos. As quatro condições da exceção são
cumulativas: boleto (guia já tem regra própria), emissão conhecida, data lida **posterior** a ela e
**1 dia** antes do fator. Não alargar o teto sem caso real: o campo vizinho repete a emissão, e o
resto do histórico medido diverge em 17 dias ou mais. Data **presumida** não ganha a exceção.
⚠️ Conta já gravada com o dia do fator **não se corrige reprocessando** (a dedup só reemite para
vencimento posterior): corrigir o dado. Testes: `FatorUmDiaAdiantadoTest`.
🔴 **A REEMISSÃO não desfaz a exceção** (`_is_factor_echo` + `febraban.reissue_echoes_emitter_skew`): 2ª
leitura do MESMO barcode sem emissão/vencimento devolve o fator, 1 dia à frente da impressa gravada, e
o bloco de reemissão regravava o vencimento (até de conta paga) contra a nota. Só é eco com barcode
idêntico, data nova == fator e ≤ 1 dia à frente; prorrogação real passa. Testes: `ReemissaoEcoCallSiteTest`.

🔴 **PRORROGAÇÃO é a razão da regra.** O beneficiário reimprime a ficha com a data nova e os
juros "A PARTIR DE" dela, mas a linha digitável mantém o fator ORIGINAL. Medido na RAINHA MARIA:
6 boletos num único lote (impresso 05/10 × fator 21/09 na conta 1613), mais a conta 1029, que o
usuário corrigiu **à mão** em 14/08/2026 — a mesma falha, um mês antes.

🔴 **A "rede de segurança" do `register_financial` (`_apply_barcode_due_date`) NÃO decide
sozinha.** Ela existe para os caminhos que não passam pelo extrator (corpo, reprocessos), mas
era a **ÚLTIMA a falar** e revertia a precedência da data impressa que o `apply_text_due_date`
tinha acabado de aplicar. A assinatura era a **nota DUPLICADA** (uma acentuada, outra não) na
conta 1613 — hoje as duas camadas usam a mesma política e a mesma redação de nota.
🔴 **A nota de vencimento é ESTADO** (`strip_due_date_notes`), mas quando a gravação encontra a
data JÁ igual ao fator ela **preserva** a nota "corrigido … → <essa data>"
(`keep_corrected_to`): o gravador não tem mais a data lida original para reescrevê-la, e
apagá-la levava a troca ao banco sem rastro (review max de 2026-09-23).

🔴 **`ref_date` é a data LIDA DO DOCUMENTO, nunca "hoje"** — num reprocessamento histórico o fator
legítimo fica a mais de 2 anos de hoje e o código bom seria descartado. **Fator 0 = boleto à
vista**, legítimo.

🔴 **Barcode que se REFUTA é DESCARTADO** (`barcode_self_refuted`). O OCR de scan desloca dígitos:
o código mantém 44 caracteres — passa no filtro de comprimento — mas sai com valor **10×** e fator
impossível. O gate exige que **os DOIS** testes falhem (valor × `amount`, e fator × data
plausível): um `amount` mal lido ainda tem fator bom, e vice-versa. Isto é proteção **contra
duplicata**: código corrompido não casa o boleto real na 2ª via, e nasce conta duplicada. Medido:
18 corrompidos, **100% `pdf_vision`**. Releitura **não** recupera — não tente reconstruir dígitos.

🔴 **2ª barreira do VISUAL: o DV geral** (`_discard_dv_refuted_barcode`, no FIM de
`_build_records_vision`). 🔴 **Roda no fim da cadeia, nunca no builder:** valor e fator continuam
CERTOS nesse defeito, então anular o código antes da derivação jogava fora a única fonte
determinística do vencimento — desligando no Vision a rede que existe desde o id 435. 🔴 **E o
descarte é MARCADO** (`barcode_discarded_note`): `find_financial_duplicate` lê a marca e aplica
`barcode=is.null` à 3ª impressão. Sem isso o boleto REAL virava "documento sem linha digitável" e
era fundido com a parcela irmã de mesmo valor e vencimento — perda silenciosa pela outra porta
(grupo real: sk 1262, R$ 227,85, 3 de 4 contas). 🔴 **E `barcode=is.null` sozinho NÃO basta:** o
irmão TAMBÉM descartado tem barcode nulo. Com o candidato marcado, o casamento é **vetado** se os
títulos forem provadamente distintos (`_distinct_nosso_numero` ou Nº próprio diferente — as provas
da 1b e da 2); a 2ª via do mesmo título segue casando. Sem o veto, o lote 1582/1583/1584 (mesmo
e-mail, R$ 29.949,43 cada) perdia boletos, e um irmão de código íntegro gravava o SEU código na
conta do descartado. Teste com tabela simulada de verdade: `IrmaosDescartadosNaImpressao3Test`. O
`self_refuted` acima só pega o código cujo VALOR e FATOR saem deslocados; o modo de falha mais
comum é outro — o modelo **converte** por conta própria a linha digitável de 47 para 44 e erra o
campo livre, deixando valor e fator intactos (conta 1614: campo livre com os DVs de bloco no
meio). Medido: **20 códigos** na base, **100% `pdf_vision`** — zero em `pdf_text`/`email_body`,
onde os dígitos vêm do texto. Por isso a guarda é **só do visual**, e o `EXTRACTION_PROMPT` passou
a exigir a linha digitável **como impressa**, proibindo a conversão. Perder a chave de dedup só
é aceitável porque a linha sem barcode deixou de ser confundida com fatura (isenção de carnê).
🔴 **A barreira cobre ARRECADAÇÃO também** (`arrecadacao_dv_refuted`): o Vision devolveu a DAMSP
da conta 1863 com os blocos EMBARALHADOS, e a `barcode_dv_refuted` não a via. Descartado um código
de arrecadação (por DV **ou por tamanho**), **e só ele**, `_recover_arrecadacao_barcode` relê a linha de 48 como impressa e a
adota só com DV geral íntegro **e** valor embutido == valor lido. Vale nas **três** fontes visuais
(`pdf_vision`, `image_vision`, `docx_vision`): `_try_barcode_vision` aceita PDF **ou imagem**
(bloco por `_vision_source_block`; `.docx` segue recusado), e no `.docx` a releitura roda
**dentro** do `TemporaryDirectory`, com a imagem embutida ainda existindo. O bancário só volta pela linha
**impressa** inteira (seção da conta 3022); uma forma de 44 relida nunca é adotada.

## PDF cujo único texto é a MOLDURA do navegador

🔴 **"Salvar como PDF" de uma guia que é imagem** traz só `dd/mm/aaaa, hh:mm <título>` + URL +
`1/1` — passa no limiar de 80 chars e ia para o caminho de TEXTO, que não via a guia (conta
1863: vencimento = data da extração). `content_text_len` mede o texto **sem a moldura**, nos dois
pontos que decidem texto × Vision; o texto enviado ao modelo não muda. Contador "N/M" só com até
3 dígitos e 1 ≤ N ≤ M — competência isolada ("09/2026") é conteúdo, não moldura.
🔴 **Tier 2b** (`_tier2_vision`): guia de arrecadação com `DUE_DATE_ABSENT_NOTE` **e sem data
determinística no TEXTO** (`extract_due_date_from_text` / `extract_payment_deadline_from_text`
nulos) vai ao Vision — o código de arrecadação não tem fator, a data só vem do papel. A marca
sozinha disparava um Vision pago numa GNRE digital cuja data-limite o regex já tinha lido. Boleto
bancário fica fora (o fator já dá a data). Vision sem data lida ⇒ mantém o texto.
🔴 **A marca de presunção sai quando a data é LIDA** (`_drop_absent_due_date_note`) — nos três
pontos que trocam a data presumida: fator, rótulo "Vencimento" e data-limite da guia.
Testes: `tests/test_browser_print_guia.py`. Detalhe: `docs/knowledge/pipeline-extracao.md`.

## PDF com camada de texto cifrada (conta 3261, 16/12/2026)

Fonte em subset sem `ToUnicode`: o PDF renderiza perfeito e o pdfplumber devolve milhares de
caracteres de cifra ou da área de uso privado. O modelo de texto **inventou** fornecedor, valor
(R$ 332,70 por 445,45) e vencimento (14/02/2025 por 17/12/2026), com confiança alta e sem nota.
Não era regressão: as contas 286-288, de junho, vieram do mesmo defeito.

- 🔴 **Página com ≥ 400 caracteres e nenhum termo de `_LEGIBLE_TEXT_TERMS` nunca vai ao modelo de
  texto** (`unreadable_text_pages`, em `process_pdf`). Por página, porque há PDF misto. Com ≥ 2
  pagáveis **legíveis** o split roda como sempre e cada cifrada entra **isolada no Vision, no FIM**
  (o `#N` é posicional), com `UNREADABLE_PAGE_NOTE`; com menos, o PDF inteiro vai ao Vision sem
  `doc_text`. Medido em 1.513 PDFs: disparou nos 5 cifrados e em nenhum outro.
- 🔴 **Valor que não está impresso no texto nem confere com o código de DV íntegro é relido no
  Vision** (`_amount_unanchored` / `_resolve_unanchored_amount`; 9 de 1.548 contas). Mesmo valor
  mantém o texto. A leitura visual só substitui o registro se `_vision_reading_anchored` aceitar:
  todos os valores ancorados no texto ou num código, 🔴 **nenhum zero** ("Desconto 0,00" ancoraria
  qualquer coisa) e 🔴 **código bancário de DV íntegro confirmado** por algum registro (senão uma
  dedução impressa venceria o código). No resto fica o registro com `UNANCHORED_WARNING_NOTE`. O
  substituto mantém o Beneficiário Final e o Nº do Documento impressos. API fora adia o e-mail.
- 🔴 **Substituto que o Vision devolveu SEM vencimento recebe o impresso sob "Vencimento"**
  (`_restore_printed_due_date`), ainda arbitrado pelo fator: senão a prorrogação virava a data do
  código, ou a presumida. Não vale com data lida pelo Vision, código de outro título, guia nem
  datas diferentes sob o rótulo; a data do modelo de texto não entra.
- **Não usar ausência de data como sinal:** a cifra da 3261 produzia duas datas acidentais.
- Testes: `tests/test_unreadable_text_layer.py`.

## Data visual com dia e mês trocados (conta 2941, 03/12/2026)

DAMSP impressa pelo navegador: vencimento 10/12 gravado como 12/10, e a linha de 48 devolvida com
50 dígitos, recusada sem nota nem releitura. A arrecadação não tem fator, então nada segurava a data.

- 🔴 **Guia de São Paulo (convênio 5701, segmento 1): a data está no código** (AAMMDD no início do
  campo livre). `febraban.damsp_due_date` exige linha de 48 com os 5 DVs, valor == `amount` e data a
  ≤ 730 dias. Vence a data lida e a impressa, no extrator (`apply_arrecadacao_deadline`) e na
  gravação (`_apply_damsp_due_date`). Regra observada no acervo (9 de 9 guias), não de manual.
- 🔴 **Sem fonte determinística, a data visual ambígua (dia ≤ 12) é relida à parte**
  (`_verify_ambiguous_due_date`, por registro com valor; com N pagáveis, pela releitura dos
  boletos). Só troca quando a releitura devolve EXATAMENTE dia e mês invertidos; outra divergência
  vira observação. Medido: 25 documentos, 23 iguais, 1 troca certa, 1 divergência, nenhuma troca
  falsa.
- 🔴 **NÃO pedir `DD/MM/AAAA` no `EXTRACTION_PROMPT`**: testado, corrige a data mas altera a leitura
  da linha digitável — 2 de 27 documentos perderam o código de barras (contas 2931 e 2751). Toda
  mudança no prompt principal exige comparação antigo × novo em documentos reais.
- **Datas do modelo passam por `_iso_date`**: ilegível nunca chega crua ao `due_date` (vira data
  presumida, com nota).
- **Linha com tamanho inválido (40–56 dígitos, visual) não some em silêncio:** arrecadação leva a
  marca de descarte e aciona a releitura dedicada do código; bancária só ganha nota. Arrecadação de
  47 (`8` + id_valor 6–9) não é mais convertida em boleto.
- **Documento fiscal sem código NEM instrumento pagável não paga a releitura da data**
  (`_due_date_needs_check`): NF-e, NFS-e e CT-e puras são puladas e a data delas nunca vira conta.
  Com código (combinada a boleto) **ou** `payment_method` boleto/pix (PIX copia e cola é
  classificado como boleto pelo prompt) a conferência continua — achado da revisão automática do PR.
- Testes: `tests/test_damsp_due_date.py`. O `conftest.py` neutraliza as duas releituras na suíte
  e oferece o relógio fixo `fixed_clock`.

## Código bancário perdido na leitura visual (conta 3022, 04/12/2026)

PDF escaneado com 6 boletos: em um, o modelo engoliu 3 dígitos da linha de 47; o resto passou por
código de 44, foi refutado, e a data 02/01 ficou gravada como 01/02. Sem o fator, nada a desfazia.

- 🔴 **A linha perdida é relida COMO IMPRESSA** (`_recover_bank_barcodes`, uma chamada por
  documento, só quando há código perdido ou data ambígua em lote). Adoção só com 47 dígitos, os
  **3 DVs de campo** + DV geral (`febraban.barcode_from_printed_line`), valor igual e
  correspondência única. Boleto de mesmo valor sem linha conferida veta, salvo com a **mesma** data
  (sem data legível também veta).
- 🔴 **Antes de adotar, sai tudo o que o código perdido ou a falta de data decidiram**
  (`_undo_discarded_barcode_due_date`, `_clear_presumed_due_date`): senão o fator errado ou o
  "hoje" passam por "data lida" e vencem o fator certo como prorrogação.
- Sem confirmação, conta que perdeu o código e tem data ambígua leva observação
  (`DUE_DATE_UNCONFIRMED_NOTE`). A troca de dia e mês nunca leva a data para antes da emissão.
- Medido em 13 anexos reais, sem gravar: 21 de 22 contas abertas sem código o recuperaram.
- Testes: `tests/test_bank_line_recovery.py`.

## Lembrete de vencimento — corrige a data PRESUMIDA (`apply_due_date_reminder`)

Fatura cujo e-mail não traz data nasce com vencimento = emissão **e** com a marca
`DUE_DATE_PRESUMED_NOTE` em `processing_notes` (a coluna "Observações" de `/consulta`). Um lembrete
posterior que **não gerou conta** ("vence em N dias na data de DD/MM/AAAA", "vence hoje/amanhã")
corrige o vencimento — decisão do usuário em 2026-09-14 (caso Leadster).

- 🔴 **Só conta com a marca PRESUMIDA é movida** — vencimento lido de rótulo, tabela ou código de
  barras nunca é sobrescrito por um aviso; e a conta de data lida que **já vence** na data anunciada
  absorve o lembrete (a data não muda), para ela não cair numa presumida vizinha. Se a conta que já
  vence ainda é **presumida**, o lembrete a CONFIRMA (troca a marca, mantém a data) — senão o
  lembrete da fatura seguinte a moveria. `_explicit_body_due_date` é a fonte única das fontes
  explícitas; parcela com data própria, `_apply_barcode_due_date` e a **dedup do anexo** (reemissão
  ou boleto que enriquece) **retiram** a marca — nesta, via `update_financial(..., nullable=...)`,
  porque a marca que era a única nota vira `None` e o filtro de `None` a descartaria.
- 🔴 **Fornecedor por `find_supplier_by_email` (consulta pura)**, nunca `resolve_supplier`, que cria
  cadastro pelo auto-insert.
- 🔴 **Candidato ÚNICO** na janela da emissão (+62 dias). Os lembretes reais **não trazem valor**:
  o valor só filtra quando aparece. Dois elegíveis ⇒ nada muda. 🔴 **Data já CONFIRMADA por
  lembrete nunca é movida** — só reconhece o lembrete repetido; senão o lembrete da fatura
  seguinte (ainda sem conta) moveria a anterior em aberto. O PATCH é condicionado ao
  `due_date` lido, com `return=representation`; lista acima do teto ⇒ não decide.
- ⚠️ Assunto com `lembrete` ou aviso COMBINADO é ignorado **antes** do download (decisão anterior)
  e não passa aqui.
- ⚠️ Entre a fatura e o 1º lembrete a conta tem vencimento = emissão, e o batch diário a marca
  `vencido` nesse intervalo.

## Deduplicação — 4 impressões, nesta ordem

Todas escopadas por `sk_supplier` (resolvido **antes** da dedup), nunca por texto de fornecedor.

1. **barcode**
2. **nosso número** — 🔴 com guarda de título (`_same_title`): o campo que o LLM extrai às vezes é
   o código agência/conta do cedente, igual em todos os boletos do fornecedor; `invoice_number`
   que é cópia do nosso número (contas anteriores a 2026-09-15) sai da comparação
   (`_own_document_number`)
3. nº do documento (≥6) + valor — 🔴 ignora número **sintético**; 🔴 nossos números reais e
   **diferentes** vetam (`_distinct_nosso_numero`) — parcelas de carnê repetem Nº e valor
4. **valor + vencimento** — 🔴 **não** exige `document_type` igual (o tipo varia entre os
   documentos que descrevem a mesma dívida)

🔴 **`invoice_number` de boleto é o "Nº do Documento" da ficha — nunca o Nosso Número** (este só
na falta do campo; tem coluna própria). O número impresso vence o modelo
(`apply_boleto_document_number`): lido da linha "Data do Documento | Nº do Documento | Espécie",
só quando todas as leituras concordam; no visual, só com 1 pagável. Contas antigas:
`scripts/reprocess_document_number.py`.

🔴 **A consulta de dedup RE-TENTA em falha de rede.** Um hiccup faria `find_financial_duplicate`
devolver "sem duplicata" e o pipeline **gravaria conta duplicada**. Resultado vazio não é erro.

**Reemissão** (vencimento mais recente) atualiza a conta existente. **Dedup que descarta tudo do
PDF ⇒ status `duplicidade`**, nunca `extraído` — é o que torna a perda auditável.

🔴 **Conta QUITADA (pago/baixado) nunca é reemitida** (`_dup_is_settled_earlier_debt`): casou
conta quitada e o documento vence DEPOIS, sem ser o mesmo barcode ⇒ dívida NOVA. 🔴 **A busca é
REFEITA, não abandonada:** o call site chama `find_financial_duplicate(payload, skip_settled=True)`,
que veta a quitada nas impressões **1b e 2** e SEGUE para a 3 — a conta da mesma dívida vinda do
CORPO (sem barcode, mesmo valor e vencimento) é enriquecida com o boleto. Parar na quitada fazia
nascer uma 2ª conta de outubro EM ABERTO ao lado dela (review max 2026-09-24). Só sem outra
candidata grava conta própria com nota (`SETTLED_DUP_NOTE`). ⚠️ **Só no caminho de ANEXO**
(`skip_settled` é opt-in): o caminho do CORPO (`try_extract_from_body`) segue tratando o casamento
com quitada como duplicata — sem ocorrência medida (21 casos, todos a mesma dívida). Caso de origem: AMIL, conta 417 (23/09/2026) — o "Nº do
Documento" é o CONTRATO (003071000), igual todo mês, e o valor é fixo; a impressão 2 casou o boleto
de outubro com a conta de julho (manual, sem nosso número, paga) e a reemissão a reescreveu — o
boleto novo nasceu pago. `cancelado` fica FORA (lembrete repetido de seguradora, medido no
`audit_log`). 🔴 **`status_id` em TODO select da dedup** — sem ele a guarda fica inerte.
🔴 **GUIA DE TRIBUTO: o fator nunca EMPURRA o vencimento para depois da data impressa**
(`barcode_due_date_supersedes(..., tax_guide=True)`, conjunto canônico
`febraban.TAX_GUIDE_TYPES`, consultado pelos DOIS call sites). O DAS do Simples traz linha
digitável em formato BANCÁRIO (não a arrecadação '8'), com DV e valor corretos e fator semanas
à frente do "Pagar até"; a regra "data lida anterior ao fator = campo vizinho" gravava o prazo
DEPOIS do legal (conta 1757: 29/09 → 22/10; conta 607). ⚠️ DAS **federal** com linha bancária é
hoje RETIDO (seção "Guia federal com boleto de banco") e não chega a virar conta; a regra de data
segue na política para as guias não federais. Guia lida cedo demais é paga antes;
tarde demais, paga com multa. `tests/test_tax_guide_due_date.py` trava a paridade dos conjuntos.
🔴 **O TIPO pode virar guia só DEPOIS do extrator** (acrônimo do ASSUNTO, em
`build_financial_payload`): o extrator, vendo 'boleto', já aplicou o fator. A gravação então
**relê a data impressa da nota "corrigido X → fator"** (`febraban.due_date_corrected_from`, no
mesmo módulo que a escreve) e a devolve se a MESMA política aceitar (`_restore_tax_guide_deadline`).
Sem a nota, nada muda — nunca se inventa data; presumido segue com o fator.

⚠️ Guarda por distância de vencimento foi REJEITADA: reemissões legítimas medidas chegam a 52 dias.
⚠️ Resíduo: conta manual EM ABERTO, sem nosso número, de outro mês, com mesmo Nº e valor ainda
seria movida — nenhuma prova de título distinto existe nesse par.

🔴 **Boleto casado por dedup TAMBÉM vincula o anexo à conta EXISTENTE** (`register_attachment` no
bloco de dedup, não só no de conta nova). O PDF já está no Storage desde o Passo 1; sem o vínculo,
a conta ficava sem nenhum comprovante — sem erro, sem status distinto (achado 2026-09-04,
fornecedor ALKO — contas 1238/1239/1240 sem PDF por dois dias).

## Resolução de fornecedor e empresa

**Ordem da RPC `resolve_supplier_id`:** CNPJ → CPF → nome normalizado → **e-mail exato** →
auto-insert.

- 🔴 **Identificador forte que não casou ⇒ fornecedor NOVO** (migration 109). Sem isso, o endereço
  de uma **plataforma** (`no-reply@sswsistemas.com.br`, compartilhado por dezenas de
  transportadoras) atribuía a conta ao primeiro fornecedor que casasse.
- 🔴 **FALHA da RPC NÃO cai no pagador** (`SupplierResolutionError`). `resolve_supplier` tem três
  desfechos: id · `None` **só** para a recusa "nenhum identificador valido" ou o Supabase
  indisponível · exceção para qualquer
  falha (4xx definitivo não re-tenta; rede/5xx re-tentam). Antes tudo virava `None`: o 22001 do
  auto-insert (nome > 60 caracteres — a migration 138 corta) lançava o boleto do sindicato sob a
  OTIMOTEX com o plano dela (contas 895/1396). Agora a conta vai a `/erros` com o motivo.
- 🔴 **A sondagem do pagador NÃO leva o `sender_email`** — a RPC anexa o e-mail recebido ao
  cadastro que resolveu, e o de terceiro passava a sequestrar contas pelo passo de e-mail (139).
- 🔴 **CPF de CHAVE PIX no corpo** ("Pix CPF", "CPF … (PIX)"): sem nome nem CNPJ, é a identidade
  (Liftec). Com nome rotulado, `_resolve_body_supplier_identity` o descarta e só
  `_confirmed_pix_key_cpf` (em `_finalize_supplier`) o devolve, quando ele está em **um único**
  cadastro **ativo** de nome compatível (`_supplier_names_match`). Falha de consulta ⇒ não confirma.
  O mesmo vetor da 139 por outra porta: o passo por nome da RPC chama `_enrich_supplier` e **grava**
  o CPF recebido — o do mecânico entrou assim na RDR e puxou ELG e TURBO DRIVE (151). Ao achar CPF
  de terceiro num cadastro, limpe-o por migration (153): o passo de CPF ignora `deleted_at`.
- 🔴 **Guia de tributo com CNPJ de uma PAGADORA:** o CNPJ (do CONTRIBUINTE) sai **sempre** —
  mantido, casaria a OTIMOTEX no passo de CNPJ da RPC, antes do nome. O **nome** sai só se for o
  contribuinte (`_is_contribuinte_name`: razão social exata · token de MARCA · repete o
  `payer_name` · similaridade ≥ `CONTRIBUINTE_NAME_SIMILARITY`); senão é **favorecido real e
  VENCE**. A GNRE imprime grafia própria ("CONFEC**ES**") que a guarda exata não pega (13 guias
  em apelidos, migration 140). Marca e similaridade são complementares; marca sai da `company`
  (palavra na razão social E no fantasia). **Só em guia:** num boleto o CNPJ da LE BLANC vale.
- 🔴 **Fora de guia, BENEFICIÁRIO = a própria pagadora ⇒ sk 1** (`_beneficiary_is_own_payer`,
  conta 933 / migration 141). Três condições cumulativas: CNPJ com a raiz do **sk 1** (não a da
  LE BLANC), nome reconhecido como a pagadora e **pagador TERCEIRO identificado por documento**. O
  pagador é o que separa do bloco do DESTINATÁRIO copiado no fornecedor (MOVVI, onde o pagador é a
  OTIMOTEX). Pagador ausente ⇒ a regra não dispara. **Não herda** o default do sk 1 (RH / Vale
  Alimentação, o plano errado de 895/1396): a conta nasce com o sentinela 0.
- 🔴 **O CNPJ da própria empresa pagadora nunca é o fornecedor** — comparação pela **raiz de 8
  dígitos** (filiais compartilham a raiz).
- 🔴 **A RAZÃO SOCIAL da própria pagadora também não** (`_is_own_company_name`, em
  `_finalize_supplier`) — vale para o nome extraído **e** para os derivados (âncora de sigla do
  assunto, remetente encaminhado, assunto sem âncora). Caso: "Empresa: Têxtil E Confecções
  Otimotex Ltda" no corpo da Leadster casava o sk 4 e impunha o plano ICMS-ST (contas 1020/1474,
  migration 136). **Só razão social, nunca fantasia** ("LEBIANCO" é fantasia da empresa 2 e
  fornecedor legítimo) e **igualdade exata normalizada** — "Confirmação de Títulos TEXTIL … LTDA"
  não é pego, de propósito.
- 🔴 **Só o sk 1 (OTIMOTEX) pode ter a razão social de uma pagadora** (a migration 137 limpou o
  404). A guarda acima não cobre o fallback 6 (`_resolve_supplier_by_payer`), que manda o nome da
  pagadora à RPC **de propósito**; com dois cadastros assim, o passo por nome (`LIMIT` sem
  `ORDER BY`) escolhe qualquer um.
- 🔴 **Tipo de documento ou forma de pagamento nunca vira fornecedor** — "GUIA GNRE" não pode
  criar o fornecedor "GNRE".
- **Fallback quando nada foi extraído:** assunto ancorado em sigla societária → remetente ORIGINAL
  do bloco encaminhado → pagador. A ordem importa: o assunto é sinal do próprio e-mail.
- 🔴 **Guia de imposto sem favorecido ⇒ `OTIMOTEX_SK_SUPPLIER` (1)** — o credor é o Fisco.

**Empresa pagadora (`sk_company`) — a ORDEM é a regra:**

1. menção a **LE BLANC** (`_LE_BLANC_RE`: "le blanc", "leblanc", "le_blanc", "le-blanc") em
   assunto/corpo/remetente/anexo (texto **e** nome do arquivo)/descrição/pagador/**fornecedor**, ou
   `payer_cnpj` com a raiz `20584679` → **4 LE BLANC** — **vence a ester** (decisão 2026-09-11)
2. remetente `ester@otimotex.com.br` (endereço **exato**) → **3 FARDOS** — vence o domínio e a
   menção a lebianco
3. referência a "lebianco" (assunto/corpo/anexo/remetente/domínio) → **2 LEBIANCO** — **vence o
   CNPJ**
4. nada disso → **1 TECIDOS** (default)

⚠️ **`OTIMOTEX_SK_SUPPLIER` (=1) ≠ `SK_COMPANY_DEFAULT` (=1)** — tabelas diferentes, mesmo valor.
Nunca find-replace nos dois (há teste travando).
🔴 **`supplier_name`/`supplier_cnpj` ficam FORA da varredura de lebianco** — a LEBIANCO pode ser o
FORNECEDOR, e aí quem paga é a OTIMOTEX.
🔴 **Assimetria deliberada: o fornecedor LE BLANC CLASSIFICA** (o usuário decidiu que toda menção
vale). O sinal é capturado por `_le_blanc_supplier_signal` **antes** de `_finalize_supplier`, que
remove as colunas de fornecedor — depois dele a fornecedora lida só pelo Vision some em silêncio.
🔴 **A fronteira à direita do regex não se remove** — sem ela "LEBLANCO" (OCR de LEBIANCO) casaria.
Lookaround, não `\b`: o `\b` trata `_` como letra e perderia `BOLETO_LEBLANC_.pdf`.
🔴 **"LE BIANCO" (com espaço) vale só no ASSUNTO** — no corpo aparece na assinatura do grupo.
⚠️ **"LE BLANC" vale em TODA fonte, inclusive o corpo** — se a assinatura do grupo passar a citá-la,
toda conta vira 4 (o mesmo modo de falha da conta 167). Testes: `tests/test_sk_company_le_blanc.py`.

## Boleto por link — o guard anti-SSRF não se remove

Conteúdo de remetente desconhecido controla a URL. `_is_safe_download_url` bloqueia scheme ≠
http(s), porta malformada e host que resolve para IP **interno**; `_SafeRedirectHandler`
**revalida cada redirect**; os PDFs são contidos em `PDF_INBOX` (`_is_within_inbox`).

- 🔴 **NÃO há allowlist de portas — e não reintroduzir.** Ela barrava o boleto das seguradoras
  (redirect para `mdi.li:7000`, host público). A proteção real é o teste de **IP interno**.
- 🔴 **`_PinnedHTTPSHandler` não pode referenciar `self._check_hostname`** — atributo removido no
  Python 3.12+; sob o 3.14 (produção) quebrava **todo** download HTTPS.
- 🔴 **Erro de código não se disfarça de "link inacessível"**: `_fetch_url` separa falha de **rede
  esperada** (`log.info`, silencioso) de erro **inesperado** (`log.exception` com traceback). Um
  `except Exception` mudo escondeu o bug do 3.14 por dias.
- **Links suspeitos são ignorados** (redirecionadores ofuscados, SafeLinks, Proofpoint).
- **SSW:** preferir o link de **FATURA** (`F`) e descartar os DACTE (`D`/`E`/`X`) — o 1º byte do
  `id` em hex→ASCII indica o tipo.
- 🔴 **Efí/Gerencianet:** o link é uma PÁGINA sem `<a href>` para o PDF (o botão monta a URL em
  JS). `_efi_pdf_url` espelha essa regra → `download.sejaefi.com.br/<id>.pdf`, com prioridade;
  falha da URL derivada é **`log.warning`** (sinal de que a plataforma mudou). O site
  institucional (`sejaefi.com.br`) nunca é candidato. Sem o handler, a conta caía no corpo sem
  boleto (contas 694, 766, 1685).
- 🔴 **Rótulo de campo nunca é fornecedor** (`_FIELD_LABEL_TERMS`, fonte única do regex do bloco
  "Dados do emissor" e de `_is_non_supplier_term`) — a tabela achatada "Nome / Telefone / …"
  gravava o cabeçalho "Nome" (sk 1319). E-mail de plataforma (SSW, Efí) vive em
  `_is_platform_email` no banco (109, 147): nova plataforma de cobrança entra ali.

## Robustez — o que já congelou ou perdeu dado

| Proteção | Sem ela |
|---|---|
| **IMAP com timeout** (`IMAP_TIMEOUT`, 120 s) | um `fetch` que estanca **congela o run síncrono para sempre** |
| **IMAP com retry/backoff** (connect+select+search como unidade) | falha transitória derruba o run inteiro |
| **IMAP fechado em `try/finally`** | exceção deixa a conexão aberta |
| **Claude API com timeout** (`CLAUDE_API_TIMEOUT`, 90 s) | o SDK usa ~10 min/request; um request travado congela o pipeline |
| **Extração IN-PROCESS** (`extract_to_csv`, sem subprocess) | `rc=0xC0000142` — 100% das extrações falhavam quando o spawn partia do Flask |
| **`_rfc822_from_fetch`** | `imaplib` intercala respostas e `data[0][1]` devolve um `int` → crash intermitente |
| **API fora ADIA, não PARA o lote** (`deferred`) | 29/09/2026, crédito esgotado: o `break` parou a fila no 1º financeiro e **7 h de e-mails** (inclusive os não-financeiros) sumiram de `/emails` |
| **Exit `EXIT_API_UNAVAILABLE` (3)** + Event Log 1002 no `run_reader.ps1`, com o **motivo LITERAL** (`summary["api_error"]`) na linha "Saindo com exit 3" | com exit 0 o Agendador mostrava sucesso durante toda a parada; e a recusa nem sempre é crédito — 529/500 são transitórios |
| **`erro_api` UMA vez por e-mail** (`has_error`) e **limpo ao concluir** (`delete_errors`) | 83 linhas idênticas em `/erros` num só dia, que sobreviveriam à recarga |
| **`media_type` da imagem pelos BYTES** (`_sniff_image_media_type`); conteúdo que não é PNG/JPEG/GIF/WebP é recusado localmente, sem chamar a API | 19/11/2026: a assinatura `a66c1adb.png` (nome **e** MIME diziam PNG) era **WebP**, e a API respondeu 400 |
| **Recusa de DOCUMENTO é lista fechada** (`_api_rejected_document`: 413, ou 400 que aponta o bloco enviado e não cita conta) — todo outro erro da API é indisponibilidade | o 400 da imagem era lido como "API fora"; o inverso também quebra: crédito esgotado chega como **400**, e tratá-lo como "documento ruim" gravaria falha em todo e-mail |
| **Classificação por CLASSE, sem substring** | o nome do arquivo salvo carrega remetente e assunto: `billing`/`quota`/`permission` num erro local ligava o breaker |
| **Sonda de saúde** (`api_health_probe`): com a API respondendo, só o e-mail que falhou é adiado — teto de 3 isolados por run | o e-mail venenoso voltava a cada 5 min, era o 1º na ordem de UID e adiava TODOS os financeiros: **dois dias de fila parada** |
| **Quarentena** após 6 falhas confirmadas por sonda saudável: leitura em modo tolerante (`tolerate_api_failure`), no máximo 1 por run | o e-mail ficaria preso para sempre — e o boleto ao lado do anexo ruim, sem conta |
| **Todo adiado deixa linha `erro_api`**, e a **janela `SINCE` nunca é menor que o pendente** (`_search_since`) | **14 e-mails** saíram do `--days 1` sem nunca serem registrados, e nada os mostrava |
| **Exit 3 sempre que há adiado**, inclusive o isolado | Agendador verde com e-mail financeiro parado |
| **Exceção ao tratar UM e-mail é isolada** (`_read_one` + `_on_uid_crash`): vira `falha` + `processamento_erro` e o laço segue | uma exceção num filtro matava o run naquele UID e **todo e-mail depois dele** ficava sem leitura, em todo run; cabeçalho que quebrava o parser era `[SKIP]` eterno |
| **Alerta ativo por e-mail** (`reader_alert.py`, `READER_ALERT_TO`) | exit 3 e Event Log a cada 5 min por dois dias, e ninguém viu |

🔴 **Com a API fora, o financeiro fica SEM linha em `email_control` de propósito** — é o que o faz
voltar no próximo run — **mas deixa uma linha `erro_api`** ("Adiado — …"), apagada quando ele
conclui. É ela que o mantém em `/erros` e DENTRO da janela: a tarefa pede `--days 1` e
`_search_since` amplia até a pendência mais antiga ainda não registrada (e até a última leitura,
se a máquina ficou parada), com piso de `MAX_LOOKBACK_DAYS` (15). Pendência mais antiga que o piso
é **descartada**, não limitada a ele — senão uma linha órfã prenderia a janela larga para sempre.
**Nível do log:** recuar só a margem de um dia (rotina até o primeiro e-mail do dia) sai como INFO
"Janela estendida"; o WARNING "Janela AMPLIADA" exige item anterior à janela pedida. ⚠️ Um dia
inteiro sem e-mail na caixa ainda gera o WARNING.
⚠️ Além do piso, só à mão: `read_emails.py --days N`. **Vale também para a última leitura:** com 15
dias ou mais sem nenhum e-mail registrado a marca-d'água é descartada, a janela volta ao `--days`
pedido e **nada no log avisa** (medido: 14 dias cobre tudo, 15 volta a "ontem"). Depois de uma
parada longa, confira com `check_inbox_coverage.py --days N`.

🔴 **A sonda decide entre "a API caiu" e "só este e-mail falha".** Ela espelha a requisição real
(mesmo modelo, mesma `temperature`, um bloco de imagem), sem retentativa. Saudável ⇒ o e-mail é
isolado e a falha é **contada** (`isolated_failures`, no `raw_payload` da própria linha `erro_api`).
Falha durante parada REAL não conta — é o que impede uma parada longa de mandar e-mail legítimo
para a quarentena. Sonda ausente (deploy parcial) ou quebrada = API fora, o lado seguro.

🔴 **A quarentena é decidida ANTES de processar** (`_quarantine_due`): reprocessar depois salvaria
e subiria os anexos duas vezes. Em modo tolerante a falha vira `extracao_falhou` **do anexo**, e um
CSV que só trouxe essa falha **não conta como extraído** — senão o e-mail sairia `extraído` com
zero contas. ⚠️ Parada só do Vision acima de ~30 min passa na sonda e manda e-mails legítimos ao
modo tolerante, um por run: ficam visíveis em `/erros` e voltam por `reprocess_message.py`.

🔴 **Alerta ativo (`reader_alert.py`, chamado por `_alert_stuck_emails` depois do logout).** Avisa
`READER_ALERT_TO` quando um e-mail adiado **neste run** está parado há ≥ 60 min (`logged_at` da
linha `erro_api`) e não houve aviso nas últimas 6 h. Sem a variável = desligado (protege o DEV;
`tests/conftest.py` a remove em todo teste). Adiado pela 1ª vez não avisa — `_mark_deferred` grava
`logged_at` de agora. `logged_at` ilegível conta como parado e `alerted_at` no futuro é descartado:
data estranha falha para o lado do aviso, nunca do silêncio.
🔴 **`alerted_at` e `isolated_failures` moram no MESMO `raw_payload`** e o PATCH substitui a coluna:
`_update_error_payload` é a única escrita ali (`bump_isolated_failures` e `stamp_alerted`). O
carimbo vai em **todas** as linhas citadas, e só depois de um envio aceito.
🔴 **O leitor ignora o próprio alerta** (`_header_ignore_reason`): marcador
`READER_ALERT_SUBJECT_MARKER` no assunto **e** remetente próprio (`IMAP_USER`/`SMTP_FROM_ADDR`) ou
interno, **antes** de `_message_forces_account` — o Reply-To do envio é a caixa lida e o corpo lista
assuntos de terceiros. Só o marcador não basta: externo esconderia um boleto escrevendo-o.
⚠️ O envio reusa `SmtpSession` da cobrança (`email_sender.py`, carregado por caminho, com
`signature=False`): mudar `send` afeta os dois pipelines. Run que morre no IMAP não alerta.
Provar que o canal funciona: `py -3 skills\email-reader\scripts\reader_alert.py --test` (um e-mail
de teste aos destinatários; não lê nem grava no banco).

🔴 **Uma exceção ao tratar um e-mail não derruba o run.** O parse do cabeçalho e os filtros vivem em
`_read_one`; o `try` do laço cobre só o fetch IMAP (transitório ⇒ `[SKIP]`). `_on_uid_crash` não
chama `decode_str` nem nada que possa ter acabado de quebrar, usa `no-id-<uid>` sem Message-ID e
nunca levanta. `BaseException` propaga (Ctrl+C) e o logout roda.

🔴 **Imagem sem dado financeiro** (`_is_empty_image_row`: `image_vision`, sem valor/código/CNPJ/CPF/
nosso número, tipo vazio ou `outro`, vencimento não lido, descrição vazia ou só de contato) **não
gera `sem_valor` quando outro anexo respondeu** — vira nota no e-mail. Sozinha, segue `sem_valor`.
`acc_index` anda igual: o sufixo `#N` é posicional. Banner que o modelo chama de `boleto` fica em
`/erros`, de propósito.

🔴 **Assunto de NF-e + anexo que casou conta por dedup ⇒ `duplicidade`.** No call site de
`process_message`, `pure_nfe` e `nonpayable` levam `and not attachment_account`. Não reordene
`status_for_result` para obter o mesmo efeito: moveria as duplicatas vindas do CORPO.

**Conferir se algum e-mail ficou para trás:** `py -3 scripts/check_inbox_coverage.py --days N`
(somente leitura; exit 1 lista o que está na caixa e não no controle). E-mail não lido não deixa
rastro no banco — só a comparação com a caixa o encontra. Testes: `test_poison_attachment.py`,
`test_poison_email_isolation.py`, `test_check_inbox_coverage.py`, `test_reader_alert.py`,
`test_run_reader_uid_crash.py`, `test_decorative_image.py`, `test_status_anexo_respondeu.py`.

🔴 **`faulthandler` só no `__main__`** — importado (Flask, pytest, scripts), o `crash_*.log` era
criado e nunca apagado (1.906 arquivos vazios escondendo o crash real).

🔴 **Resposta do modelo TRUNCADA nunca vira dado.** Boleto escaneado de 6-8 páginas vai numa única
leitura Vision e o modelo responde um **ARRAY**; cortado no teto, o JSON não parseava, virava
registro vazio e o e-mail era logado como `sem_valor` — a falha do EXTRATOR disfarçada de
"documento sem valor". Custou 3 e-mails, 21 boletos, **R$ 315.556,57**. Três correções, todas
necessárias: `VISION_MAX_TOKENS` (8000), `_response_text` recusa `stop_reason='max_tokens'`, e
`build_records` aceita ARRAY → N registros.

🔴 **N registros só no caminho VISUAL.** No `pdf_text` o pós-processamento é do documento inteiro e
daria a todos o barcode do primeiro; ali o array vira `_failure_record`, que cai no fallback
tier-2 (Vision) — o caminho que aceita array.

🔴 **JSON malformado do modelo é relido uma vez** (`_request_json`, fonte única do texto e do
Vision): o modelo às vezes emite `"...".replace(" ","")` no barcode (conta 2678). Truncagem e erro
de API não são relidos.

🔴 **NÃO HÁ CONTINGÊNCIA POR REGEX — não reintroduzir** (removida em 27/11/2026). Leitura de texto
que falha vira `_failure_record`; no PDF o tier 2 manda o arquivo ao Vision (aceita N pagáveis) e,
falhando também, sai `extracao_falhou` em `/erros`, reprocessável. Valor, vencimento, fornecedor e
CNPJ deduzidos do texto viravam conta "bem-sucedida" e errada: a via gravou **1 conta em 1.365** de
texto, justamente com R$ 1,00 no lugar de R$ 716,14.

🔴 **No `.docx` com pagável no texto, a imagem embutida NÃO é lida** — nem quando a leitura falha,
nem quando falta o valor. A figura de um Word pode ser outro documento, e as tentativas de
confirmar a identidade gravavam conta errada ou perdiam o 2º pagável. Falha ⇒ `extracao_falhou`;
sem valor ⇒ `sem_valor`, ambos visíveis.

🔴 **Registro único do Vision recebe o código IMPRESSO no texto** (`_adopt_text_barcode`, PDF) só
com DV não refutado **e** valor igual ao lido; divergência vai para a observação e nada muda. Código
próprio, não refutado e **diferente** também é mantido (pode ser outro boleto). Antes de assumir o
código, desfaz o vencimento que um código **descartado** tinha imposto e, no boleto bancário, a data
**presumida** — a mesma limpeza vale no caminho de texto quando o código é recuperado depois.

🔴 **Datas impressas nesse registro** (`_apply_text_due_to_vision`, só com o código igual ao do
texto): no boleto e na concessionária (segmentos 2–4) vale o "Vencimento" impresso, **salvo** datas
diferentes sob o rótulo ou data anterior ao fator confirmado pelo Vision (⚠️ vale inclusive a 1 dia
de distância: se o Vision leu o dia do fator adiantado e o texto imprime a véspera, fica o do fator,
com observação). Em **guia de tributo** o
rótulo só entra sem data lida; a data-limite do texto vence a do modelo, que **só entra com
contraprova** (vencimento lido ou impresso). **Toda troca pela data impressa vira nota.** O
**Beneficiário Final** também se aplica ao registro único do tier 2.

Na linha digitável quebrada vence o bloco de 14 dígitos cujo DV fecha (`_best_broken_line`).
Na arrecadação, a passada sobreposta (linha depois de número longo) só aceita com os **cinco DVs**
(`arrecadacao_line_is_consistent`) — afrouxar cria pagável falso em tabela.

🔴 **O anexo NUNCA sobrescreve o bucket** (`upload_attachment`, sem upsert). Nome ocupado por
outro conteúdo ⇒ nome com hash, **devolvido** pela função: todo call site usa o retorno
(`path = ctrl.upload_attachment(path)`; dublê de teste devolve caminho). `_publish_attachments`
roda antes de qualquer extração: nenhum nome em `saved_pdfs`/`attachment_names` aponta para objeto
de outro documento (com o Storage fora, o nome com hash fica sem publicação). Objeto idêntico
**reaproveitado** é reenviado sem upsert quando a conta é vinculada (a purga pode tê-lo apagado).

🔴 **Filtro PostgREST sobre coluna anulável: `neq`/`not.eq` EXCLUEM o NULL**, e um PATCH que casa
zero linhas responde sucesso. O conteúdo do CT-e (`update_fiscal_content`) ficou sem gravar de 12/08
a 30/11/2026 com o log dizendo "gravado". Hoje o filtro é `or=(content_source.is.null,…neq.…)` com
`return=representation`, e só conta o que voltou.

## Status final do e-mail (`status_for_result`)

🔴 **CONTA GRAVADA ⇒ STATUS QUE DECLARA CONTA.** Prioridade: conta do PDF (`extraído`) → **conta
do corpo (`recebido`)** → NF-e pura → não-pagável → CSV do PDF → **duplicidade** → anexo sem conta
(`pendente`) → notificação → `falha`.

Nenhum sinal que descreve o **ANEXO** (`pure_nfe`, `nonpayable`, `csv_generated`) pode ser
avaliado antes dos dois sinais de conta — nenhum deles refuta uma conta que existe no banco.
`body_created` subiu para o 2º lugar em 2026-08-17: estava abaixo de `nonpayable`, e um anexo NF
pulado mandava para `ignorado` e-mail cuja conta o CORPO havia gravado (**13 e-mails, ~R$ 80 mil**
escondidos atrás do card "Ignorados"; backfill = migration 130).

A guarda é o **invariante exaustivo** (2^8 combinações) em `InvarianteContaGravadaTest`, com
anti-vacuidade dupla, mais `ProcessMessageAnexoNaoPagavelComCorpoTest`, que **executa**
`process_message`.

⚠️ **Ao contar contas de um e-mail, casar `gmail_message_id` com `LIKE '<id>#%'`** — múltiplos
pagáveis recebem sufixo `#N`. E **nunca** `LIKE message_id || '%'`: Message-ID contém `_`, que é
curinga no LIKE (62 dos 1.462 têm).

## Filtro de assunto

🔴 **`run_reader` registra TODOS os e-mails** em `email_control` — a keyword decide **o que
extrair**, não o que registrar.

🔴 **E-mail que SEMPRE gera conta** (`_forces_account`, decisões do usuário, 2026-11-05): cita honorários
no assunto ou no corpo, de qualquer remetente e inclusive na cadeia, ou tem o Dr. Ricardo como remetente
ou em qualquer elo `De:`. Filtros de assunto, guardas do corpo, seguro, transporte e NF não o descartam;
ficam só as regras que não eliminam a dívida (fatura + boleto, extrato) e a imagem sem valor. `run_reader` baixa o corpo (PEEK)
só do e-mail que os filtros ignorariam; falha de IMAP não registra nada, e o e-mail volta no run seguinte.
Sem identificador: "p/ fornecedor X" por consulta pura (`find_honorarios_supplier_by_name`; com homônimos, decide o único com
histórico de honorários), senão sk 1 com nota. **Dead-man switch:** sem conta nem duplicata ⇒ `falha` em `/erros`, nunca `ignorado`
(e-mail 1720, R$ 450,00). Só o remetente de sistema (`is_ignored_sender`) ainda barra.

🔴 **Conversa da NOSSA cobrança não vira conta** (`own_collection_ignore_reason`). Cliente é ignorado
em `run_reader`, sem download; resposta interna só segue se citar honorários, também no texto do anexo.
Ignorada em `process_message`, o anexo **não é publicado**: `attachment_names` fica NULL e os nomes vão
para `notes` ("Anexos não publicados").
As contas 161, 166 e 182 são honorários confirmados, mas seus e-mails não citam a palavra: um reprocesso
os ignoraria (as contas ficam). O título `COBRANÇA LEBIANCO|OTIMOTEX TECIDO` exige prefixo de resposta,
porque fornecedor pode cobrar com "COBRANÇA OTIMOTEX". Empresa nova em `EMP_NO` entra em
`_OWN_COLLECTION_TITLE_RE`. Até lá, o corpo citando o modelo da cobrança ainda a pega.
⚠️ `decode_str` devolve espaços duplos quando só a palavra acentuada vem codificada: regex sobre
assunto decodificado precisa colapsar espaços.

🔴 **Pedido interno com anexo que só comprova: o corpo vence** (`_body_wins_over_attachments`, opt-in
`route_body_when_no_instrument`). Exige remetente interno, frase de pedido e valor rotulado no texto
**acima** da cadeia encaminhada, e nenhuma linha com barcode, código descartado, boleto, guia, tipo
fora de `outro/recibo/nfe/nfse` ou instrução PIX no anexo. `nosso_numero` não é sinal: a 2227 traz ali
o rastreio dos Correios. Os anexos se vinculam a partir dos **arquivos**, nunca das linhas.

🔴 **Cadeia de reembolso** (`_FIXED_CHAIN_SENDERS`): qualquer elo `De:` da cadeia casa, não só o mais
profundo; o sk vem de `find_supplier_by_email`, que nunca cria. Com `DUE_DATE_FIXED_KEY`,
`register_financial` lê a flag **antes** do strip e pula `_apply_barcode_due_date`; a dedup para antes
de valor + vencimento (senão processos de mesmo valor e dia se fundem: 2031/2032); a reemissão não move a
data quando o barcode é o mesmo ou está ausente. Classificação forçada e write-back de contato não se aplicam.

⚠️ O corpo chega a `_finalize_supplier` por **parâmetro `body_text`**: `email_body_excerpt` nunca é
povoado no caminho de anexo, e por isso o **fallback 3 (por NOME) está morto ali**. Não foi revivido de
propósito, porque ele desemboca no auto-insert.

- 🔴 **`match_keyword` casa acrônimo de tributo por PALAVRA INTEIRA** (`das`, `iss`, `gru`, `dae`)
  — substring pegaria "ca**das**tro", "em**iss**ão", "**gru**po".
- **Filtros FORTES** (antes do match): remetente de sistema, **confirmação de pagamento**
  (particípio no passado), `lembrete` e **aviso COMBINADO** (`subject_is_reminder`: reiteração
  ordinal "Primeiro/Último aviso", "Aviso final", ou "aviso de recebimento/baixa/liquidação/…").
  🔴 **"aviso" SOZINHO nunca descarta** — "Aviso de vencimento" e "Aviso de Atraso" já foram a
  ÚNICA fonte de contas pagas (PEGAMIL, CATAGUASES, HB 1792). Ordinal numérico só com marcador
  COLADO (`1º`, `2a.`): "Pedido 5 o aviso" é artigo. Ampliar o regex exige medir o histórico.
  🔴 A forma NEGADA inverte: "**não** recebemos o seu
  pagamento" é COBRANÇA.
- **Filtro FRACO** (`notification`) só produz `ignorado` quando não houve anexo/CSV/conta. 🔴
  `email_sem_conteudo_extraivel` exige **AUSÊNCIA de link** — com link, o download fracassou e
  isso continua sendo `falha`.

## Testes

```powershell
py -3 -m pytest tests/ -q          # a suíte inteira após mexer no pipeline
```

Arquivos-chave: `test_fatura_boleto.py`, `test_vision_multi_boleto.py`,
`test_barcode_self_refuted.py`, `test_ssrf_guard.py`, `test_status_for_result.py`,
`test_email_sem_pagavel.py`, `test_doc_type_domain_consistency.py`, `test_docx_*.py`.

🔴 **Guarda de wiring por TEXTO não cobre o call site EXECUTADO** — ela prova que a chamada
existe, não que funciona (não vê escopo, ordem de atribuição, exceção nem tipo). Acrescente
sempre um caso que **execute a função de topo** por caminho estrutural.

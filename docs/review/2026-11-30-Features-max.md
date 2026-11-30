# Code Review — Features (2026-11-30, pendências)

## Resumo
Alvo: pendências (`progress.md` § Pendências e § Produção)
Modo: max (passo de ataque + verificação adversarial)
Delta: o diff padrão estava vazio (working tree limpo, `Features` = `origin/main`). Revisado o que
entrou depois do último review: `1ac4754..HEAD` — 4 arquivos, +80/−19, nenhum novo.
Régua: CLAUDE.md (global, workspace e projeto), `docs/knowledge/`, skills do projeto
Gates: pytest 2483 passed · Vitest api-backend 620, shared 53, portal-next 2, frontend-vite 933/934
(1 falha em `AiChatWidget.test.tsx`, arquivo fora do delta; 21/21 em três reexecuções isoladas) ·
lint, typecheck e prune com exit 0 · paridade 34/34 na cópia do DEV · checks dos PRs #274 e #275
aprovados no CI · e2e não executado localmente (a regra do projeto veda) · vulture e ruff não
executados
Verificação adversarial: 7 contestações; 3 achados contestados: 2 confirmados, 1 enfraquecido,
0 refutados

O delta (documentação e uma guarda de teste) não tem defeito bloqueante nem recomendado. A
conferência das pendências no banco, somente leitura, encontrou **dois defeitos bloqueantes
anteriores ao delta**: guias DAS com sinais de falsificação aceitas pelo pipeline (uma em aberto) e
a captura automática de conteúdo de CT-e, que nunca gravou nada.

## Achados

### 🔴 Bloqueantes

- [skills/pdf-contas-pagar/scripts/febraban.py:728] `[verificado]` *(anterior ao delta)* Documento que se apresenta como DAS e traz apenas boleto de banco vira conta a pagar da "Receita Federal", sem bloqueio nem alerta.
  Falha:     e-mail de domínio desconhecido com PDF imitando o PGDAS e linha de banco comercial → conta `das` lançada e exibida como dívida → pagamento a terceiro. A conta **2769** (R$ 9.761,89, venc. 25/11, criada em 29/11) está **em aberto**. As contas **75** (R$ 13.763,98) e **83** (R$ 3.992,30) têm a mesma assinatura e constam como pagas.
  Evidência: 34 contas `das` na base, **0** com código de arrecadação; 31 canceladas, 2 pagas, 1 em aberto. O Número do Documento 07.20.26166.0493937-1 aparece em 9 contas, de 9 remetentes e com 6 valores. A conta bancária do campo livre da 2769 é a mesma de outras 4 contas canceladas, de remetentes distintos. A 75 soma R$ 13.813,98 na composição e imprime R$ 13.763,98. Os cadastros `supplier` 1120 e 1184 guardam e-mails desses remetentes. Nenhuma guarda no código (`is_boleto_barcode` não cruza com o tipo; `read_emails.py:3614-3627` não examina o banco do código).
  Correção:  decisão de negócio — marcar ou reter guia federal (`das`, `darf`, `gps`) cujo código é boleto de banco e não gravar o e-mail desse remetente no cadastro. `dam / duam` e custas com boleto bancário são legítimos e ficam fora.
  Regra:     CLAUDE.md global, integridade de dados; alertas oficiais da Receita Federal sobre guia falsa do Simples Nacional.
  Veredito:  CONFIRMADO (código: confirmado; dados: confirmado para 2769, assinatura confirmada em 75 e 83; domínio tributário: premissa sustentada, mas a conclusão é "suspeita forte de fraude, a confirmar no PGDAS-D/e-CAC")
  Ressalvas: não há DAS autêntico na base para comparar; o QR do PIX não foi decodificado; o status "pago" de 75 e 83 veio de mudança em lote (16/07, 120 contas) e não prova pagamento.

- [skills/email-reader/scripts/read_emails.py:1449] `[verificado]` *(anterior ao delta)* O filtro `content_source=not.eq.dacte_llm` exclui linha com `content_source` NULL, isto é, todo CT-e novo.
  Falha:     fatura agregada chega → parser lê os conhecimentos → o PATCH casa zero linhas → `return=minimal` responde sucesso → o log informa "conteudo de N CT-e gravado" e peso, rota, NF e frete ficam vazios. A tool `documentos_fiscais` com filtro por rota omite essas linhas.
  Evidência: 113 CT-e recebidos desde 12/08 do remetente de faturas, todos sem conteúdo; o parser lê 113/113 dos 24 PDFs do bucket; GET pela chave devolve 1 linha e com o filtro do leitor devolve 0. Por CNPJ do emitente: 114 CT-e em 25 PDFs (15/08 a 25/11). O filtro está no código desde `a9f42ab` (12/08). `tests/test_cte_content.py:208` só confere o texto da URL.
  Correção:  `or=(content_source.is.null,content_source.neq.dacte_llm)`, `return=representation` com `True` só quando voltar linha, teste que observe o efeito; copiar para produção e rodar `scripts/backfill_cte_content.py` (`--dry-run` antes).
  Regra:     CLAUDE.md § 2 (teste que promete garantia); § Pipeline ("extrator que erra para menos").
  Veredito:  CONFIRMADO (2 lentes confirmam; a de impacto sugere "recomendado": só a tool do chat consome as colunas e o backfill recupera o dado)

### 🟡 Recomendados
Nenhum

### 🔵 Opcionais
- [tests/test_doc_links.py:233] `[verificado, rebaixado]` A guarda de estado do git é parcial: aceita "PR #280 aberto", "nada foi commitado", "pendente de PR" e "aguarda merge", e recusa texto permanente como "✅ no `main` (PR #274) — rollout pendente". A falha é visível e se resolve reescrevendo a frase.

## Pendências (trabalho incompleto)

Conferidas em 2026-11-30 (banco em transação somente leitura):

| Item de `progress.md` | Situação encontrada | Classe |
|---|---|---|
| Captura automática de conteúdo de CT-e | **quebrada** (2º bloqueante), não apenas "não exercitada" | bloqueante |
| Registros fiscais 1449 e 1450 | objetos seguem ausentes; são os únicos 2 sem objeto | recomendada |
| Falha de leitura do texto pelo modelo | 0 ocorrências; aguarda caso real | opcional |
| `erro_api` / `pagavel_descartado` | só as 3 linhas órfãs de 16/07 / 0 | sem ação |
| Anexos vivos sem objeto no bucket | 0 | sem ação |
| AMIL (conta 417) | sem alteração desde a correção; novembro (2143) e dezembro (2732) com conta própria | pode encerrar |
| SIEG (boleto por link), adiado | gatilho ocorreu: contas 1812 e 2285 extraídas do PDF baixado por link | reavaliar |
| Lmed/mdnet | nenhum e-mail desde 01/10 | opcional |
| Regra ALURA | nenhuma fatura nova desde 23/11 | opcional |
| Vencimento presumido `docx_vision` (6 contas) | todas pagas ou canceladas | sem ação |
| Fallback 3 de fornecedor por nome | segue lendo `email_body_excerpt` (`read_emails.py:3776`) | opcional |
| TanStack Query em `Consulta`/`Emails` | não aplicado | opcional |
| Review de 24/11: marca-d'água sem log; frase "parada só do Vision" | inalteradas no código | opcional |
| Gatilhos da Onda 9 | última medição 01/11; próxima prevista para 01/12 | sem ação |
| LE BLANC no chat; PRs #274 e #275 | no `main`; checks aprovados; nenhum PR aberto | sem ação |

## Drift código × documentação
- `progress.md` (invoice_number) diz que a consulta deve dar 0; devolve 1: conta 1540 ("3169 A"), sem `extraction_source`, não é saída do parser — decisão pendente do usuário.
- `progress.md` (barcodes) diz que nenhuma conta tem DV refutado; o oráculo da migration 146 devolve 3: 1968 é arrecadação iniciada em 8 (falso positivo do oráculo) e 2364 e 2472 são DAS suspeitas, já canceladas.
- `progress.md` § Produção descreve a captura de CT-e como não exercitada; ela não funciona.
- Skill `pipeline-extracao` (l.245-249), `febraban.py:566-568` e `tests/test_tax_guide_due_date.py:27-39` tratam como legítimo o DAS com linha de banco (conta 1757, cancelada), premissa que o 1º bloqueante contesta.

## Não coberto
- Pendências sem reconferência: população de DANFEs (Onda 5), 8 guias JUCE, 9 contas com vencimento divergente (migration 146), RBAC, autofill no upload, CABERNET, os três testes do review de 24/11, a execução de 75 s e os sinais do lote de 29-30/09.
- Boletos falsos de outras naturezas (não tributários) não foram procurados.
- Produção, logs do leitor em produção, extrato bancário, portal da Receita, IMAP e Claude API não foram acessados.
- Paridade conferida só no DEV.

## Correções aplicadas

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| B1 | DAS suspeita aceita pelo pipeline | ⏸️ adiado | fora do delta e muda regra de negócio; cancelar a conta e limpar o cadastro são escritas em dado de produção |
| B2 | Filtro impede gravar conteúdo de CT-e | ⏸️ adiado | fora do delta; exige cópia para produção e backfill no banco compartilhado |

Gates após a correção: não se aplica (nenhum arquivo de código alterado)
Baseline (Passo 3): pytest 2483 · Vitest 1608 passed, 1 falha intermitente · lint/typecheck/prune exit 0
Re-review do diff da correção: não se aplica.

Não corrigido por decisão sua: os dois bloqueantes, o drift, o opcional e as pendências.
Nada foi commitado; nenhum dado foi alterado. Único arquivo novo: este relatório.

## Correções aplicadas — 2ª etapa (autorizada no mesmo dia)

Autorizadas as duas correções de código; para B1, a escolha foi **reter**.

| # | Achado | Desfecho | Observação |
|---|---|---|---|
| B1 | DAS suspeita aceita pelo pipeline | ✅ corrigido no código | `febraban.is_bank_slip_on_federal_guide` (DAS, DARF, GPS com boleto de banco). Sem conta, sem resolução de fornecedor, sem corpo/ALURA/lembrete, linha `guia_suspeita` em `/erros`, e-mail em `falha` |
| B2 | Filtro impede gravar conteúdo de CT-e | ✅ corrigido no código | filtro aceita NULL; sucesso só com linha atualizada; aviso quando sobra conhecimento sem gravar |

Revisão independente do diff da correção: 4 defeitos reproduzidos com dublês, todos corrigidos
(sem contestação separada).

| # | Defeito na 1ª versão da correção | Correção |
|---|---|---|
| C1 | Na leitura visual o extrator apagava o código por DV antes de o leitor julgá-lo | guia federal com boleto de banco conserva o código; releitura de e-mail já retido não cria conta sem código |
| C2 | Boleto de honorários no corpo, com o tributo no assunto, era retido | corpo que cita honorários ou mensalidade não é retido |
| C3 | `retry_extraction.py` e `reprocess_link_emails.py` marcavam `extraído` sem conta | e-mail retido fica em `falha` |
| C4 | O dry-run de corpo resolvia o fornecedor quando o código vinha em linha de parcela | função única para o modo real e o dry-run |

Gates após a correção: pytest 2512 (+29) · Vitest frontend-vite 935 (+1), api-backend 620, shared 53,
portal-next 2 · lint, typecheck e prune com exit 0 · ruff (F) sem achado · manifesto regravado,
paridade 34/34 no DEV
Mutantes (cópia isolada): 20 vermelhos, 0 sobreviventes.
Medição somente leitura: a regra marca 33 das 2.594 contas, todas `das` (30 canceladas, 2 pagas,
a 2769 em aberto). `backfill_cte_content.py --dry-run`: 37 faturas, 171 conhecimentos seriam
gravados, 1 download falhou (objeto ausente já registrado), nada gravado.

Limites conhecidos da regra:
- guia que o extrator classifique como `boleto` não é retida;
- no visual, guia classificada como `tributo` cujo código falhe no DV perde o código antes da regra;
- no corpo, um golpe que cite "honorários" ou "mensalidade" não é retido.

Pendente de você: copiar para produção, juntos, `read_emails.py`, `febraban.py`, `extract_pdf.py` e
`deploy-manifest.json`; rodar o backfill; tratar a conta 2769, conferir 75 e 83 e limpar os e-mails
dos cadastros 1120 e 1184; atualizar documentação (skill, `docs/knowledge`, `progress.md`).
Nada foi commitado; nenhum dado foi alterado.

## Desfechos posteriores (mesmo dia)

- Deploy feito pelo Ricardo: paridade 34/34 e hashes dos 3 arquivos conferidos na produção.
- Backfill dos CT-e executado: 171 gravações; 113/113 das faturas desde 12/08 com conteúdo; os 57
  anteriores idênticos.
- Migration 157 aplicada: 9 vínculos de e-mail removidos dos cadastros 1120, 1184 e 1231.
- Conta 2769: cancelada (conferido no banco).
- Decisão do Ricardo: conta com status Pago é válida. Assim, 75, 83 e 233 deixam de ser pendência e
  não há retenção para concessionárias (as 2 contas de telefone pagas com boleto de banco são
  legítimas por esse critério). Os endereços removidos seguem removidos.
- Ressalva registrada: o status Pago das três veio de alteração em lote de 16/07; o critério é do
  usuário, não uma verificação de extrato.
- Revisor automático do PR: 2 falhas na retenção (fatura descartada quando só o assunto identifica
  a guia; dry-run de corpo sem o assunto), reproduzidas e corrigidas com 2 testes que falhavam antes;
  pytest 2514. `read_emails.py` precisa de nova cópia para produção.
- Busca por ID em `/consulta` (`#75, #83`) implementada a pedido; frontend com 943 testes, lint,
  typecheck e prune sem falha; 4 mutantes detectados; sem teste em navegador.
- 11ª cópia feita pelo Ricardo: paridade 34/34 e hashes de `read_emails.py` e do manifesto
  conferidos. A pendência de cópia acima está cumprida. Frontend conferido no site em produção.

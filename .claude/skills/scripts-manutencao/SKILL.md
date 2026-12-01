---
name: scripts-manutencao
description: >-
  Operar os scripts de manutenção do pipeline de contas a pagar (projeto `pagamentos`): leitura
  de e-mails sob demanda, reprocessadores (link, corpo, ignorados, CT-e, beneficiário final,
  Message-ID isolado), backfills (documento fiscal, contatos do fornecedor, corpo-placeholder),
  purga de anexos órfãos e varredura histórica da caixa postal. Diz QUAL script usar para cada
  sintoma, em que ORDEM rodar, quais são destrutivos e o que cada `--dry-run` prova de fato.
  Acione SEMPRE que o usuário disser "reprocessar", "reprocessa esse e-mail", "rodar o backfill",
  "purgar anexos órfãos", "limpar o bucket", "varredura histórica", "conta não foi extraída",
  "e-mail ficou em falha", "recuperar boleto", ou citar um script de `scripts/` — mesmo sem dizer
  "skill".
---

# Scripts de manutenção do pipeline

Todos rodam **no DEV** (`py -3`, a partir da raiz do repositório) contra a **Supabase compartilhada
dev+prod**. Ficam em `scripts/`, **fora dos `DEPLOY_GLOBS`** — não entram no manifesto e nunca são
copiados para produção.

🔴 **Escrevem no banco real.** Todo script destrutivo ou de escrita em massa tem `--dry-run`:
**rode-o primeiro, sempre**, e leia o relatório antes de aplicar. Onde o `--dry-run` não prova a
mesma coisa que a execução, está avisado abaixo.

## Qual script para qual sintoma

| Sintoma | Script |
|---|---|
| Suspeita de e-mail que **nunca foi lido** (não aparece em `/emails`) | `check_inbox_coverage.py --days N` — **somente leitura**; exit 1 lista o que está na caixa e não no controle |
| E-mail novo não foi lido | `read_emails.py --days 7` (ou `--all --mark-seen`) |
| `status=pendente` (anexo salvo, PDF não extraído) | `retry_extraction.py` |
| `status=falha` e o boleto está **atrás de link** | `reprocess_link_emails.py` |
| `status=falha` e a conta está **no corpo** do e-mail | `reprocess_body_emails.py` |
| Um e-mail específico, inclusive **imagem inline** (recibo colado) | `reprocess_message.py --message-id "<…>"` |
| Ampliou keyword/regra e há `ignorado` que agora casa | `reprocess_ignored_emails.py` |
| Boleto securitizado com fornecedor errado (cedente em vez do beneficiário final) | `reprocess_beneficiario_final.py` |
| "Nº Documento" do boleto mostra o **nosso número** (contas anteriores a 2026-09-15) | `reprocess_document_number.py` |
| Corpo gravado é só o aviso "conteúdo em HTML" | `backfill_placeholder_bodies.py` |
| Contato do fornecedor (telefone/WhatsApp/PIX) vazio | `backfill_supplier_contacts.py` |
| Chave fiscal dos PDFs que já estão no bucket | `backfill_fiscal_documents.py` |
| CT-e sem rota/peso/frete (conteúdo do transporte, Onda 5) | `backfill_cte_content.py` |
| Bucket acumulando objeto que nenhuma linha referencia | `purge_orphan_attachments.py` |

🔴 **Reprocessar nunca apaga erro que não refez** (`reprocess_message.py` e
`retry_extraction.py --from-errors`, regra comum em `scripts/error_log_guard.py`):

- erro de **anexo** sai quando o anexo foi relido, o que se prova pelo **conteúdo igual à cópia do
  Storage** — o nome não vale (um link que falha faz o seguinte herdar o `..._link.pdf`);
- erro do **e-mail** (sem arquivo) e o `erro_api` saem só com **todos** os anexos relidos e o e-mail
  resolvido (`reprocess_message`: status `extraído`/`recebido`/`duplicidade`/`ignorado`;
  `retry`: um anexo respondeu pelo pagável, inclusive por duplicata);
- nada sai com status `falha` ou se a gravação de um erro novo falhar.

🔴 **E-mail com guia federal retida segue `falha`** (`held_suspect_guide`): `retry_extraction.py` e
`reprocess_link_emails.py` não o marcam `extraído`, e `reprocess_body_emails.py` não extrai conta do
corpo (nem resolve fornecedor no `--dry-run`). Guia legítima retida se lança manualmente.

⚠️ Erro que sobra é esperado quando a releitura não se prova (portal que gera bytes diferentes a
cada download, anexo sem cópia no Storage): o `reprocess_message` lista os ids preservados. No
`retry`, e-mail com anexo vindo de **link** nunca perde o erro do e-mail nem o `erro_api` (link que
falhou não consta em `attachment_names`).

🔴 **`retry_extraction.py` (os dois modos) pula o e-mail inteiro** quando não há linha em
`email_control`, quando falta no disco algum anexo registrado, ou quando um arquivo local difere do
Storage ou não pode ser conferido — o sufixo `#N` é posicional. Caminho nesses casos:
`reprocess_message.py`, que baixa de novo do IMAP. Objeto **ausente** do bucket não bloqueia.
O `--dry-run` também consulta o Storage.

`reprocess_message.py`: **exit 3** = conferir contas; **exit 1** = o `process_message` terminou sem
status (exceção no log) e o `email_control` não foi alterado.

**O detalhe de cada um vive na própria docstring do script** (`py -3 scripts/<nome>.py --help`, ou
abra o arquivo) — elas são longas e mantidas junto do código, então não divergem. O que segue aqui
é só o que **não** cabe numa docstring: ordem entre scripts e riscos de operação.

⚠️ **`reprocess_classification_overrides.py` altera contas existentes por UPDATE**, então a trigger da
classificação pelo valor (158/159, `BEFORE INSERT`) não o intercepta: uma conta do sk 1204 cujo
assunto ou tipo case regra de tributo ou transporte seria reclassificada. Confira no `--dry-run`: cada
linha de conta mostra o `sk`. O script **pula a cadeia de reembolso** (sk 1262) e só grava o cadastro
de um fornecedor quando a conta **mais recente não cancelada** dele que casa uma regra muda.
Fornecedor de funcionário é relatado à parte (a 070 não guarda classificação). Falha ao ler ou gravar o
cadastro retém as contas dele e sai com exit 1 (reexecute, inclusive se falhar no `--dry-run`).

🔴 **As contas 1624, 1627, 1633, 1669, 1713, 1714, 1758 e 1855 são excluídas pelo próprio script**
(`_HELD_ACCOUNT_IDS`; DAR/DARE do sk 1354; decisão do usuário em 2026-11-30: não reclassificar).
Estavam no plano 34 (ICMS a Recolher), e a regra proporia o 49 (Taxas Estaduais a Recolher) para as
seis primeiras, sem assunto, e o 11 (ICMS Importação a Recolher) para a 1758 e a 1855. A saída lista
as excluídas que a regra mudaria; elas não definem o cadastro do fornecedor. Retirar um id da lista
exige confirmação contábil. ⚠️ A exclusão é por **id**: após limpeza com `RESTART IDENTITY`, esvazie a
lista. Fora dela não há filtro: a execução altera tudo o que o `--dry-run` listar.

## Ordem importa

**Chave fiscal antes do conteúdo do CT-e.** `backfill_cte_content.py` só faz **UPDATE**: ele
preenche rota/peso/frete em linha que já existe em `fiscal_document`. Rodá-lo antes do
`backfill_fiscal_documents.py` não dá erro — simplesmente não encontra o que atualizar e reporta
`chave sem registro`, o que se lê como "não havia dado" em vez de "faltou o passo anterior".
Ele é idempotente, rebaixa todos os PDFs fiscais (leva minutos) e **precisa do `.venv`** ou de um
ambiente com `pdfplumber`. Rode quando houver CT-e de fatura com `content_source` nulo:
`SELECT count(*) FROM fiscal_document WHERE content_source IS NULL AND sender_email = 'webmail@braspress.com' AND received_at > '2026-08-12'`.

🔴 **Reprocessar e-mail que JÁ TEM contas remaneja os ids.** O sufixo `#N` do `gmail_message_id` é
**posicional** (ordem dos anexos) e `register_financial` faz **UPSERT** por essa chave: se a
leitura anterior gravou MENOS contas que anexos, as posições andam e o mesmo id passa a descrever
OUTRO documento. O que está preso ao **id** viaja junto — a **curadoria manual**
(`has_bank_slip`/`has_invoice`) e o **anexo já vinculado**. Medido em 22/09/2026 ao recuperar as 6
parcelas da NF 1724: 5 contas ficaram com o anexo do documento anterior e 4 marcas de boleto
conferido foram parar em contas erradas.

O script confere isso ao final e **relata** (sai com **exit 3**); ele não conserta, de propósito —
a quem pertence cada marca é decisão do operador. **A correção é por DOCUMENTO
(`invoice_number`), nunca por id**: precedente completo, com sondas, na migration
`144_rainha_maria_reconciliacao_reprocesso.sql`. Antes de reprocessar, guarde o estado atual
(`id, invoice_number, source_file, has_bank_slip`) — é ele que permite remapear depois.

**Link antes de corpo.** `reprocess_link_emails.py` e `reprocess_body_emails.py` varrem a mesma
fila (`status='falha'`) e são complementares: rode o de **link** primeiro (o boleto real, com linha
digitável) e só depois o de **corpo** — senão o corpo cria a conta sem barcode e o boleto vira
duplicata.

🔴 **Antes de qualquer reprocessador, confira que a fila `falha` é fila de verdade.** Se um bug
recente marcou `falha` em e-mails que **já têm conta gravada**, o reprocessador tentará extrair de
novo. Meça primeiro:

```sql
SELECT e.id, e.status,
       (SELECT count(*) FROM financial_account_control f WHERE f.gmail_message_id = e.message_id) AS contas
  FROM email_control e WHERE e.status = 'falha';
```

Linha com `contas > 0` é status errado, não trabalho pendente — corrija o status antes de rodar.

## Os destrutivos

### `purge_orphan_attachments.py` — apaga do bucket, IRREVERSÍVEL

Remove objetos que **nenhuma** linha referencia. O backup diário (skill `backup-supabase`) cobre o
bucket, mas não conte com isso: **`--dry-run` sempre**.

🔴 **Ele decide também pelo CONTEÚDO**, não só por `storage_key`: baixa cada candidato e preserva o
que carrega chave fiscal válida. É o que impede apagar um DACTE legítimo cuja chave já foi
registrada por outro objeto (`access_key` é UNIQUE, então só o primeiro consta em
`fiscal_document`). Falha ao baixar ou ao ler ⇒ **PRESERVA** — a função autoriza remoção
irreversível; na dúvida, não autoriza. Essa inspeção roda **também no `--dry-run`**, senão o
relatório prometeria apagar o que a execução preservaria.

Preserva ainda: e-mail em `pendente`/`falha`, objeto citado em `email_processing_errors` e as três
fontes de "referenciado" (`financial_account_attachment.storage_key`,
`financial_account_control.source_file`, `fiscal_document.storage_key`). Tudo isso é **reconferido
antes e DEPOIS de cada lote apagado** (a inspeção leva minutos); o que ganhar referência durante o
DELETE volta ao bucket a partir da cópia em memória, sem upsert. Objeto que não baixa é preservado.
Qualquer falha na 2ª leitura (inclusive resposta truncada) ou DELETE sem resposta restauram o lote; o que não voltar fica em
`logs/purge_restore_<data>_<hora>/` e o run sai com 1. Processo morto entre o DELETE e a 2ª leitura:
resta o backup diário.

🔴 **Objeto escrito há menos de 24 h nunca é apagado** (`MIN_AGE_HOURS`, pelo `updated_at` do
Storage). O reader publica o anexo no Passo 1, **antes** de gravar a conta, e roda a cada 5 min em
produção: o anexo de um run em andamento ainda não tem linha e é indistinguível de um órfão —
apagá-lo deixaria a conta que nasce segundos depois sem o PDF, em silêncio. Data ausente, ilegível
ou no futuro também preserva. O que ficar de fora cai na purga seguinte.

🔴 **A execução real grava a lista completa em `logs/purge_orphans_<data>_<hora>.txt` antes do
primeiro DELETE** — e sem conseguir gravar, não apaga. É a única memória do que saiu.

⚠️ **Demora:** a inspeção de conteúdo baixa cada candidato; com ~1.300 órfãos passa de 10 minutos,
no `--dry-run` e na execução real. Rode em segundo plano, com a saída num arquivo.

### `reprocess_cte_accounts.py` — faz **hard delete** de contas

Alinha dados já gravados à regra de CT-e/transporte: re-rotula boletos de transporte e **exclui**
CT-e fiscais que não são boleto. Rodado uma vez (2026-07-02). Só use de novo se a regra mudar, e
com `--dry-run` antes.

### `varredura_historica.py` — passada única sobre a INBOX

Estritamente **aditiva**: nunca grava conta, nunca marca `\Seen` (caixa em EXAMINE + `BODY.PEEK`),
só preenche `body_full` quando NULO (filtro na URL, atômico) e nunca sobrescreve objeto do bucket.
Nome ocupado só é reaproveitado com os **mesmos bytes** (baixa o objeto quando o tamanho bate).
Os quatro invariantes estão travados por teste com mutante.

⚠️ **`data/pdfs_inbox` é território proibido para ele** — `retry_extraction.py` resolve PDFs **pelo
nome** lá dentro a partir do banco, então um arquivo com nome colidente viraria conta pela porta
dos fundos. Ele usa `tempfile`; upload que falha vai para a quarentena `data/varredura_pdfs/`.

**Ordem operacional:** `--dry-run` → `--dry-run --deep` → `--limit 50` real (conferindo
`count(*)`/`max(id)` de `financial_account_control` antes e depois) → passada completa →
reexecutar para provar idempotência.

> A Onda 4 já foi executada e **está fechada**. A lição que ficou: a INBOX guarda ~3 meses, então
> ~77% do acervo já não estava lá — quando um plano se justifica por *"a fonte é volátil, corra"*,
> o primeiro passo é **MEDIR a fonte**, não escrever o coletor.

## `--fix-provenance` não é varredura (não confundir)

`backfill_fiscal_documents.py --fix-provenance` **não baixa PDF nenhum**: só preenche
`gmail_message_id`/`sender_email`/`subject`/`received_at` das linhas gravadas sem eles. Existe
porque **reexecutar o backfill não conserta esse caso** — o INSERT usa `ignore-duplicates`, que
ignora em vez de atualizar. É conservador: só toca linha com `sender_email IS NULL` e nunca os
campos de identidade (`access_key`/`model`/`emitter_cnpj`/`storage_key`).

## Ao escrever um script novo

🔴 **Use `scripts/supabase_rest.py`** — não copie o `_rest` de ninguém. Ele existe porque duas
cópias divergiram e a divergência custou caro: o `_rest` sem paginação truncava em 1.000 linhas com
**HTTP 200**, sem exceção e sem sinal, e 40% dos documentos fiscais nasceram sem proveniência.

**Consulta REST cujo resultado vira dado gravado — ou decide apagar — precisa paginar.**

`storage_upload` nasce com `upsert=False` (modo seguro) e devolve `"ja_existe"` no HTTP 409 como
estado, não como erro. `rest_write` devolve `(ok, motivo)` e **nunca levanta**, para uma falha não
derrubar os itens seguintes do laço.

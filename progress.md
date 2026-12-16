# progress.md — estado atual do `pagamentos`

> **Verdade com prazo de validade.** Este é o único arquivo do projeto cujo conteúdo se espera
> que esteja errado no mês seguinte. Invariante (o que não pode quebrar) vive no `CLAUDE.md`;
> o porquê e as medições vivem em `docs/`; procedimento vive nas skills de `.claude/skills/`.
>
> 🔴 **Contador que o comando responde melhor NÃO se escreve aqui.** Antes de anotar um número,
> pergunte se existe comando que o produz — se existir, anote o comando, não o número.
>
> 🔴 **Estado do git também não se escreve aqui** (commit, PR, merge, CI): este arquivo viaja
> no próprio commit, então a frase nasce certa e fica falsa no merge. Escreva o que **valerá no
> `main`** e deixe o resto para os comandos abaixo. Guarda: `tests/test_doc_links.py`.
>
> **Atualizado em:** 2026-12-01

---

## Como derivar o estado (preferir sempre ao número escrito)

| Pergunta | Comando |
|---|---|
| Qual a última migration aplicada? | `ls supabase/migrations \| tail -1` |
| Qual o número da próxima? | a última + 1 — **nunca reserve número com antecedência** (lição da Onda 5: 109/110/111 foram reservados e consumidos por outro trabalho) |
| Quantos arquivos no manifesto de deploy? | `py -3 -c "import json;print(len(json.load(open('scheduler/deploy-manifest.json'))['files']))"` (os arquivos ficam na chave `files`; o `.length` do JSON inteiro devolve `undefined`) |
| Produção está em paridade? | `py -3 scheduler\check_deploy_parity.py` **na máquina de produção** (exit 1 em divergência) |
| O que ainda não está no `main`? | `git status --short` · `git log origin/main..HEAD --oneline` |
| Há PR aberto, e os checks passaram? | `gh pr list` · `gh pr checks <n>` |
| Qual o total da suíte? | `npm test` (Node) · `py -3 -m pytest tests/ -q` (Python) — medir com `--maxWorkers=1` no `frontend-vite` |

---

## Roadmap de enriquecimento de dados — 9 ondas

Plano e invariantes de cada onda: [docs/roadmap-enriquecimento-dados.md](docs/roadmap-enriquecimento-dados.md).
**Execução é uma onda por vez**, cumprindo o protocolo de 5 passos da §3 do plano.

| # | Onda | Status |
|---|---|---|
| 1 | 9 colunas na `vw_payables` · `demonstrativo_despesas` · rate limit | ✅ concluída |
| 2 | `body_full` + `body_search` + `buscar_emails` | ✅ concluída · deploy aplicado |
| 3 | `fiscal_document` pela chave de acesso · `documentos_fiscais` | ✅ concluída · deploy aplicado |
| 4 | varredura histórica da caixa postal | ✅ concluída (sem migration, sem deploy) |
| 5 | conteúdo do CT-e | ⚠️ **PARCIAL — só o item 5.3.** 5.1/5.2 (itens de NF-e) **suspensos** por falta de população |
| 6 | `dim_date` · colunas derivadas · recorrência/parcelamento | ✅ concluída |
| 7 | trilha de auditoria (`audit_log`) · 2 tools | ✅ concluída · validada em produção |
| 8 | gate de acesso ao chat por grupo · prova do recorte de RLS | ✅ concluída |
| 9 | onda **condicional** — 7 gatilhos medidos, 1 ocorreu | ⚠️ **1 de 7 itens** (pontualidade) |

**Próxima:** retomar a Onda 5 depende de o acervo de DANFEs crescer — ver "Pendências".

---

## Produção (pipeline Python)

Procedimento completo na skill **`deploy-producao`**. Histórico de cada deploy:
[docs/deploy/historico-deploys.md](docs/deploy/historico-deploys.md).

| Item | Estado |
|---|---|
| Último deploy | **2026-12-16** (3º) — `extract_pdf.py` + `deploy-manifest.json` (vencimento impresso mantido na releitura do valor). Detalhe em [docs/deploy/historico-deploys.md](docs/deploy/historico-deploys.md) |
| Paridade verificada | ✅ **em produção** (2026-12-16, 3ª cópia): **34/34**, com o SHA-256 de `extract_pdf.py` do DEV · ⏳ retenção de guia suspeita e gravação de CT-e pelo leitor sem caso real desde as cópias · ⏳ nome ocupado e objeto reaproveitado sem uso em produção |
| Tarefas agendadas | 5 ativas — Email Reader (5 min) · Cobrança (10:00) · Backup (02:00) · Baixa (08:00) · Gatilhos Roadmap (dia 1, 07:00) |
| Banco Firebird (cobrança) | **`SHE-ERP.fdb`** desde 2026-12-01 (substitui `OTIMOTEX.FDB`); `.env` de produção atualizado pelo usuário · ✅ **1ª execução em produção conferida** (2026-12-01): exit 0, 73 títulos, 25 enviados, 41 pulados, 7 sem e-mail, 0 erro operacional |

⏳ **Fila do Email Reader parada por um anexo (18–21/11) — corrigida e em produção desde
2026-11-24.** Um `.png` que era WebP fez a API responder 400, lido como "API fora": dois dias sem
e-mail financeiro processado e 14 e-mails fora da janela sem registro, todos **recuperados** pelo
DEV (contas 2643 e 2644). Caso e medições:
[docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md). Em aberto:
- ✅ **Alerta ativo LIGADO em produção desde 2026-11-24.** Na cópia do 2º lote ele ficou desligado
  (faltava `READER_ALERT_TO` no `.env` de lá — paridade 34/34 e lista de destinatários vazia); a
  variável foi criada no mesmo dia e `reader_alert.py --test` saiu com **exit 0** ("teste enviado
  a 1 de 1 destinatário(s)"), com o e-mail de teste **recebido** pelo destinatário. ⚠️ O
  destinatário é de domínio externo ao leitor: resposta a um alerta volta para a caixa lida e
  segue o fluxo normal — não responder ao aviso.
- **Não exercitado em produção:** o isolamento e a quarentena só disparam na próxima falha de API
  de um e-mail; o alerta, só quando um e-mail ficar parado por 60 min. Conferir com
  `SELECT * FROM email_processing_errors WHERE error_type = 'erro_api'` — fora as 3 linhas órfãs
  de 16/07, não deve haver linha parada por mais de ~30 min.
- ✅ **Limpeza do bucket — feita em 2026-11-24** (autorizada pelo Ricardo): **1.091 objetos órfãos
  removidos**, 220 preservados; o bucket foi de 3.442 para 2.353 objetos na raiz. Entre os removidos,
  637 eram as cópias repetidas dos dois anexos do incidente. Conferência pós-purga: 0 objeto
  referenciado perdido, e o que saiu é exatamente o que o registro lista
  (`logs\purge_orphans_20261124_161517.txt`, na máquina de desenvolvimento). A purga ganhou duas
  travas antes de rodar: objeto escrito há menos de 24 h não é apagado, e a lista completa é
  gravada antes do primeiro DELETE — detalhe na skill `scripts-manutencao`.
- **Conferência sob demanda:** `py -3 scripts/check_inbox_coverage.py --days N` (somente leitura).
- **Review max de 2026-11-24** ([relatório](docs/review/2026-11-24-Features-max.md)): código de
  produção sem achado; dois testes corrigidos (um dependia da `ANTHROPIC_API_KEY` do `.env` local e
  reprovaria o CI). **Decisões pendentes:** (1) marca-d'água além do piso de 15 dias é descartada
  sem log — só logar, ou limitá-la ao piso; (2) três testes que prometem mais do que observam (fuso
  na purga, carência do alerta, `EMAIL_KEYWORDS`); (3) conferir a frase "parada só do Vision passa
  na sonda".

⚠️ **A captura automática de conteúdo de CT-e nunca tinha gravado** (12/08 a 30/11: o filtro
excluía `content_source` nulo e o log informava sucesso). Corrigida e em produção em
2026-11-30; backfill rodado no mesmo dia (113 CT-e de faturas recuperados). ⏳ Falta a próxima
fatura agregada gravar pelo leitor. Conferir (esperado 0):
`SELECT count(*) FROM fiscal_document WHERE content_source IS NULL AND sender_email = 'webmail@braspress.com' AND received_at > '2026-08-12'`.

---

## Banco

- **Última migration:** derivar (ver tabela acima). Changelog: [docs/db/historico-migrations.md](docs/db/historico-migrations.md).
- **Regras para migration nova:** skill `migrations-supabase`.
- **A base é COMPARTILHADA dev+prod** — migration aplicada vale para os dois; não há passo
  separado de banco no deploy.

---

## Pendências

| Item | Estado | Gatilho de reabertura |
|---|---|---|
| PDF com camada de texto cifrada gravava conta inventada (conta 3261, 2026-12-16) | ✅ **corrigido no código** e conferido com o PDF real · ✅ **em produção (2026-12-16)**, paridade 34/34 e SHA-256 de `extract_pdf.py` e do manifesto igual ao do DEV · ✅ três regressões da releitura de valor (achadas no [review max](docs/review/2026-12-16-Features-max.md)) corrigidas e página cifrada isolada no carnê · ✅ **em produção (2026-12-16, 2ª cópia)**, SHA-256 igual ao do DEV · ⏳ sem PDF cifrado real desde a cópia · ⏳ contas e erros gravados entre as duas cópias não conferidos no banco · ✅ conta 3261 corrigida no banco e fornecedor espúrio 1578 removido (soft delete) | Conta `pdf_text` com fornecedor ou valor que não existe no boleto |
| Boleto de lote escaneado sem código de barras e com dia e mês trocados (conta 3022, 2026-12-04) | ✅ **corrigido no código** com testes · ✅ **em produção (2026-12-04)**, paridade 34/34 e SHA-256 de `febraban.py` e do manifesto igual ao do DEV · ✅ **corrigido no código** o veto por outro boleto de mesmo valor sem linha nem data · ✅ esse ajuste (`extract_pdf.py` e manifesto) **copiado para a produção em 2026-12-07**, paridade 34/34 e SHA-256 do manifesto igual ao do DEV · ✅ conta 3022 corrigida no banco · ✅ códigos de barras de 21 contas em aberto gravados (vencimento e situação inalterados) · ✅ opcionais do review corrigidos no código (relógio fixo nos testes de guia SP, gate de documento fiscal na releitura da data, conftest com import do extrator) · ✅ essa correção (`extract_pdf.py` e manifesto) **copiada para a produção em 2026-12-07**, paridade 34/34 e SHA-256 do manifesto igual ao do DEV · ⏳ conta 2997 segue sem código (vencimento confirmado pela releitura) · ⏳ sem lote real desde a cópia | Conta visual sem código de barras com vencimento diferente do papel. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Vencimento prorrogado perdido quando a releitura do valor volta sem data (achado da revisão automática, 2026-12-16) | ✅ **corrigido no código** com testes · ✅ **em produção (2026-12-16)**, paridade 34/34 · ⏳ sem caso real desde a cópia · ⏳ contas com a nota "Texto do PDF não trazia o valor lido" gravadas antes da cópia não conferidas no banco (vencimento pode ser o do código) | — |
| Opcionais do review de 2026-12-16: vencimento visual divergente descartado sem nota quando as duas leituras têm o mesmo valor, `amount_printed_in_text` sem fronteira à direita dos centavos, texto de cada PDF extraído mais de uma vez (detector de cifra e split) e docstring desalinhada em `_text_read_incomplete` | ⏸️ **em aberto** · detalhe em [docs/review/2026-12-16-Features-max.md](docs/review/2026-12-16-Features-max.md) | Conta `pdf_text` com o valor certo e o vencimento diferente do papel, valor ancorado dentro de um número maior, ou leitor lento em PDF grande |
| Vencimento com dia e mês trocados na leitura visual e linha digitável de tamanho errado descartada em silêncio (conta 2941, 2026-12-03) | ✅ **corrigido no código** com testes · ✅ **em produção (2026-12-04)**, paridade 34/34 e SHA-256 igual ao do DEV · ✅ conta 2941 corrigida no banco na mesma data · ⏳ sem documento real pela releitura da data desde a cópia · ⏳ execução agendada do Email Reader após a cópia não conferida | Conta visual com vencimento diferente do papel por dia e mês invertidos, ou observação "Releitura da data leu…" recorrente. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Vencimento um dia depois do impresso em boleto com fator adiantado pelo emissor (contas 2838-2841, 2026-12-01) | ✅ **corrigido no código** (`febraban.py` + manifesto) com testes · ✅ **em produção (2026-12-01)**, paridade 34/34 e hashes conferidos · ⏳ sem caso real desde a cópia · ✅ dados corrigidos em 2026-12-01: vencimento no dia 23 e observação atualizada nas quatro contas (relidas após a gravação) · ✅ **corrigido no código** (`read_emails.py` + `febraban.py` + manifesto, com testes): a reemissão da dedup não regrava mais o fator 1 dia à frente da data impressa gravada (`_is_factor_echo`) · ✅ **em produção (2026-12-01)**, paridade 34/34 e hashes de `febraban.py` e do manifesto conferidos · ⏳ sem 2ª leitura real desde a cópia | Conta nova com "Vencimento corrigido pelo código de barras" um dia depois do papel. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Runners do leitor, backup, baixa e gatilhos com os mesmos defeitos de inicialização; no leitor, a detecção de Python testava a versão errada (2026-12-01) | ✅ **corrigido no código** com testes que executam os cinco wrappers · ✅ **em produção (2026-12-01)**, paridade 34/34, hashes conferidos e `-DryRun` de backup, baixa e gatilhos com exit 0 · ✅ leitor conferido nas execuções agendadas das 14:05 e 14:10 (exit 0) · ⏳ execuções agendadas de backup, baixa e gatilhos com o wrapper novo não conferidas · caminhos de falha não exercitados na produção | Tarefa com erro sem linha no log, ou leitor sem rodar após a cópia |
| Horário da tarefa de backup na produção (2026-12-01) | ✅ **ajustado na produção para 02:00** em 2026-12-01 pelo usuário (gatilho anterior: 01:00, causa não identificada), agora igual a `setup-backup-task.ps1` · ⏳ 1ª execução no novo horário (02/12) não conferida | `LastRunTime` diferente de 02:00, ou backup ausente no dia |
| Wrapper da cobrança (`run_cobranca.ps1`): falha sem log e exit 0 quando o Python não iniciava; caminho com espaço não executava (2026-12-01) | ✅ **corrigido no código** com teste que executa o wrapper · ✅ **em produção (2026-12-01)**, paridade 34/34, hashes conferidos e `-DryRun` com exit 0 · ⏳ sem envio real pelo wrapper novo · caminhos de falha não exercitados na produção | Execução agendada sem log ou com erro, ou falha da cobrança sem linha no log |
| Títulos vencidos sem e-mail no Firebird (execução de 2026-12-01) | ⏳ 7 títulos, R$ 13.615,70, não cobrados (o 257713 soma R$ 10.814,39) · cadastro dos e-mails a cargo do usuário responsável, **sem prazo** (decisão de 2026-12-01) · o lote automático só lê títulos vencidos há até 7 dias: e-mail cadastrado depois não gera envio, e o reenvio manual usa os dados gravados no erro, sem reler o Firebird | Pedido de cobrança de um desses títulos depois da janela |
| Banco Firebird da cobrança passou a `SHE-ERP.fdb` (2026-12-01) | ✅ estrutura conferida e `.env` atualizado · ✅ execução em produção conferida (2026-12-01) · ⏳ 29 títulos vencidos em 26/11 constavam em aberto só no banco novo, causa não identificada · ⏳ backup e exclusão do `OTIMOTEX.FDB` a cargo do usuário · fontes Delphi (`.dfm`) fora do projeto ainda citam o nome antigo | Cobrança sem envios, falha de conexão ou cliente cobrado de título pago. Detalhe em [docs/deploy/historico-deploys.md](docs/deploy/historico-deploys.md) |
| Plano de contas e centro de custo pela conta de MESMO VALOR, só para Ricardo Santos (sk 1204) — 2026-11-30 | ✅ **migrations 158 e 159 aplicadas** · ✅ regra exclusiva desse fornecedor; sem conta de mesmo valor, **só** plano e centro ficam em branco (aceito pelo usuário) · ✅ aviso no formulário de inclusão · sem cópia para a produção Python (a regra vive no banco) · ⏳ sem inclusão real conferida desde a aplicação | Conta nova do sk 1204 com plano ou centro diferente da conta de mesmo valor criada antes dela. Review: [docs/review/2026-11-30-Features-max-2.md](docs/review/2026-11-30-Features-max-2.md) |
| Reclassificação retroativa de 8 contas DAR/DARE do sk 1354 por `reprocess_classification_overrides.py` (2026-11-30) | ⏸️ **não aplicada** (decisão do usuário) · nada gravado; as 8 seguem no plano 34 (ICMS a Recolher) · a regra proporia 49 para 1624, 1627, 1633, 1669 e 1713 (pagas, R$ 311.458,20) e 1714 (cancelada), e 11 para 1758 e 1855 (pagas, R$ 184.970,41) · ✅ **o script as exclui por id** (`--dry-run`: 8 excluídas, 0 contas e 0 fornecedores a gravar) · na 1758 e na 1855 a trilha mostra 11→34 na mesma edição que trocou o fornecedor de sk 1 para 1354, o que não distingue preenchimento automático de escolha · ⏳ sem confirmação contábil | Confirmação contábil do plano das 8 (para retirar da lista), ou limpeza da base com reinício da numeração. Skill `scripts-manutencao` · review [docs/review/2026-11-30-Features-max-3.md](docs/review/2026-11-30-Features-max-3.md) |
| Guia DAS falsa (boleto de banco) virava conta da "Receita Federal" (2026-11-30) | ✅ **retida no código** · ✅ **em produção (10ª cópia)** · ✅ **migration 157** removeu 9 vínculos de e-mail dos cadastros 1120, 1184 e 1231 · conta 2769 cancelada · decisão: **conta Paga é válida** (75, 83, 233 não são reabertas) · ✅ **corrigido no código** (mesmo dia): guia identificada só pelo assunto não descarta mais a fatura de mesmo valor, e o `--dry-run` de corpo não resolve fornecedor · ✅ **em produção (11ª cópia)** · ⏳ sem caso real desde a cópia | Passam: guia lida como `boleto`; `tributo` visual com DV refutado; corpo citando honorários ou mensalidade; concessionárias. Não conferido: `contato@castroseguranca.com.br` no sk 1231. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) · review [docs/review/2026-11-30-Features-max.md](docs/review/2026-11-30-Features-max.md) |
| Conteúdo do CT-e nunca gravado pelo leitor (2026-11-30) | ✅ **corrigido** · ✅ **em produção (10ª cópia)** · ✅ backfill (171 gravações, 113/113 de faturas preenchidos) | CT-e de fatura novo com `content_source` nulo |
| Busca por número da conta em `/consulta` (`#75, #83`) — 2026-11-30 | ✅ **implementada** · ✅ **no ar** em 2026-11-30 (texto novo conferido nos arquivos servidos pelo site) · busca não exercitada em navegador | Conta não localizada pelo ID |
| Contingência por regex gravava valor errado (conta 2678) — removida; correções de `.docx`, data presumida e reprocessadores (2026-11-25 a 27) | ✅ **corrigido no código** · ✅ **em produção (2026-11-27, 5ª cópia)**, paridade 34/34 e hash conferido · ✅ no `main` (PR #274) · ⏳ falta caso real de falha de leitura | Reabre se `/erros` acumular `extracao_falhou` com "Leitura do texto pelo modelo falhou". Review: [docs/review/2026-11-27-Features-max.md](docs/review/2026-11-27-Features-max.md) |
| Vencimento e credor no registro do Vision + limpeza de `/erros` nos reprocessadores (2026-11-28) | **corrigido no código** · ✅ **em produção (2026-11-28, 6ª cópia)** · ✅ no `main` (PR #274) | Guia com vencimento anterior à data-limite impressa. Review: [docs/review/2026-11-28-Features-max.md](docs/review/2026-11-28-Features-max.md) |
| E-mail ignorado pela conversa da cobrança listava anexo nunca publicado, e a janela de leitura gerava alerta toda madrugada (2026-11-28) | **corrigido no código** · ✅ **em produção (2026-11-28, 7ª cópia)** · histórico (33 e-mails, 36 nomes) **corrigido pela migration 155** · ✅ no `main` (PR #274) | Botão de anexo que não abre em `/emails`; WARNING sem causa no log |
| Execução do Email Reader das 02:15 de 28/11 levou 75 s (mediana 5 s) | **causa localizada, origem não** (2026-11-28): o tempo é gasto na própria gravação das linhas de log em disco — linhas consecutivas sem trabalho entre si saíram a cada 0,5–2 s (múltiplos de ~505 ms), 52 linhas em 70,9 s contra ~1,25 s nas execuções de 02:00 a 02:10; código, IMAP, Supabase e Claude descartados. O que travou a escrita na máquina (disco, antivírus, outro processo) não é visível pelo DEV; 1 ocorrência | Repetição, ou execução perto de 5 min: olhar disco e varredura de antivírus da máquina de produção no horário |
| Upload de anexo sobrescrevia objeto de mesmo nome no bucket (2026-11-28) | **corrigido no código** · ✅ **em produção (2026-11-28)** · ✅ **medido em 2026-11-28** (linha abaixo) · ✅ no `main` (PR #274) | Conta exibindo anexo de outro documento |
| Anexos e registros fiscais apontando para o documento errado (medição de 2026-11-28) | ✅ **contas 521, 2373 e 1591 corrigidas pela migration 156** (aplicada em 2026-11-28; anexos conferidos depois) · ⏳ registros fiscais 1449 e 1450 apontam para objeto ausente, sem cópia no DEV nem em outro PDF (busca das duas chaves em 2.431 PDFs do bucket, 1 sem leitura, e 262 do cache) — procurar no backup da produção · ✅ os 43 vínculos antigos sem texto ou sem evidência foram conferidos (42 visualmente, a conta 396 por valor e código de barras): nenhum documento trocado; a conta 343 grava R$ 104,12 e a notificação imprime R$ 104,13 (não alterada) · ✅ no `main` (PR #274) | Conta exibindo anexo de outro documento |
| Fechamento dos achados do review max de 28/11 (2º passe): leitura da recusa de envio, objeto reaproveitado × carência da purga, bucket da guarda de erros, status nulo no `reprocess_message` | ✅ **corrigido no código** · ✅ leitor e extração **em produção (8ª cópia)**; purga e reprocessadores rodam só no DEV · ✅ janela entre a reconferência da purga e o DELETE **fechada** (2026-11-28: 2ª conferência depois do DELETE, com restauração) · ✅ no `main` (PR #274) | Conta sem anexo depois de uma purga. Review: [docs/review/2026-11-28-Features-max-2.md](docs/review/2026-11-28-Features-max-2.md) |
| Falha de leitura depois do DELETE da purga fora de `RestError` não restaurava o lote (review de 28/11, 3º passe) | ✅ **corrigido no código** (2026-11-28; roda só no DEV, sem cópia para produção) · reproduzido por execução, sem ocorrência em uso · ✅ no `main` (PR #274) | Conta sem anexo depois de uma purga. Review: [docs/review/2026-11-28-Features-max-3.md](docs/review/2026-11-28-Features-max-3.md) |
| `/emails` separava `attachment_names` por vírgula, e o leitor junta com barra vertical (achado em 2026-11-28) | ✅ **corrigido** (2026-11-28) · ✅ **no ar** (PR #274, deploy da Vercel com sucesso) | E-mail com vários anexos mostrando um botão só |
| `varredura_historica.py` considerava o mesmo anexo por tamanho igual (2026-11-28) | ✅ **corrigido no código** (compara os bytes); ✅ **registro fiscal medido em 2026-11-28**: 1.494 de 1.496 linhas têm a chave no próprio PDF; nenhuma aponta para outro documento | Nova varredura histórica |
| Linha de arrecadação não detectada após sequência longa de dígitos (2026-11-27) | ✅ **corrigido no código** (2026-11-28, exige os cinco DVs) · ✅ **em produção (2026-11-28, 8ª cópia)** · medido em 249 PDFs do cache, sem mudança de resultado | Guia real não virar conta, ou pagável falso em tabela numérica |
| `retry_extraction.py`: link que falhou deixava o conjunto parecer completo, arquivo local divergente ou conjunto parcial era extraído e a leitura de erros não paginava (2026-11-27/28) | ✅ **corrigido no código** (só no DEV; o script não vai para produção) | Conta criada sob o Message-ID de outro documento |
| Fila do Email Reader parada por um anexo (18–21/11) + as quatro ressalvas do relatório (alerta ativo, exceção isolada, imagem decorativa, `duplicidade`) — 2026-11-24 | ✅ **corrigido no código** · ✅ migration 154 aplicada · ✅ **em produção (2026-11-24, dois lotes)**, paridade 34/34 · ✅ 14 e-mails recuperados (contas 2643 e 2644) · ✅ bucket purgado (1.091 órfãos) · ✅ **alerta ligado em produção** (`READER_ALERT_TO` definida, `--test` com exit 0 e e-mail recebido) · PR #272 | Reabre se um e-mail financeiro ficar parado por mais de 60 min sem aviso chegar. Sinais no dado: fora as 3 linhas órfãs de 16/07, nenhuma linha `erro_api` parada por mais de ~30 min; `/erros` sem `sem_valor` novo de assinatura quando o e-mail gerou conta. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) e [docs/deploy/historico-deploys.md](docs/deploy/historico-deploys.md) |
| Guia impressa pelo navegador como imagem: vencimento = data da extração (DAMSP, conta 1863 — 2026-10-06) | ✅ **corrigido** · ✅ **em produção (2026-10-06)**, paridade 32/32 · PR #264 · conta 1863: correção **manual** do usuário pelo app (13/10/2026) | Moldura do navegador fora da medição de texto, tier 2b por vencimento em guia de arrecadação e descarte + releitura do código de arrecadação refutado no Vision. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md). Residual: 6 contas `docx_vision` com vencimento presumido (1076, 1077, 1078, 1204, 1401, 1843), todas pagas/canceladas |
| Guia de TRIBUTO sem código e sem data no texto: vencimento = data da extração (FGTS Digital, conta 2034 — 2026-10-17) | ✅ **corrigido** · ✅ **em produção (2026-10-17)**, paridade 32/32 · PR #266 | Tier 2b passa a valer também para `document_type == 'tributo'` sem barcode (só tributo, para não virar Vision em massa). Validado nos PDFs reais do cache: o de 2026-10-16 (sem data no texto) dispara; o de 2026-07-16 (data no texto) não. Falta a resposta real do Vision, que custa API: conferir com `reprocess_message.py --dry-run` no e-mail da conta 2034. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Respostas à cobrança, pedido interno com anexo, reembolso Dr. Ricardo e citação de honorários (2247, 2215, 2227, e-mail 1720 — 2026-11-05) | ✅ **corrigido no código** · ✅ **migrations 148, 149 e 150 aplicadas**, reexecução = 0 linhas · ✅ **em produção (2026-11-05)**, paridade 32/32 e hash conferido | Regras novas ainda sem caso real observado em produção. E-mail 1720 lançado pela 149 (conta 2346, vence 05/11/2026, em aberto até a baixa no app). Conta falsa 2343, gravada pela versão anterior ao deploy, cancelada pela 150 |
| CPF de chave PIX: terceiro × próprio fornecedor; NF curta do corpo (e-mails 3390-3392, conta 1677 — 2026-11-06 a 11-10) | ✅ **corrigido no código** · ✅ **migrations 151, 152 e 153 aplicadas**, reexecução = 0 linhas · ✅ **em produção (2026-11-10)**, cópia feita pelo usuário, paridade 32/32 e hash do reader igual ao do repositório | Chave PIX com nome rotulado só identifica quando o cadastro confirma o CPF (`_confirmed_pix_key_cpf`). Regressão medida nos 2.011 corpos: 0 mudanças de identidade; resgate 1677 = CPF próprio, ELG e JACACAR = descartado. Review: [docs/review/2026-11-10-Features-max.md](docs/review/2026-11-10-Features-max.md) |
| Regra ALURA — e-mail mensal com NF de produto + NF de serviço (e-mails 3791/3792, contas 2610/2611 — 2026-11-23) | ✅ **corrigido no código** (fallback isolado, `alura_fiscal.py` novo) · ✅ **em produção (2026-11-23)**, cópia feita pelo usuário · PR #270 · ✅ paridade 33/33 (0 faltando, 0 divergentes, 0 extras) · ⏳ falta a próxima fatura Alura para exercitar | Cada valor conferido contra 2ª fonte; dedup própria fail-closed. Review max: [docs/review/2026-11-23-Features-max.md](docs/review/2026-11-23-Features-max.md) |
| Onda 5 — itens de NF-e (5.1/5.2) | **SUSPENSO** | acervo de DANFEs crescer (eram 15, com 6 detectáveis) |
| CT-e via DACTE individual (5.3-b, com LLM) | **não implementado** | layout por transportadora inviabiliza regex |
| Handler SIEG (boleto por link) | **REAVALIAR** — o gatilho ocorreu: contas 1812 (01/10) e 2285 (02/11) saíram do PDF baixado por link (medido em 2026-11-30) | decidir se o item pode ser encerrado |
| Lmed/mdnet (boleto por link) | **ADIADO** | tem CAPTCHA com imagem — sem solução automática |
| Remetente da cobrança (Return Path) | ✅ **VALIDADO em produção (2026-10-02)** | E-mail real da execução de 2026-10-02 10:12 (título 252949-A) chegou com From `financeiro@envio.otimotex.com.br`, To no cliente e Cc no vendedor — sem reescrita para `@smtplw-12.com`; validação confirmada pelo usuário. Causa: a Locaweb reescrevia o From quando ele estava no domínio raiz (suporte confirmou em 2026-09-30). Correção: `SMTP_FROM_ADDR=financeiro@envio.otimotex.com.br` + `Reply-To` automático para o mailbox. Ver [env_reference.md](skills/cobranca-vencidos/references/env_reference.md) |
| RBAC completo (`permission`/`group_*`) | **desenhado, não implementado** | [docs/design/permissoes-por-grupo.md](docs/design/permissoes-por-grupo.md) |
| Upload no `/contas` pré-preencher campos | **ideia, não implementar ainda** | decisão registrada na memória |
| Guia de arrecadação lida por **Vision** não recebe as duas correções de guia | ✅ **RESOLVIDO em 2026-08-20** | As duas regras passaram a valer nas **3** fontes visuais. O ramo Vision virou `_build_records_vision` (a assimetria com `_build_records_text` era o defeito); a data-limite chega pelo campo novo **`payment_deadline`** do prompt e quem decide adotá-la é `apply_arrecadacao_deadline`, gated pelo barcode e **compartilhada com o caminho de texto**; texto disponível (tier 2, página espelhada) vence o campo do modelo. O valor ganhou 2ª barreira contra OCR (`arrecadacao_value_refuted`, ≥10× ⇒ não sobrescreve e anota). Fechada de carona a lacuna do `docx_vision` no gate `barcode_self_refuted` (era tupla literal). Suíte **1593** (+26), **7 mutantes** vermelhos. **Nenhum dado histórico precisou de correção** — a medição de 2026-08-19 achou 0 divergências nas 9 guias auditáveis. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Risco residual do Vision: a data-limite **transcrita pelo modelo** entrava sem contraprova | ✅ **RESOLVIDO em 2026-08-20** (2ª rodada) | Sobrava a assimetria: o **valor** cruzava com o documento e a **data** era validada só na FORMA. Reproduzido antes de corrigir — `payment_deadline` de **2126** gravava conta que **nunca vence** (invisível em KPI, aging e cobrança); **2016**, nascida vencida há dez anos. Agora `arrecadacao_deadline_refuted` cruza com o vencimento que o modelo leu do **mesmo documento** (teto **180 dias** × folga real medida de **0–3**), em **duas direções**, **opt-in pela procedência** (a data do TEXTO é determinística e entra sem cruzamento) e com referência **por item** (carnê). `_iso_date` deixou de aceitar dígito a mais depois da data. **Medição do acervo:** 988 contas, **0** com `due_date` a mais de 180 dias da extração; guias por Vision entre **−11 e +16 dias** — classe nunca ocorrida, guarda preventiva. Suíte **1608** (+14), **8 mutantes** vermelhos |
| Fallback 3 de fornecedor (por NOME do bloco encaminhado) morto no caminho de PDF | **achado, não corrigido** | lê `payload['email_body_excerpt']`, que o caminho de anexo nunca povoa. Não revivido de propósito: desemboca em `resolve_supplier`, que **cria** fornecedor |
| 8 guias JUCE antigas sem texto extraível | **não reclassificadas** | são escaneadas/`.docx` e já estão pagas; provar o acrônimo exigiria leitura por Vision (custo de API). As legíveis foram conferidas e **nenhuma era DAR/DARE** |
| Empresa pagadora LE BLANC (`sk_company = 4`) | ✅ **pipeline em produção (2026-09-11)** · ✅ chat de IA no `main` | migration 135 aplicada; o filtro pela empresa 4 no chat está no `main` (commit `44162d0`). Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| TanStack Query em `Consulta`/`Emails` | **rollout pendente** | padrão já aplicado em `SuppliersPage` |
| Fornecedor = razão social da pagadora + lembrete de vencimento (Leadster, 2026-09-14) | ✅ **pipeline em produção (2026-09-14)** · dados ✅ (migrations 136 e 137 aplicadas) | paridade ✅ 32/32; 1º sinal no dado: conta 1474 confirmada pelo lembrete de ~17/09. Residuais aceitos: assunto com texto ANTES da razão social ("Confirmação de Títulos TEXTIL…", conta 160) não é pego pela guarda exata; entre a fatura sem data e o 1º lembrete a conta aparece `vencido`. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Falha da RPC de fornecedor caía no pagador (SINDMESTRES, contas 895/1396 — 2026-09-15) | dados ✅ (migrations 138 e 139 aplicadas) · ✅ **pipeline em produção (2026-09-15)** | paridade ✅ 32/32 e validação `rpc_falha: True`. Sinal no dado: uma falha da RPC aparece em `/erros` como `db_erro` "Falha ao resolver fornecedor — … — RPC de fornecedor falhou: …", nunca como conta sob a OTIMOTEX. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Contribuinte de guia de tributo virava fornecedor-apelido (13 guias em sk 4/1400/1415 — 2026-09-15) + favorecido real vence o CNPJ do contribuinte | dados ✅ (migration 140 aplicada) · ✅ **pipeline em produção (2026-09-15)** | validação `contribuinte: True`. A varredura da sonda P2 da 140 deve seguir em zero para guias gravadas depois de 2026-09-15 (o 1400 removido continua casando pela RPC por nome; quem o impede é a regra). Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Boleto com BENEFICIÁRIO = a própria pagadora criava fornecedor-apelido (conta 933 no sk 1227 — 2026-09-15) | dados ✅ (migration 141 aplicada) · ✅ **pipeline em produção (2026-09-15)** | validação `beneficiario_pagadora: True`. A varredura da sonda P3 da 141 deve seguir em zero. ⚠️ Residual: um boleto "CONFECCOES OTIMOTEX" **sem** CNPJ extraído não dispara a regra e casa o 1227 removido. Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| `invoice_number` = Nº do Documento nas contas antigas (`reprocess_document_number.py` — 2026-09-15) | ✅ **executado em modo real** em 2026-09-15, 14:44–14:50 UTC · dados ✅ (5 contas corrigidas pela migration 142) · ✅ pipeline em produção (2026-09-15, `docnum`/`cauda_corrigida: True`) | **338 contas** alteradas, 1 evento cada no `audit_log`: só `invoice_number`, `ator_via='servico'`, e em todas o valor anterior era cópia do nosso número. **Restantes na seleção do script: 240** (132 `pdf_vision`, 108 `pdf_text`) — PDF escaneado, leitura ambígua ou ficha que imprime o próprio nosso número; ficam para revisão manual. O parser da execução levava a Espécie/Aceite de 6 letras junto do número em 5 contas (**123, 558, 1051** "… RECIBO"; **147, 1043** "… DM NAO ACEITO"). Parser corrigido (review max, [docs/review/2026-09-15-Features-max.md](docs/review/2026-09-15-Features-max.md)) e as 5 contas corrigidas pela **migration 142** (aplicada em 2026-09-15, 17:56 UTC; valores conferidos no PDF). 🔴 **O script roda no DEV e importa o `extract_pdf.py` do repositório** — é o arquivo local que precisa estar corrigido antes de reexecutar, não o de produção. Conferir: `SELECT count(*) FROM financial_account_control WHERE invoice_number ~ '\d' AND invoice_number ~ '\s[^\s\d]+$'` devolve **1** desde a conta 1540 ("3169 A", sem `extraction_source`, lançada fora do parser; medido em 2026-11-30); acima disso, investigar. Derivar o lote: `SELECT count(DISTINCT registro_id) FROM audit_log WHERE tabela='financial_account_control' AND campos_alterados @> ARRAY['invoice_number'] AND criado_em BETWEEN '2026-09-15 14:40+00' AND '2026-09-15 14:55+00'` |
| RAINHA MARIA: 6 parcelas de carnê perdidas em silêncio + 6 vencimentos de boleto PRORROGADO (2026-09-22) | dados ✅ (migrations 143, 144 e 145 aplicadas) · código ✅ · ✅ **pipeline em produção (2026-09-23, PR #255)** | Quatro defeitos num levantamento só: (1) num carnê o VALOR não discrimina e a regra fatura+boleto apagava as parcelas sem código íntegro — **R$ 150.552,00**, e-mail `extraído`, nada em `/erros`; (2) o fator do barcode sobrescrevia a data IMPRESSA de boleto **prorrogado**, e a rede do `register_financial`, sendo a última a falar, revertia o extrator (a conta **1029** já tinha sido corrigida à mão em 14/08); (3) no visual o modelo converte a linha de 47→44 e erra o campo livre — **20 códigos** na base, 100% `pdf_vision`; (4) o builder apagava a nota da própria correção. O **review max** (mesmo dia) achou 3 bloqueantes na própria correção — todos corrigidos: o descarte de código no Vision reabria a perda pela 3ª impressão da dedup (hoje o descarte é MARCADO e a marca vira `barcode=is.null`), o vencimento PRESUMIDO virava "data impressa" (hoje o fator vence sempre ali) e o descarte rodava ANTES da derivação pelo fator (hoje roda no fim da cadeia). Teto de prorrogação em **60 dias**. Relatório: [docs/review/2026-09-22-Features-max.md](docs/review/2026-09-22-Features-max.md). O **2º review max (2026-09-23)** achou a correção da dedup incompleta: irmãos **ambos** descartados (barcode nulo nos dois) ainda se fundiam — lote 1582/1583/1584, mesmo e-mail —, hoje com veto por título distinto; e a gravação apagava a nota "Vencimento corrigido", hoje preservada. Relatório: [docs/review/2026-09-23-Features-max.md](docs/review/2026-09-23-Features-max.md). Copiar para produção, **os quatro juntos** (`read_emails.py` novo com `febraban.py` antigo levanta `TypeError` na gravação): `febraban.py`, `extract_pdf.py`, `read_emails.py`, `deploy-manifest.json`. Sinal no dado: `SELECT count(*) FROM email_processing_errors WHERE error_type='pagavel_descartado'` deve seguir **0** (dead-man switch). Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| 16 barcodes corrompidos históricos (`pdf_vision`) | ✅ **RESOLVIDO em 2026-09-23** (migration 146) | Os 16 receberam a linha digitável **impressa**, lida do PDF original e validada por DV + valor + fator; a sonda P6 é o oráculo do acervo e, em 2026-11-30, devolve 3 contas: 1968 (arrecadação iniciada em '8', falso positivo da sonda) e 2364/2472 (DAS suspeitas, canceladas). A dívida é FECHADA: desde 2026-09-22 o pipeline descarta o código refutado em vez de gravá-lo. ⚠️ Fica um achado NÃO corrigido: 9 dessas contas (todas pagas) têm `due_date` divergente do vencimento impresso no boleto — mesma causa, decisão sua se vale mexer em conta fechada. Conferir com o teste de DV da migration 146 (P6), excluindo códigos iniciados em '8' |
| AMIL: boleto de outubro reescreveu a conta PAGA de julho (conta 417 — 2026-09-23) | código ✅ · dados ✅ (corrigidos em 2026-09-24) · ✅ **pipeline em produção (2026-09-24, PR #256)** | O "Nº do Documento" Amil é o nº do CONTRATO (`003071000`), igual todo mês; a impressão 2 casou o boleto de 07/10 com a 417 (07/07, paga, manual, sem nosso número) e a reemissão a reescreveu. Hoje conta quitada + vencimento posterior = dívida NOVA, e a dedup refaz a busca vetando a quitada (`skip_settled`). O **review max (2026-09-24)** achou que a 1ª versão parava a busca na quitada e escondia a conta do corpo da mesma dívida (2 contas em aberto) — corrigido. Relatório: [docs/review/2026-09-24-Features-max.md](docs/review/2026-09-24-Features-max.md). **Correção de dados, sem migration:** a 417 voltou a 07/07 e sem barcode por UPDATE de serviço (`audit_log` 2026-09-24 13:08:02 UTC) e o e-mail 2382 foi reprocessado pelo pipeline completo, criando a **1680** (07/10, em aberto, com a nota "conta 417 (quitada…)", 13:08:25 UTC). Conferir: `SELECT id, due_date, status_id, barcode IS NULL FROM financial_account_control WHERE id IN (417,1680)` → 417 = 2026-07-07/8/true; 1680 = 2026-10-07/aberta/false. Validação em produção: `quitada_nova_divida`/`reenvio_mesma_data: True`. Sinal no dado: o boleto Amil de novembro deve gerar conta própria com a nota, e a 417 não pode aparecer em `audit_log` de novo — ✅ **confirmado em 2026-11-30**: novembro (2143) e dezembro (2732) com conta própria, 417 sem alteração (item encerrado). ⚠️ Residual: o caminho do CORPO não aplica a regra (sem ocorrência medida). Detalhe em [docs/knowledge/pipeline-extracao.md](docs/knowledge/pipeline-extracao.md) |
| Lote de 2026-09-29/30 — API fora ADIA (exit 3), prazo legal de guia, cobrança (dedup por título, domínio digitado errado, aviso só a vendedor interno) | código ✅ · review max ✅ ([docs/review/2026-09-29-Features-max.md](docs/review/2026-09-29-Features-max.md)) · ✅ **pipeline em produção (2026-09-30, PR #260)** | Sinais no dado: com a API fora, o Agendador mostra `0x3` e `/erros` recebe **uma** linha `erro_api` por e-mail (não uma por run); nenhuma guia nova com `due_date` posterior ao "Pagar até". Frontend (aviso "adiados" em `/emails`) no ar pela Vercel. Detalhe em [docs/deploy/historico-deploys.md](docs/deploy/historico-deploys.md) |
| CABERNET 0107-1507 (`email_control` 888) | **irrecuperável, sem perda** | fora da INBOX e sem anexo no Storage — não há o que reprocessar. A quinzena está coberta pela conta **574** (venc. 22/07, paga), do e-mail 893 que trouxe o mesmo boleto 1h23 depois. O erro 257 fica como histórico |

---

## Gatilhos da Onda 9 (medição mensal)

Medidos em **2026-08-13**: dos 7 gatilhos, **só um ocorreu** (pontualidade de pagamento →
migration 121, 12ª tool). Seguem sem evidência: CF-e/NFC-e (0 documentos), NFS-e (1 conta),
text-to-SQL (0 pergunta descoberta no log), tabelas agregadas (tools em 2–7 ms contra teto de
500), receitas/DRE (0 entradas) e conciliação (sem integração).

A série vive em **`analytics.roadmap_trigger_snapshot`** (migration 122), alimentada pela tarefa
agendada *Pagamentos - Gatilhos Roadmap* (skill `roadmap-gatilhos`, dia 1 às 07:00).
**Não copie a série para cá** — consulte a tabela.

```sql
SELECT trigger_key, measured_on, fired, metrics
FROM analytics.roadmap_trigger_snapshot ORDER BY measured_on DESC, trigger_key;
```

---

## Triagem de backlog — SonarCloud (não reinvestigar do zero)

Análise **CI-based** desde 2026-07-18 (`sonar-project.properties` + `.github/workflows/sonarcloud.yml`).
O gate julga só código **novo** (`new_*`); o backlog do `main` é dívida que **não bloqueia PR**.

| Achado | Decisão |
|---|---|
| 106 issues Python | 100% code smells; as 9 "vulnerabilidades" eram falsos positivos |
| 4× `S8707` (path de CLI em `extract_pdf.py`) | **Won't Fix** — CLI de operador confiável; suprimido por `sonar.issue.ignore.multicriteria` |
| `S1192` de vocabulário de domínio (mime types, "nota fiscal"…) | **não corrigir** — a constante piora a legibilidade |
| `S3776`/`S8786`/`S7632` no núcleo de `read_emails.py` | **não corrigir em sweep** — função a função, com A/B sobre dados reais (precedente: `extract_from_email_body`, 61→17) |
| 37 smells mecânicos + 1 blocker (077) + S6418/S6819/S6845/S125 | ✅ corrigidos |

⚠️ Resolver issue na UI ("Won't Fix") **não é permanente** — o engine reabre ao re-basear.
A supressão durável é o `sonar-project.properties` versionado.

---

## Suíte

O total se deriva (tabela do topo).

🔴 **Ao fechar uma onda, cite o INCREMENTO, não o total** — o incremento é propriedade da onda e
não envelhece; o total muda a cada PR. Meça contra o commit anterior num `git worktree` isolado.

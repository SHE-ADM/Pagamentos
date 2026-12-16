# Histórico de deploys

## 2026-12-16 (3º) — Vencimento impresso mantido na releitura do valor

`extract_pdf.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34. Sem dependência
nova e sem tarefa a registrar de novo.

**O que foi ao ar:** quando a releitura visual do valor não ancorado volta sem vencimento, o
substituto recebe a data impressa sob "Vencimento", ainda arbitrada pelo fator. Antes entrava a data
do código de barras (perdendo uma prorrogação) ou a presumida.
**Origem:** comentário P2 da revisão automática no PR das duas cópias anteriores, reproduzido antes
de corrigir.
**Conferido** na produção: paridade 34/34 e hash de `extract_pdf.py` `67b253ba1da6`, o do DEV.
**Não conferido:** nenhum caso real desde a cópia.
**Conferido no banco** (16/12, somente leitura): nenhuma conta, linha de `/erros` ou registro de
`audit_log` com a nota da releitura do valor, então o defeito não atingiu conta nenhuma.

## 2026-12-16 (2º) — Correções do review max e página cifrada isolada no carnê

`extract_pdf.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34. Sem dependência
nova e sem tarefa a registrar de novo.

**O que foi ao ar:** a releitura visual do valor não ancorado deixa de aceitar valor zero, de
vencer o código de barras de DV íntegro e de apagar o código que retém guia federal com boleto de
banco; o registro que ela substitui mantém o Beneficiário Final e o Nº do Documento impressos. Num
carnê com ≥ 2 boletos legíveis, a página cifrada é lida à parte pelo Vision, no fim da lista, em
vez de levar o documento inteiro a uma leitura só. Achados em
[docs/review/2026-12-16-Features-max.md](../review/2026-12-16-Features-max.md).
**SHA-256 conferido** na produção contra o DEV: `f0915bae402e` `extract_pdf.py`, `1eafc0b74a58`
manifesto.
**Lição:** o review max rodou depois da 1ª cópia e achou três regressões que já estavam em produção
(conta não criada, valor de uma dedução sem código de barras, guia federal suspeita virando conta).
Em mudança do pipeline, o review vem antes da cópia.
**Não conferido:** nenhum PDF cifrado real nem releitura de valor não ancorado em produção desde a
cópia. As contas e os erros gravados entre as duas cópias foram consultados depois, na mesma data:
nenhum passou pela releitura, então as três regressões não atingiram dado.

## 2026-12-16 — PDF com camada de texto cifrada

`extract_pdf.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34. Sem dependência
nova e sem tarefa a registrar de novo.

**O que foi ao ar:** PDF com página de texto cifrado (fonte sem ToUnicode) vai inteiro ao Vision; e
valor que não está impresso no texto nem confere com o código de barras é relido visualmente.
**Origem:** conta 3261 (fornecedor, valor, emissão e vencimento inventados), corrigida no banco na
mesma data. Caso e medições em [docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md).
**SHA-256 conferido** na produção contra o DEV: `9060fe584853` `extract_pdf.py`, `4c9a48d18ef4`
manifesto.
**Lição:** 34/34 não diz qual versão está lá — sem cópia nenhuma, o manifesto antigo bate com o
código antigo. O que confirma o deploy é o hash comparado com o do DEV.
**Não conferido:** nenhum PDF cifrado real processado desde a cópia.

## 2026-12-07 — Veto por boleto sem linha e gate de documento fiscal

`extract_pdf.py` + manifesto, copiados pelo usuário em **três rodadas** no mesmo dia (a 2ª depois
dos opcionais do review; a 3ª, do gate fiscal que passou a respeitar PIX/boleto, por achado da
revisão do PR). `check_deploy_parity.py` 34/34 nas três. `febraban.py` não mudou desde
2026-12-04 (`5fac9ffaea74`). Sem dependência nova e sem tarefa a registrar de novo.

**O que foi ao ar:** a linha relida não é adotada quando outro boleto de mesmo valor está ilegível
e sem a mesma data; documento fiscal sem código deixou de pagar a releitura da data.
**Origem:** revisão automática do PR e opcionais do review max de 2026-12-04.
**SHA-256 conferido** na produção contra o DEV: `a946b40baf98`, `5391108137ac` e, por fim, `4a79974de3b5` (manifesto,
que cobre o `extract_pdf.py`).
**Não conferido:** nenhum lote real processado pela releitura desde as cópias.

## 2026-12-04 (2º) — Código bancário perdido em lote escaneado

`febraban.py` + `extract_pdf.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34.
Sem dependência nova e sem tarefa a registrar de novo.

**O que foi ao ar:** a linha digitável bancária perdida é relida como impressa e adotada só quando
conferida; a conferência de dia e mês vale para documento com vários boletos.
**Origem:** conta 3022 (02/01 gravado como 01/02), corrigida no banco na mesma data. Os códigos de
outras 21 contas em aberto foram gravados na mesma data, sem alterar vencimento nem situação.
**SHA-256 conferido** na produção contra o DEV: `5fac9ffaea74` `febraban.py`, `1864d6b1348f`
manifesto (`extract_pdf.py`, `a1f8f64c8155`, coberto pela paridade).
**Lição:** a conferência de dia e mês entregue horas antes só valia para um pagável; o caso seguinte
veio de um lote. Defesa nova se mede também em documento com vários boletos.
**Não conferido:** nenhum lote real processado desde a cópia.

## 2026-12-04 — Vencimento com dia e mês trocados na leitura visual

`febraban.py` + `extract_pdf.py` + `read_emails.py` + manifesto, copiados pelo usuário.
`check_deploy_parity.py` 34/34, exit 0. Sem dependência nova e sem tarefa a registrar de novo.

**O que foi ao ar:** releitura dedicada da data quando dia e mês podem se confundir; linha
digitável de tamanho inválido deixa de sumir em silêncio; guia de São Paulo tira o vencimento do
código de barras.
**Origem:** conta 2941 (10/12 gravado como 12/10), corrigida no banco na mesma data.
**SHA-256 conferido** na produção contra o DEV (`8732153393e8` `febraban.py`, `740e3c2fafc1`
`extract_pdf.py`, `2220e4670e66` `read_emails.py`, `2bad8f60d618` manifesto).
**Não conferido:** nenhum documento real processado pela releitura desde a cópia.

## 2026-12-01 (5º) — Eco do fator na reemissão

`read_emails.py` + `febraban.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py`
34/34; SHA-256 conferido na produção contra o DEV (`2178e1b1708a` `febraban.py`, `bf6689764686`
manifesto; o hash do `read_emails.py` não foi impresso, e a paridade o cobre pelo manifesto). Sem
dependência nova e sem tarefa a registrar de novo.

**O que foi ao ar:** a reemissão da dedup não regrava mais o fator 1 dia à frente da data impressa
gravada (`_is_factor_echo`); prorrogação real continua movendo a data.
**Origem:** achado opcional do code review max sobre o deploy anterior.
**Não conferido:** nenhuma 2ª leitura real do mesmo boleto desde a cópia.

## 2026-12-01 (4º) — Fator adiantado pelo emissor

`febraban.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34 e SHA-256
conferido na produção contra o DEV (`f5b57707600f` `febraban.py`, `df1a21220bc9` manifesto). Sem
dependência nova e sem tarefa a registrar de novo.

**O que foi ao ar:** a data impressa prevalece quando está exatamente 1 dia antes do fator do
código de barras e é posterior à emissão.
**Origem:** contas 2838-2841, com vencimento impresso no dia 23 e fator do dia 24; os dados foram
corrigidos no banco na mesma data.
**Não conferido:** nenhum boleto real com esse defeito processado desde a cópia.

## 2026-12-01 (3º) — Runners do leitor, backup, baixa e gatilhos

`run_reader.ps1`, `run_backup.ps1`, `run_baixa.ps1`, `run_gatilhos.ps1` + manifesto, copiados pelo
usuário. `check_deploy_parity.py` 34/34 e SHA-256 conferido na produção contra o DEV
(`60acdf5a373f` leitor, `8f05d58cfaea` backup, `bf31a8290747` baixa, `5115e8e4a176` gatilhos,
`57822c840387` manifesto). `-DryRun` com exit 0: backup (`pg_dump` 18.4, 2.551 objetos no bucket),
baixa (0 contas a baixar, 0 a marcar como vencidas) e gatilhos (7 medidos, 0 falhas, nada gravado).
As tarefas agendadas não precisaram ser registradas de novo.

**O que foi ao ar:** a mesma correção de inicialização da cobrança; no leitor, a detecção passa a
testar a versão de Python pedida (o parâmetro `$Args` chegava vazio).
**Leitor com o wrapper novo:** as agendadas das 14:05 e 14:10 terminaram com exit 0
(`LastTaskResult` 0), com a próxima prevista para 14:15.
**Não conferido:** execução agendada de backup, baixa e gatilhos com os wrappers novos (só
`-DryRun`) e os caminhos de falha na produção.
**Ajuste na mesma data:** o gatilho do backup estava em 01:00 (início em 04/07/2026; causa não
identificada) e o usuário o mudou para 02:00 com `Set-ScheduledTask`; gatilho conferido
(`2026-12-01T02:00:00-03:00`, diário, habilitado).

## 2026-12-01 (2º) — Wrapper da cobrança

`run_cobranca.ps1` + `email_sender.py` (só comentário) + manifesto, copiados pelo usuário.
`check_deploy_parity.py` 34/34 e SHA-256 conferido na produção contra o DEV (`81befb7ec848`
`run_cobranca.ps1`, `2a3476265e15` `email_sender.py`, `23d070782aa4` manifesto).
`run_cobranca.ps1 -DryRun` com exit 0: `SHE-ERP.FDB`, 72 títulos, 7 sem e-mail, 0 operacional.
A tarefa agendada não precisou ser registrada de novo.

**O que foi ao ar:** falta do Python ou falha ao iniciar o processo grava no log e no Event Log e
sai com 1; caminho do script entre aspas.
**Origem:** defeitos achados ao revisar a documentação da cobrança, reproduzidos por teste que
executa o wrapper antes de corrigir.
**Não conferido:** envio real pelo wrapper novo e os caminhos de falha na produção.

## 2026-12-01 — Banco Firebird da cobrança: `SHE-ERP.fdb`

Troca de configuração, sem cópia de código: `FB_DATABASE` passou de `OTIMOTEX.FDB` para
`C:\Sheild\FBird\SHE-ERP.fdb` no `.env` de desenvolvimento e no de produção (este atualizado e
informado pelo usuário).

**Conferência (DEV, somente leitura, servidor Firebird):** os dois bancos tinham Firebird 5.0.4,
ODS 13.1, charset padrão `NONE`, as mesmas contagens de tabelas, views, procedures e triggers e as
mesmas colunas usadas pela cobrança. `FB_USER` e `FB_CHARSET=WIN1252` seguiram valendo. Pela função
de consulta da cobrança, o antigo devolveu 54 títulos (R$ 64.698,53) e o novo, 73
(R$ 115.251,94): 44 em comum com campos idênticos; 10 só no antigo, que no novo constavam como
`PAGO VENCIDO`; 29 só no novo, vencidos em 26/11 e `A VENCER` no antigo. O último pagamento era de
30/11 no antigo e de 01/12 no novo. **A causa da diferença nos 29 não foi identificada.**

**1ª execução em produção (2026-12-01, 10:00 às 10:12) — conferida** pelo log enviado pelo usuário
e, somente leitura, pelo Supabase e pelo Firebird: conexão em `SHE-ERP.FDB`, exit 0, 73 títulos,
25 enviados (R$ 45.951,02, todos vencidos em 26/11, 25 registros distintos em
`cobranca_envios_log`), 41 pulados, 7 `email_ausente` (R$ 13.615,70), 0 erro operacional e aviso de
falha enviado a 2 de 2 representantes. Enviado significa aceito pelo relay, não entregue.

Na reconsulta posterior o Firebird devolveu 72 títulos (R$ 108.776,27): o 249801-F, enviado às
10:03, constava `PRORROGADO` para 26/12, com status atualizado às 10:42. Os outros 24 enviados
seguiam vencidos, com o mesmo valor e vencimento.

**Não conferido:** entrega nas caixas dos destinatários. A causa da diferença nos 29 segue em
aberto.

## 2026-11-30 (2º) — Guia identificada só pelo assunto (11ª cópia)

`read_emails.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34 e SHA-256
conferido na produção contra o DEV (`5556fb31e42d` `read_emails.py`, `0c40f676e9c5` manifesto).
Nenhum erro de leitura registrado no dia até a conferência.

**O que foi ao ar:** a guia retida por causa do assunto deixa de contar como boleto real, e por
isso não descarta mais a fatura de mesmo valor. A correção do `--dry-run` de corpo roda só no DEV.
**Origem:** revisor automático da Vercel no PR, reproduzido antes de corrigir. Entre a 10ª e a
11ª cópia nenhuma guia foi retida em produção.

## 2026-11-30 — Guia federal suspeita retida e conteúdo do CT-e (10ª cópia)

`febraban.py` + `extract_pdf.py` + `read_emails.py` + manifesto, copiados pelo usuário.
`check_deploy_parity.py` 34/34; SHA-256 dos três arquivos conferido na produção contra o DEV
(`13cd2f13cdd9` `read_emails.py`, `14cd8f9278c5` `febraban.py`, `f1e5e2f2a7a8` `extract_pdf.py`).
Até a conferência nenhum erro de leitura foi registrado; nem a retenção nem a gravação de CT-e pelo
leitor tinham sido exercidas.

**O que foi ao ar:** DAS, DARF ou GPS com boleto de banco não vira conta (`guia_suspeita` em
`/erros`); o conteúdo do CT-e da fatura passa a ser gravado.
**Depois da cópia (DEV):** `backfill_cte_content.py` — 37 faturas, 171 gravações, 1 download falho
(objeto ausente dos registros fiscais 1449/1450); 113/113 CT-e de faturas desde 12/08 preenchidos.
**Lição:** a paridade 34/34 não distingue versão nova de antiga quando manifesto e arquivos viajam
juntos — o hash é a prova. Detalhe:
[docs/review/2026-11-30-Features-max.md](../review/2026-11-30-Features-max.md).

## 2026-11-28 (3º) — Fechamento dos achados do review (8ª cópia)

`febraban.py` + `extract_pdf.py` + `read_emails.py` + manifesto, copiados pelo usuário.
`check_deploy_parity.py` 34/34; SHA-256 de `read_emails.py` (`168B10E3…D04CA2`), `extract_pdf.py`
(`CDC1911F…976608`) e do manifesto (`F2876CF2…028B91`) idênticos aos do DEV. O `febraban.py` não
teve o hash impresso: está provado pela paridade contra esse mesmo manifesto.
Execução do Email Reader depois da cópia (28/11, 16:15): exit 0, 1 e-mail novo ("Pagamento de pix",
conta gravada a partir do corpo) e 44 duplicados.
Primeiro anexo pela versão nova (28/11, 16:25): exit 0, conta 2768, objeto no bucket com o nome
original (30.229 bytes, igual ao tamanho do vínculo), conferido por leitura. Só o caminho de nome
livre foi exercido: recusa por nome ocupado e objeto reaproveitado seguem sem uso em produção.
A conta 2768 (vencida em 12/11, fornecedor sk 1) foi conferida pelo Ricardo como correta.

**O que foi ao ar:** leitura da recusa de envio não interrompe o anexo; objeto reaproveitado é
recriado se faltar quando a conta é vinculada; linha de arrecadação depois de número longo é
detectada, exigindo os cinco DVs. As correções da purga, dos reprocessadores e da varredura rodam
só no DEV, e a de `/emails` saiu pela Vercel no PR #274. Detalhe:
[docs/review/2026-11-28-Features-max-2.md](../review/2026-11-28-Features-max-2.md).

## 2026-11-28 (2º) — Anexo não publicado e nível do aviso de janela (7ª cópia)

`read_emails.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34 e SHA-256
idêntico ao do DEV (`205E0135…BDCED`, `8E8418DB…CBAFC4`). Falta conferir uma execução do Email
Reader com e-mail com anexo.

**O que foi ao ar:** e-mail ignorado pela conversa da cobrança deixa `attachment_names` vazio e
lista os nomes em "Observações"; recuar só a margem de um dia na janela de leitura sai como INFO.
O histórico foi alinhado pela migration 155.

## 2026-11-28 — Anexo sem sobrescrita e datas no registro do Vision (6ª cópia)

`read_emails.py` + `extract_pdf.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py`
34/34 e SHA-256 idêntico ao do DEV (`0428025A…2AF57CF`, `C84FEA5E…3349B5F`, `CE881436…601C625C`).
Primeira execução registrada após a cópia (28/11, 12:23): exit 0, sem e-mail novo. O envio de
anexo pela versão nova ainda não foi exercido.

**O que foi ao ar:** o upload de anexo deixa de sobrescrever objeto existente (nome ocupado por
outro conteúdo gera nome com hash, e todos os anexos são publicados antes da extração); no registro
lido pelo Vision, guia mantém a data-limite, o Beneficiário Final volta a valer e a troca pela data
impressa gera nota. Detalhe:
[docs/review/2026-11-28-Features-max.md](../review/2026-11-28-Features-max.md).

## 2026-11-27 (2º) — Extração: sem contingência por regex (5ª cópia)

`febraban.py` + `extract_pdf.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34
e SHA-256 idêntico ao do DEV (`5F4654E0…7FEB5F76`, `E63CA642…E967B60B`, `AFCA04E0…3A45A1D6`).

**O que foi ao ar:** falha de leitura do texto vai ao Vision e, falhando, fica em `/erros`; o código
impresso no texto entra no registro do Vision só com o valor confirmando; no boleto bancário, o
fator vence a data presumida; no `.docx` com pagável no texto, a imagem embutida deixa de ser lida
(removidos os usos publicados na 3ª cópia, que podiam criar conta de imagem alheia). Detalhe:
[docs/review/2026-11-27-Features-max.md](../review/2026-11-27-Features-max.md).

## 2026-11-27 — Extração: valor da contingência só de total rotulado (4ª cópia)

`extract_pdf.py` + manifesto, copiados pelo usuário. `check_deploy_parity.py` 34/34 e SHA-256
idêntico ao do DEV (`CC329A85…722F10` e `1AE98038…ED7ACD`), o que também encerra a conferência
pendente da 3ª cópia. Comportamento substituído pela 5ª cópia.

## 2026-11-26 — Extração: contingência por regex, releitura de JSON e linha digitável quebrada

**Origem:** conta 2678 — o modelo devolveu JSON inválido e a contingência por regex gravou R$ 1,00
(o "001" de "001-9") num boleto de R$ 716,14. A conta está corrigida no banco (conferida em 26/11).

**Cópias** (feitas pelo usuário):
1. `extract_pdf.py` + manifesto: releitura do JSON no caminho de texto e valor pelo código de barras.
2. `febraban.py` + `extract_pdf.py` + manifesto: releitura também no Vision, nota de recusa, código
   recuperado pelo Vision disputando o valor e escolha do bloco na linha quebrada.
3. `extract_pdf.py` + manifesto: `.docx` sem valor tenta a imagem embutida. Paridade 34/34 exibida; **SHA-256 não conferido.**

**Verificação:** cópias 1 e 2 com `check_deploy_parity.py` 34/34 e SHA-256 idêntico ao do DEV. Na
3ª, a paridade sozinha não prova que o manifesto novo chegou: o esperado é `extract_pdf.py`
`86D99068…064193` e `deploy-manifest.json` `C11FCA51…D87873`.
Medição nos 2.380 PDFs do bucket (3.126 textos, 25 PDFs ilegíveis): 0 diferença na linha digitável
extraída; 1.028 de 1.028 códigos com DV válido adotados. Detalhe:
[docs/review/2026-11-26-Features-max.md](../review/2026-11-26-Features-max.md).

## 2026-11-24 (2º) — Email Reader: alerta ativo, exceção isolada, imagem decorativa e `duplicidade`

**O que foi ao ar** (as quatro ressalvas do relatório do incidente de 18 a 21/11):
- **Alerta ativo por e-mail** (`reader_alert.py`, arquivo novo): e-mail adiado no run e parado há
  60 min ou mais avisa os destinatários de `READER_ALERT_TO`, no máximo um aviso a cada 6 h. O
  leitor ignora o próprio alerta e as respostas a ele.
- **Exceção ao tratar um e-mail** vira `falha` + `processamento_erro` daquele e-mail
  (`_on_uid_crash`); o run segue para o próximo.
- **Imagem sem dado financeiro** não gera `sem_valor` quando outro anexo do e-mail respondeu.
- **Assunto de NF-e + anexo que casou conta por dedup** sai `duplicidade`, não `ignorado`
  (migration 154 já aplicada para o e-mail 3865).

**Arquivos:** `email_sender.py` (cobrança, compartilhado), `reader_alert.py` (novo), `read_emails.py`,
`deploy-manifest.json`, nesta ordem. Sem dependência nova nem `setup-task.ps1`. **Com `.env`:**
`READER_ALERT_TO` é o interruptor do alerta.

**Verificação:**
- No DEV: `pytest` 2304 passed; 94 mutantes mortos; refactor do laço provado por A/B sobre 403
  e-mails reais (0 diferenças); `--dry-run` contra a caixa e o banco reais, sem avisos.
- Review max, **depois** da cópia: [docs/review/2026-11-24-Features-max.md](../review/2026-11-24-Features-max.md)
  — nenhum achado no código de produção; as duas correções foram só em teste, então nenhum
  arquivo de deploy mudou e a paridade 34/34 segue valendo (`pytest` 2321 passed).
- Em produção (2026-11-24, cópia feita pelo usuário): `check_deploy_parity.py` → **34/34**, 0
  faltando, 0 divergentes, 0 extras, "Produção em paridade com o repositório". A validação
  funcional imprimiu `[ALERTA-LEITOR] True True True []`.
- 🔴 **O alerta ficou DESLIGADO nesta cópia:** a lista vazia no fim da validação e a mensagem do
  `reader_alert.py --test` ("READER_ALERT_TO vazio ou ausente no .env — o alerta está DESLIGADO")
  mostram que a variável não foi definida no `.env` de produção. As outras três correções valem
  desde já; o alerta, só depois da variável e de um `--test` com exit 0.
- ✅ **Ligado no mesmo dia:** `READER_ALERT_TO` criada no `.env` de produção; `reader_alert.py --test`
  → "teste enviado a 1 de 1 destinatário(s)", exit 0, e o e-mail de teste chegou ao destinatário.

**Lição:** paridade 34/34 prova que os ARQUIVOS chegaram, não que o recurso está ligado — o
interruptor mora no `.env`, que o manifesto não cobre. Quem acusou foi o comando de validação, que
imprime o valor lido do ambiente, e o `--test`, que exercita o canal. Recurso que depende de
variável nova precisa de uma validação que a LEIA, não só de hash de arquivo.

## 2026-11-24 — Email Reader: um anexo de imagem não para mais a fila

**O que foi ao ar:**
- O `media_type` da imagem enviada ao Vision sai dos BYTES (`_sniff_image_media_type`), não da
  extensão. Conteúdo que não é PNG/JPEG/GIF/WebP é recusado localmente, sem chamada à API.
- Recusa de DOCUMENTO pela API (413, ou 400 que aponta o bloco enviado) vira falha daquele anexo;
  os demais anexos do e-mail seguem. Todo outro erro da API continua sendo indisponibilidade. A
  heurística por substring saiu: nome de arquivo com `billing`/`quota` ligava o breaker.
- Sonda de saúde (`api_health_probe`): com a API respondendo, só o e-mail que falhou é adiado;
  após 6 falhas confirmadas ele é lido em modo tolerante.
- Todo e-mail adiado deixa uma linha `erro_api`, e a janela `SINCE` se estende até o pendente
  mais antigo (piso de 15 dias). Exit 3 sempre que há adiado.
- O motivo real da falha de extração passa a aparecer em `/erros`.

Caso de origem (18 a 21/11): um `.png` que era WebP parou a fila de financeiros por dois dias e 14
e-mails saíram da janela sem registro. Detalhe e medições em
[docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md).

**Arquivos:** `extract_pdf.py`, `read_emails.py`, `deploy-manifest.json` (nesta ordem). Sem
migration, `.env`, dependência nova ou `setup-task.ps1`.

**Verificação:**
- No DEV: `pytest` 2227 passed (72 novos); 48 mutantes mortos; sonda exercitada contra a API real;
  leitor alterado rodado em `--dry-run` contra a caixa e o banco reais, sem avisos.
- Recuperação pelo DEV antes do deploy: `read_emails.py --days 7` processou os 14 e-mails (contas
  2643 e 2644, 16 documentos fiscais); `check_inbox_coverage.py --days 10` foi de 14 ausentes a 0.
- Em produção (2026-11-24, cópia feita pelo usuário): a validação funcional imprimiu
  `image/gif True True True`; `check_deploy_parity.py` → **33/33**, 0 faltando, 0 divergentes, 0
  extras, "Produção em paridade com o repositório".
- ⏳ Não exercitado em produção: o isolamento e a quarentena só disparam na próxima falha de API
  de um e-mail. A leitura pelo conteúdo dispara no próximo anexo de imagem com extensão errada
  (a Sevenlog envia um por semana).

**Lição:** e-mail que o pipeline não leu não deixa rastro no banco — `email_control` não tem linha
para ele. A perda só apareceu comparando a caixa com o controle; essa comparação agora é um script
(`scripts/check_inbox_coverage.py`). O risco estava anotado desde o review de 2026-09-29 como "fora
do delta, sem ocorrência": risco conhecido de fila parada merece trava, não anotação.

## 2026-11-23 — Extração: regra ALURA (NF de produto + NF de serviço do e-mail mensal)

**O que foi ao ar:** fallback `try_extract_alura_fiscal` em `process_message` + módulo novo
`alura_fiscal.py`. O e-mail "Fatura Alura" passa a gerar duas contas pagas (DANFE e NFS-e), cada
valor conferido contra uma 2ª fonte; dedup própria fail-closed. Detalhe em
[docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md) (§ Regra ALURA).

**Arquivos:** `alura_fiscal.py` (NOVO, depende de `fiscal_key.py`), `read_emails.py`,
`deploy-manifest.json`. Sem migration, `.env` ou dependência nova.

**Verificação:**
- No DEV: `pytest` 2155 passed; review max com mutantes (fail-closed da dedup e guarda
  `pure_nfe`/`alura_handled`) — [docs/review/2026-11-23-Features-max.md](../review/2026-11-23-Features-max.md).
  PR #270, SonarCloud e cobertura verdes.
- Em produção (2026-11-23, cópia feita pelo usuário): `check_deploy_parity.py` → **33/33**, 0
  faltando, 0 divergentes, 0 extras, "Produção em paridade com o repositório"; `alura_fiscal.py`
  listado como OK.
- ⏳ Não exercitado com e-mail real em produção: a regra só dispara na próxima fatura Alura.

## 2026-11-17 (2º) — Extração: ajustes do aviso COMBINADO (code review max)

**O que foi ao ar:**
- Espaços (inclusive NBSP) são colapsados ANTES do strip de acento: "Último aviso" deixava de
  casar porque o strip descartava o NBSP e colava as palavras.
- Ordinal numérico exige o marcador COLADO ao número (`1º`, `2ª`, `1.º`, `2a.`, `1ºaviso`): "Pedido 5
  o aviso" (artigo) deixa de casar. Ordinais por extenso vão até "décimo".
- Tag de log `[IGN lembrete]` → `[IGN lembrete/aviso]`.
- Mantido por decisão do usuário: a reiteração segue `ignorado` mesmo sem conta da 1ª emissão (0
  casos no histórico; recuperável por `reprocess_message.py`).

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Sem migration, `.env` ou dependência nova.

**Verificação:**
- No DEV: `pytest` 2118 passed; 4 mutantes (um por ajuste) mortos; sobre os 3.585 assuntos reais o
  regex novo casa os MESMOS 3 e-mails do anterior (3628, 3164, 2262).
- Em produção (2026-11-17, cópia feita pelo usuário): `check_deploy_parity.py` → **32/32**, 0
  faltando, 0 divergentes, 0 extras, "Produção em paridade com o repositório"; SHA-256 do
  `read_emails.py` igual ao do repositório (`94D7A615…03708006`).

## 2026-11-17 — Extração: aviso COMBINADO ignorado antes do download

**O que foi ao ar:**
- `subject_is_reminder` passa a casar, além de "lembrete", "aviso" + qualificador que prova que não
  há dívida nova: reiteração ordinal ("Primeiro/Último aviso", "1º aviso", "Aviso final") e aviso
  pós-pagamento ("aviso de recebimento/baixa/liquidação/quitação/crédito/compensação").
- "aviso" sozinho segue fora — "Aviso de vencimento" e "Aviso de Atraso" já foram a única fonte de
  contas pagas (PEGAMIL, CATAGUASES, HB 1792).
- Caso de origem: conta 2499 (Smart Web), reemissão com juros da fatura 18689 (conta 2278). A conta
  foi removida e o e-mail 3628 reclassificado para `ignorado`.

Detalhe em [docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md).

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Sem migration, `.env` ou dependência nova.

**Verificação:**
- No DEV: `pytest` 2118 passed; mutante (ramo do aviso removido) morto por 3 testes.
- Regressão nos 3.579 assuntos reais: o filtro pega só 3 e-mails (a 2499 e dois phishing já
  ignorados); nenhuma conta legítima afetada.
- Em produção (2026-11-17, cópia feita pelo usuário): `check_deploy_parity.py` → **32/32**, 0
  faltando, 0 divergentes, 0 extras; SHA-256 do `read_emails.py` igual ao do repositório
  (`171A5E64…C8A2F4F`); smoke test de `subject_is_reminder` no Python de produção → 9/9 (5 avisos
  descartados, 4 avisos legítimos preservados); tarefa disparada à mão às 09:16 → `LastTaskResult`
  0, sem Traceback no log; no banco, processamento seguindo após o deploy (09:55) e 0 conta de
  aviso criada no dia.

## 2026-11-10 — Extração: chave PIX confirmada pelo cadastro e NF curta do corpo

**O que foi ao ar:**
- A chave PIX com nome rotulado volta a identificar o fornecedor só quando o cadastro confirma que o
  CPF já é dele (`_confirmed_pix_key_cpf`; conta 1677, advogado pago na própria chave). O CPF de um
  terceiro nunca chega à RPC.
- A marca PIX passa a valer também depois do número.
- Todos os CPFs do corpo são avaliados.
- Seguiu junto, porque a cópia de 11-09 não cobria: o nº curto de nota no corpo ("NF 57") e a
  consulta da família exata em `unique_invoice_number`.

Detalhe em [docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md).

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Migrations 152 e 153 já aplicadas na base
compartilhada. Sem `.env` ou dependência nova.

**Verificação:**
- No DEV: `pytest` 2110 passed e 5 de 5 mutantes mortos.
- Regressão nos 2.011 corpos reais: 0 mudanças de identidade.
- Review max: [docs/review/2026-11-10-Features-max.md](../review/2026-11-10-Features-max.md).
- Em produção: cópia feita pelo usuário; `check_deploy_parity.py` → **32/32**, 0 faltando, 0
  divergentes, 0 extras; SHA-256 do `read_emails.py` em produção igual ao do repositório
  (`C0E6BC53…3235B1ED7`).

**Lição:** o manifesto foi regravado às 17:12 de 11-09, depois da cópia registrada naquele dia, e
nenhum documento dizia que havia deploy pendente. Mudança no reader que chega depois da cópia entra
como pendência no `progress.md` no mesmo ciclo.

## 2026-11-09 — Extração: CPF de chave PIX não identifica o fornecedor

**O que foi ao ar:** no corpo do e-mail, "Pix CPF" com nome rotulado ou CNPJ deixa de ser a identidade do
fornecedor (`_is_pix_key_cpf`). Origem: e-mails 3390-3392, em que o CPF do mecânico juntou RDR, TURBO DRIVE e
ELG num cadastro só e a TURBO DRIVE virou `duplicidade`. Detalhe em
[docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md).

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Migration 151 já aplicada na base compartilhada; a conta
da TURBO DRIVE (2396) nasceu do reprocesso do e-mail 3391, rodado do DEV. Sem `.env` ou dependência nova.

**Verificação:** no DEV, `pytest` 2081 passed, mutante morto (5 vermelhos). Em produção, cópia feita pelo
usuário (recopiada uma vez): SHA-256 do manifesto igual ao do repositório, `check_deploy_parity.py` → **32/32**,
exit 0, e o teste funcional devolveu `('X', None, None)` para "Fornecedor: X / Pix CPF: …". Depois da cópia,
nenhuma conta do corpo com "Pix CPF" além das já corrigidas (2374, 2396).

**Lição:** o CPF é o passo da RPC que roda **depois do CNPJ não casado e antes do nome** — um identificador
de terceiro gravado num cadastro passa a capturar contas de fornecedores novos, e a dedup por valor + vencimento
transforma a captura em perda silenciosa.

## 2026-11-05 — Pipeline: cobrança, pedido interno, reembolso e citação de honorários

**O que foi ao ar:** resposta à nossa cobrança não vira conta; pedido interno com anexo que só comprova
gera a conta pelo corpo; a cadeia do Dr. Ricardo grava no cadastro dele com vencimento no dia do recebimento;
e-mail que cita honorários ou vem do Dr. Ricardo sempre gera conta, senão vira `falha` em `/erros`
(`_forces_account`). Detalhe em [docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md).

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Migrations 148 e 149 já aplicadas na base
compartilhada. Sem `.env` ou dependência nova. Os ajustes em `scripts/` não vão para produção.

**Verificação:** no DEV, `pytest` 2072 passed, 38 mutantes mortos. Review max:
[docs/review/2026-11-05-Features-max.md](../review/2026-11-05-Features-max.md). Em produção, cópia feita pelo
usuário: `check_deploy_parity.py` → **32/32**; SHA-256 do `read_emails.py` igual ao do repositório; tarefa
com `LastTaskResult` 0 às 11:20. Nenhum erro em `email_processing_errors` nas 3 horas anteriores à conferência.
A conferência achou a conta 2343 (R$ 2.987,25), gravada às 10:42 pela versão ANTERIOR a partir de "RES: COBRANÇA
OTIMOTEX TECIDO": era o valor de um título a receber. A versão nova ignora o mesmo corpo. Cancelada pela migration 150.

**Lição:** produção não tem Flask, e a instrução de reiniciá-lo estava errada: a tarefa lê o arquivo a cada
run. E paridade 32/32 só prova que arquivos e manifesto concordam entre si: uma cópia antiga dos dois também
passa, por isso a versão se confere pelo hash contra o repositório. Depois do deploy, olhe o que a versão
anterior gravou entre o último commit e a cópia: foi assim que a 2343 apareceu.

## 2026-10-17 — Extração: guia de tributo sem código entra no tier 2b

**O que foi ao ar:** a guia do FGTS Digital (conta 2034) é uma IMAGEM na pág. 1; as demais páginas
são o relatório de detalhe (só totais, sem vencimento nem favorecido). O texto passava de 80
caracteres, ia como `pdf_text` e gravava vencimento = data da extração, com fornecedor na OTIMOTEX
(sk 1). Em `extract_pdf.py`, `_text_read_incomplete` passa a tratar `document_type == 'tributo'`
sem barcode como a guia de arrecadação: marca "Vencimento ausente" **e** nenhuma data determinística
no texto ⇒ Vision. Só tributo — fatura ou nota sem data segue no texto.

**Arquivos:** `extract_pdf.py`, `deploy-manifest.json`. Sem migration, `.env` ou dependência nova.

**Verificação:** no DEV, `pytest` 1966 passed (+1), mutante vermelho (remover a condição derruba os
2 testes de tributo), `npm run lint` e `typecheck` OK. Nos PDFs reais do cache: o FGTS de
2026-10-16 (texto sem data) dispara o tier 2b; o de 2026-07-16 (data no texto) não. Review light:
[docs/review/2026-10-17-Features-light.md](../review/2026-10-17-Features-light.md). Deploy em
produção feito pelo usuário (PR #266); validação `tributo: True` e `check_deploy_parity.py` →
**32/32 conferem, 0 faltando, 0 divergentes, 0 extras**.

**Lição:** teste da função pura não prova o call site — o caso foi coberto também por
`_extract_records`. A resposta real do Vision para a guia segue não exercitada (custa API).

## 2026-10-06 — Extração: guia de arrecadação impressa pelo navegador como imagem

**O que foi ao ar** (PR #264): correção do vencimento da guia DAMSP/ISS da
conta 1863, gravada com a data da extração (05/10) em vez da impressa (13/10). O PDF era um
"Salvar como PDF" do Chrome com a guia em imagem; o único texto era a moldura do navegador, que
passava no limiar de 80 caracteres e mandava o PDF ao caminho de texto. Em `extract_pdf.py`:

- moldura do navegador (data/hora, URL, contador de página) fora da medição de texto ⇒ Vision;
- tier 2b: guia de arrecadação com vencimento presumido **e sem data no texto** ⇒ Vision;
- código de arrecadação com DV geral refutado no visual é descartado e relido pela leitura
  dedicada da linha de 48 (adotado só se o valor embutido bater), nas 3 fontes visuais;
- a marca "Vencimento ausente" sai quando a data é lida do documento.

Detalhe: [docs/knowledge/pipeline-extracao.md](../knowledge/pipeline-extracao.md) § "Guia impressa
pelo NAVEGADOR como imagem".

**Arquivos:** `extract_pdf.py`, `deploy-manifest.json`. Sem migration, `.env` ou dependência nova.

**Verificação:** no DEV, `pytest` 1964 passed (`tests/test_browser_print_guia.py`, 13 mutantes
vermelhos), manifesto regravado (`--update`) e o PDF real da 1863 reextraído: `pdf_vision`,
2026-10-13, R$ 79,66, código idêntico ao gravado. Deploy em produção feito pelo usuário;
`check_deploy_parity.py` em produção → **32/32 conferem, 0 faltando, 0 divergentes, 0 extras**.
A conta 1863 foi corrigida manualmente pelo usuário no app.

**Lição:** o limiar de "PDF tem texto" media caracteres, não conteúdo — a moldura que o navegador
imprime em toda página basta para enganá-lo. E o tier 2 só olhava o VALOR: numa guia de
arrecadação o valor sai do código, que não carrega data, então a ausência do vencimento passava
despercebida.

## 2026-10-03 — Cobrança: query com as colunas renomeadas das views

**O que foi ao ar** (PR #262, merge `c2e14d2`): a query de `db_firebird.py` passou a usar as
colunas sem o prefixo `FIN_` (`CLI_GP_NO`, `TITULO`, `VCT_DATA`, `VDUP`, `CLI_NO`, `CLI_EMAIL`,
`VEN_EMAIL`, `EMP_NO`) e o status em `FIN_STATUS_NO` (antes `FIN_STF_NO`), nas duas views
(`VW_PSQ_FIN_REC_BAN` e `_004`). Filtros, grupos excluídos, aliases e ordenação inalterados — o
contrato com o Python (8 colunas, `DOCUMENT_ID`…`EMAIL_SUBJECT`) é o mesmo.

**Arquivos:** `db_firebird.py`, `deploy-manifest.json`. Sem migration, `.env` ou dependência nova.

**Verificação:** query fornecida e testada pelo usuário contra o Firebird; deploy em produção feito
pelo usuário. No DEV: `tests/test_db_firebird.py` 9/9 e manifesto regravado (`--update`). Em
produção, `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0 divergentes, 0 extras**.

**1ª execução real** (2026-10-03, 10:01–10:09 BRT): `LastTaskResult = 0` no Agendador (print do
usuário). No Supabase (consulta read-only): **27** envios em `cobranca_envios_log` e **11** linhas
em `cobranca_erros_log` — 7 `email_ausente` e 4 `email_invalido` (`@gamil.com` ×3, `@yahoo.br`),
**0 operacionais** e nenhum título repetido. Vencimentos entre 26/09 e 30/09, dentro da janela de 7
dias; assuntos `COBRANÇA LEBIANCO` / `COBRANÇA OTIMOTEX TECIDO` (`EMP_NO` lido). Volume no patamar
dos dias anteriores (38 títulos × 40 em 02/10 e 47 em 01/10). ⚠️ A exclusão dos 6 grupos não é
observável pelos logs — o grupo não é gravado.

**Lição:** coluna de view renomeada no Firebird derruba a query inteira — com `UNION ALL`, basta
uma das duas views divergir para nenhuma cobrança sair no dia. Mudança de schema das views exige
o deploy da query no mesmo momento.

## 2026-09-30 (noite) — Cobrança: remetente no domínio do Return Path

**O que foi ao ar** (PR #261, merge `669a400`): `email_sender.py` lê o remetente de
`SMTP_FROM_ADDR` (`.env`) e, quando ele difere do e-mail da `company`, envia
`Reply-To: financeiro@otimotex.com.br`. Valor malformado falha o lote antes de conectar.

**Por quê:** com `From: financeiro@otimotex.com.br`, o SMTP Locaweb reescrevia **From, Return-Path
e DKIM** para `@smtplw-12.com` — mesmo com o Return Path `envio.otimotex.com.br` "Verificado" desde
2026-09-01 e o endereço "Confirmado" no painel. Diagnóstico pelos cabeçalhos recebidos; recadastrar
o Return Path não mudou nada; o **suporte Locaweb confirmou** que o From tem de estar em
`@envio.otimotex.com.br`. O `Reply-To` é obrigatório: o MX de `envio` é o bounce da Locaweb
(`saasbounce*.correio.biz`), então a resposta do cliente se perderia em silêncio.

**Arquivos:** `email_sender.py`, `deploy-manifest.json` + **linha nova no `.env` de produção**
(`SMTP_FROM_ADDR=financeiro@envio.otimotex.com.br`). Sem migration nem dependência nova.

**Verificação:** envio de teste do DEV às 12:22 chegou como `OTIMOTEX TECIDOS
<financeiro@envio.otimotex.com.br>`. Em produção, `check_deploy_parity.py` → **32/32 conferem, 0
faltando, 0 divergentes, 0 extras** (cobre também o `send_core.py` da entrada abaixo); `.env`
atualizado pelo usuário. ✅ **Validado em produção:** e-mail real da execução de
**2026-10-02 10:12** (título 252949-A) chegou com From `financeiro@envio.otimotex.com.br`, sem
reescrita para `@smtplw-12.com`; validação confirmada pelo usuário.

**Lição:** painel e DNS "Autenticado" não provam o envio — só os **cabeçalhos recebidos** provam. A
paridade também não cobre o `.env`: variável nova de produção precisa de conferência própria.

## 2026-09-30 (tarde) — Cobrança: domínio com o `com.` esquecido

**O que foi ao ar** (PR #261, merge `669a400`): `send_core.suggest_domain_fix` passou a
tratar como erro de digitação o domínio de provedor gratuito sem o `com.` (`yahoo.br` →
`yahoo.com.br`; `gmail.br` → `gmail.com`), só com o rótulo do provedor EXATO. Achado no próprio
`--dry-run` de validação do PR #260: o título **244621-D** (`lidercouros@yahoo.br`) seria enviado e
voltaria como devolução, com o run dizendo "enviado".

**Arquivos:** `send_core.py`, `deploy-manifest.json`. Sem migration, `.env` ou dependência nova.

**Verificação em produção** (print do usuário): `validate_email('lidercouros@yahoo.br')` →
`(False, '… (o correto seria @yahoo.com.br?)')`. Paridade: 32/32 na conferência da entrada acima.

## 2026-09-30 — Leitura adia com API fora, prazo legal de guia e cobrança mais segura

**O que foi ao ar** (PR #260, merge `16b12bf`; review max em
[docs/review/2026-09-29-Features-max.md](../review/2026-09-29-Features-max.md)):

- **Email Reader:** com a API Anthropic recusando, os e-mails financeiros são **adiados** (sem
  registro, voltam no próximo run) em vez de a fila parar; o CLI sai com **exit 3** e o
  `run_reader.ps1` grava Event Log **1002** com o motivo literal; `erro_api` uma vez por e-mail e
  limpo ao concluir; `faulthandler` só no `__main__`.
- **Guia de tributo:** o fator do barcode nunca empurra o vencimento para depois do "Pagar até"
  (conta 1757), inclusive quando só o assunto reclassifica o documento.
- **Cobrança:** uma linha por título (preferindo o e-mail válido), domínio digitado errado vira
  `email_invalido`, aviso de falha só a CC de `otimotex.com.br`/`lebianco.com.br`.

**Arquivos:** `read_emails.py`, `febraban.py`, `extract_pdf.py`, `run_reader.ps1`,
`db_firebird.py`, `failure_notify.py`, `run.py`, `send_core.py`, `deploy-manifest.json`. Sem
migration, sem `.env` novo, sem dependência nova, sem re-registro de tarefa. O aviso novo de
`/emails` saiu pela Vercel com o merge.

**Verificação em produção** (print do usuário, 2026-09-30 ~09:54): `check_deploy_parity.py` →
**32/32 conferem, 0 faltando, 0 divergentes, 0 extras**; hash do manifesto
`618DAF63…E9E8BB2`, idêntico ao de `main`. **11 sondas funcionais `True`** (exit 3 definido,
`erro_api` uma vez, API fora adia o lote, import sem crash log, prazo da guia no extrator, na
gravação e na reclassificação pelo assunto, boleto segue o fator, `@gemail.com` barrado, aviso só a
vendedor, título único) e `$EXIT_API_UNAVAILABLE = 3` presente no `run_reader.ps1`. No banco
(consulta read-only, 09:52): leitor gravando normalmente após a cópia, com `extraído` às 09h e
nenhum `erro_api` novo.

**Cobrança em produção** (`run.py --dry-run`, 09:55 e 09:57, log `cobranca_vencidos.log`):
`Firebird: 1 linha(s) duplicada(s) por título descartada(s)` e **245821-D uma vez só** (em 29/09 saiu
duas vezes); **251796-A** (`@gemail.com`) e **252108-A** (`@gamil.com`, caso novo, não visto no
desenvolvimento) viraram erro com a sugestão `@gmail.com`. Resumo: **total=162 · enviaria=147 ·
erros=15** (sem e-mail/inválido), **0 operacionais**; todos os CC são dos domínios de vendedor. O
total maior que o de 29/09 (80) é dado — a query não mudou neste deploy, e a dedup só reduz.

**Email Reader em produção** (`logsalidacao-deploy-20260930-095922.txt`): `LastTaskResult = 0`
na execução de 09:55:55 e log do dia terminando em `===== Fim OK (exit: 0) =====` (0 novos, 40
duplicados). 3ª execução do `--dry-run` idêntica às anteriores, `exit code: 0`. **Validação encerrada.**

⚠️ **Acentos quebrados no `.txt` de validação são só da CAPTURA** (`py ... 2>&1 | Out-File`: o
PowerShell decodifica o stderr do Python pela página de código do console). O `cobranca_vencidos.log`
gravado pelo próprio script está correto. Para capturar limpo, antes do comando:
`$env:PYTHONIOENCODING='utf-8'; [Console]::OutputEncoding=[Text.Encoding]::UTF8`.

**Lição:** sondar pela **função**, não pelo símbolo — a sonda 4 (`_CRASH_LOG is None`) só é `True`
com o código novo, porque a versão antiga também definia `_CRASH_LOG`, só que como caminho.

**Sinais a observar no dado:** numa próxima recusa da API, o Agendador mostra `0x3` (não `0x0`) e
`/erros` recebe **uma** linha `erro_api` por e-mail; nenhuma guia nova com `due_date` posterior ao
"Pagar até"; no `--dry-run` da cobrança, `245821-D`/`246580-D` aparecem **uma** vez.

## 2026-09-29 — Cobrança de vencidos: query migrada para as colunas `FIN_*` das views

**O que foi ao ar** (PR #259, merge `be0e5cf`). A query Firebird de `db_firebird.py` foi substituída
pela versão do usuário: as duas views (`VW_PSQ_FIN_REC_BAN` e `_004`) passaram a ser lidas pelas
colunas `FIN_*` (`FIN_TITULO`, `FIN_VCT_DATA`, `FIN_VDUP`, `FIN_CLI_NO`, `FIN_CLI_EMAIL`,
`FIN_VEN_EMAIL`, `FIN_EMP_NO`, `FIN_STF_NO`, `FIN_CLI_GP_NO`). A existência das colunas nas duas
views foi confirmada pelo usuário. Filtros de negócio **inalterados** — mesma janela de 7 dias e
os mesmos 6 grupos excluídos com `COALESCE` (a correção de 2026-09-28 foi preservada).

**Mudança de forma:** a query devolve uma **1ª coluna nova** (`FIN_CLI_GP_NO`), então a linha tem
8 posições. O desempacotamento foi ajustado para descartá-la: com 7 variáveis, toda execução
levantaria `ValueError` na primeira linha. A ordenação ficou em `ORDER BY 2` (`DOCUMENT_ID`),
equivalente à anterior.

**Arquivos:** `db_firebird.py`, `deploy-manifest.json`. Sem `.env` novo, sem dependência nova, sem
re-registro de tarefa, sem migration. O teste novo (`tests/test_db_firebird.py`) não vai para
produção.

**Lição do PR:** o SonarCloud reprovou a 1ª rodada por **cobertura 0% no código novo** — os testes
da cobrança substituem `fetch_titulos_vencidos` por mock, então nenhum executava a leitura da
linha. `tests/test_db_firebird.py` executa a função de topo com driver Firebird falso (validado por
mutante: leitura de 7 posições → 4 falhas).

**Verificação em produção** (print do usuário, 2026-09-29): `check_deploy_parity.py` → **32/32
conferem, 0 faltando, 0 divergentes, 0 extras**. `run.py --dry-run` → **total=65 · enviados=58 ·
pulados=0 · erros=7** (todos "sem e-mail/inválido", 0 operacionais), com a lista em ordem crescente
de `DOCUMENT_ID` (`ORDER BY 2` efetivo). A query nas colunas `FIN_*` executou sem erro nas duas
views.

⚠️ **65 × 101 de ontem não é regressão medível:** a janela de 7 dias andou um dia e títulos
quitados saem do `VENCIDO` — são populações diferentes.

⚠️ **O título `246580-D` aparece DUAS vezes no dry-run** (mesmo destinatário). No envio real não
gera e-mail duplicado: `already_sent` é consultado por linha e a 1ª ocorrência já grava em
`cobranca_envios_log` (UNIQUE em `document_id`), então a 2ª vira `pulado`. A origem da duplicata
(mesmo título nas duas views do `UNION ALL`, ou duas linhas na mesma view) não foi investigada.

## 2026-09-28 — Cobrança de vencidos: cliente sem grupo econômico voltava a ficar de fora

**O que foi ao ar** (PR #257, merge `25d502a`). Os 6 filtros de exclusão por grupo da query Firebird (`db_firebird.py`, nos
dois blocos do `UNION ALL`) passaram de `PK.CD_GP_NO <> '...'` para
`COALESCE(PK.CD_GP_NO,'') <> '...'`. Com `CD_GP_NO` nulo, `NULL <> 'X'` é UNKNOWN e o `WHERE`
descartava a linha: **todo cliente sem grupo econômico deixava de ser cobrado, sem erro e sem
linha em `/cobranca/erros`**. O defeito nasceu no deploy de 2026-08-31 (troca de `CD_ID` por
`CD_GP_NO`).

**Arquivos:** `db_firebird.py`, `deploy-manifest.json`. Sem `.env` novo, sem dependência nova, sem
re-registro de tarefa, sem migration.

**Efeito esperado na 1ª execução:** os títulos vencidos nos últimos 7 dias de clientes sem grupo
entram de uma vez — nunca estiveram em `cobranca_envios_log`, então todos recebem e-mail.

**Verificação em produção** (print do usuário, 2026-09-28): `check_deploy_parity.py` → **32/32
conferem, 0 faltando, 0 divergentes, 0 extras** — o `read_emails.py` pendente foi copiado junto e
também confere. `run.py --dry-run` → **total=101 · enviados=93 · pulados=0 · erros=8** (todos
"sem e-mail/inválido", 0 operacionais), contra **18** no dry-run de 2026-08-31.

⚠️ **O dry-run NÃO prova a correção sozinho:** ele não consulta `cobranca_envios_log`
(`already_sent` só roda fora do dry-run), então `pulados=0` e os 93 "enviados" incluem títulos já
cobrados em dias anteriores — o envio real será menor. E 101 × 18 compara dias diferentes. A prova
direta é a contagem de `CD_GP_NO IS NULL` nas duas views.

**Prova direta** (2026-09-28, janela de 7 dias): `CD_GP_NO IS NULL` → **6** em
`VW_PSQ_FIN_REC_BAN` + **78** em `VW_PSQ_FIN_REC_BAN_004` = **84 de 101** títulos. Os 17 restantes
batem com o patamar de 18 medido em 2026-08-31 — **a queda daquele deploy era, na maior parte, o
defeito**, não o filtro de grupos. A `_004` quase inteira não tem grupo.

**Passivo que a correção NÃO recupera:** a janela é de 7 dias, então os títulos de cliente sem
grupo que venceram entre o deploy de 2026-08-31 e ~2026-09-21 já saíram dela e **nunca foram
cobrados** — a query corrigida não os alcança. Medido em 2026-09-28: **169 títulos** ainda
`VENCIDO`, sem grupo, com `DTVC` entre 2026-08-24 e `CURRENT_DATE - 8` (antes do cruzamento com
`cobranca_envios_log`, que separa os já cobrados pela query anterior a 31/08). **Encerrado em
2026-09-28 por decisão do usuário:** o passivo não será cruzado nem cobrado pelo sistema — risco
aceito, após testes feitos pelo próprio usuário.

**Lição não-óbvia:** filtro de exclusão com `<>` sobre coluna anulável **exclui também o nulo**.
Toda exclusão por lista em coluna que pode vir vazia precisa de `COALESCE` (ou `IS NULL OR`).

## 2026-09-24 — Conta quitada não é reemitida pela dedup (conta 417, AMIL)

**O que foi ao ar** (PR #256, merge `2667854`). O manifesto de produção é o da `main`
(`53712D50…C214BF`, 32 arquivos).
- **Conta QUITADA + vencimento posterior = dívida NOVA** (`_dup_is_settled_earlier_debt`). O
  "Nº do Documento" Amil é o nº do contrato, igual todo mês, e a impressão 2 casava o boleto de
  outubro com a 417 (julho, paga) e a reescrevia. `cancelado` fica fora de propósito.
- **A busca é REFEITA com o veto** (`find_financial_duplicate(skip_settled=True)`), não
  abandonada: a impressão 3 ainda casa a conta do corpo da mesma dívida. Achado do review max de
  24/09 — a 1ª versão parava na quitada e criava uma 2ª conta em aberto.

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Sem módulo novo, sem dependência nova,
sem migration. Dados já corrigidos no DEV antes do deploy (417 restaurada, 1680 criada pelo
reprocessamento do e-mail 2382).

**Verificação em produção:** `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0
divergentes, 0 extras** + validação funcional **2/2 `True`** (`quitada_nova_divida`,
`reenvio_mesma_data`) — print do usuário, 2026-09-24. A função validada não existia no
`read_emails.py` anterior, então o `True` prova também que o manifesto é o novo (o 32/32 sozinho
não provaria: arquivo e manifesto antigos também dariam paridade). Sinal no dado a observar: o
boleto Amil de novembro deve gerar conta própria com a nota, e a 417 não pode voltar ao
`audit_log`.

**Lição não-óbvia:** `check_deploy_parity.py` compara os arquivos com o manifesto **copiado
junto** — ele prova coerência, não atualidade. Para provar que a cópia é a nova, a validação
funcional precisa exercitar um símbolo que **só existe na versão nova**.

## 2026-09-23 — Carnê RAINHA MARIA, boleto prorrogado e barcode convertido errado no Vision

**O que foi ao ar** (PR #255, merge `86595ab`). A cópia foi feita depois do merge, então o
manifesto de produção é o da `main` (`EE982709…73E21`, 32 arquivos).
- **Carnê não perde parcela.** `_has_own_bank_title` isenta das regras de VALOR e de EXTRATO a
  linha com nosso número próprio e distinto **ou** com código descartado. Isso fecha a perda da
  NF 1724: 6 boletos, R$ 150.552,00, e-mail `extraído`. Dead-man switch (`pagavel_descartado`)
  só na seguradora.
- **Boleto prorrogado não nasce vencido.** O fator × data lida passa a ser decidido pela política
  única `febraban.barcode_due_date_supersedes` nos dois call sites. Teto de 60 dias; o vencimento
  presumido do corpo segue cedendo ao fator.
- **Vision: 2ª barreira do DV geral**, no fim da cadeia e com descarte marcado. O prompt exige
  transcrever a linha digitável.
- **Dedup não funde irmãos descartados** (veto por título distinto na impressão 3), e a gravação
  preserva a nota "Vencimento corrigido" do extrator. As duas correções vieram dos reviews max de
  22 e 23/09.

**Arquivos:** `febraban.py`, `extract_pdf.py`, `read_emails.py`, `deploy-manifest.json` — copiados
**juntos**: `read_emails.py` novo chama `strip_due_date_notes(..., keep_corrected_to=)`, e com o
`febraban.py` antigo a gravação levantaria `TypeError`. Sem módulo novo, sem dependência nova, nada
muda no `.env` e não há re-registro de tarefa. **Migrations 143–146** já estavam aplicadas (base
compartilhada dev+prod).

**Verificação em produção:** `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0
divergentes, 0 extras** (print do usuário, 2026-09-23). ⏳ A validação funcional (3 checagens:
`prorrogacao`, `nota_preservada`, `isencao_carne`) foi proposta e **não foi reportada**. O sinal
no dado também fica por observar: `email_processing_errors` com `error_type='pagavel_descartado'`
deve seguir em 0, e o próximo lote da RAINHA MARIA deve gerar uma conta por anexo.

**Lição não-óbvia:** a correção que o 1º review aprovou tinha **metade** da proteção. Marcar o
descarte e exigir `barcode=is.null` do candidato parecia fechar a dedup, mas o **irmão também
descartado** tem barcode nulo. O teste daquela correção usava uma tabela simulada que devolvia `[]`
sempre: provava qual URL era montada, nunca que o irmão gravado deixava de ser casado. Guarda de
dedup precisa de uma tabela simulada **com a linha que ela deveria recusar**.

## 2026-09-15 — Fornecedor (falha da RPC, contribuinte, beneficiário = pagadora) + Nº do Documento

**O que foi ao ar** (PR #253, merge `3b66e47`). A cópia para produção foi feita do working tree,
antes do commit. O merge levou exatamente os mesmos arquivos: o manifesto da `main` tem o hash
conferido em produção (`85A92EB9…FFDFB`), e `read_emails.py`/`extract_pdf.py` batem com ele.
- **Falha da RPC de fornecedor ≠ "não encontrado".** `resolve_supplier` tem três desfechos
  (`SupplierResolutionError`), e a conta vai a `/erros` com o motivo em vez de cair no pagador
  (SINDMESTRES, contas 895/1396). A sondagem do pagador vai sem `sender_email`.
- **Contribuinte de guia não vira fornecedor** (`_is_contribuinte_name`), e o favorecido real
  vence o CNPJ do contribuinte.
- **Boleto com beneficiário = a própria pagadora ⇒ sk 1** (`_beneficiary_is_own_payer`, conta
  933), sem herdar o default de classificação.
- **`invoice_number` de boleto = Nº do Documento.** Mudaram o prompt e a leitura determinística
  (`apply_boleto_document_number`), já com a correção da cauda Espécie/Aceite. Na dedup, parcelas
  com o mesmo Nº e valor não se fundem (`_distinct_nosso_numero`) e o legado com cópia do nosso
  número segue deduplicando (`_own_document_number`).

**Arquivos:** `extract_pdf.py`, `read_emails.py`, `deploy-manifest.json`. Sem módulo novo nem
dependência nova: `difflib` e `itertools.pairwise` são da biblioteca padrão. Nada muda no `.env`
(`SUPPLIER_RPC_ATTEMPTS`/`SUPPLIER_RPC_BACKOFF` têm default) e não há re-registro de tarefa.
**Migrations 138–142** já estavam aplicadas (base compartilhada dev+prod).

**Verificação em produção:** o hash do manifesto confere com o DEV (`85A92EB9…FFDFB`, 32
arquivos). `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0 divergentes, 0 extras**.
A validação funcional (`hasattr` + `inspect.getsource`) deu **7/7 `True`**: `rpc_falha`,
`contribuinte`, `beneficiario_pagadora`, `dedup_parcela`, `sondagem_sem_email`, `docnum` e
`cauda_corrigida`.

⏳ **Sinal no dado ainda não observado.** Na conferência (18:15 UTC), o último e-mail registrado
era das 17:30 e o último erro, de 11/09 (id 321). O primeiro e-mail depois do deploy e o Last Run
Result da tarefa ficam por confirmar.

**Lição não-óbvia:** o deploy **não** é a barreira do código novo contra o banco. Os scripts de
`scripts/` rodam **no DEV** e importam o `extract_pdf.py` do repositório. O
`reprocess_document_number.py` gravou em 338 contas, com um parser ainda defeituoso, horas antes
de este deploy existir, e 5 contas precisaram da migration 142. Código de manutenção vale como
produção a partir do primeiro modo real: a medição sobre o acervo real vem **antes** dele, não do
deploy.

## 2026-09-14 — Razão social da pagadora não vira fornecedor + lembrete de vencimento presumido

**O que foi ao ar** (PR #252, merge `d0d73a1`):
- **Fornecedor pela razão social.** `_finalize_supplier` deixa de aceitar a razão social de uma
  pagadora como fornecedor (`_is_own_company_name`). É o caso Leadster: "Empresa: Têxtil E
  Confecções Otimotex Ltda" no corpo casava o sk 4 e impunha ICMS-ST.
- **Lembrete de vencimento.** Fatura sem data nasce com a marca de vencimento presumido, e o
  lembrete do fornecedor corrige ou confirma essa data (`apply_due_date_reminder`).
- **Retirada da marca.** Parcela com data, fator do barcode e dedup do anexo retiram a marca.

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Sem módulo novo, sem dependência nova,
sem variável de `.env`, sem re-registro de tarefa. **Migrations 136 e 137** já estavam aplicadas
antes do deploy (base compartilhada dev+prod).

**Verificação em produção:** `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0
divergentes, 0 extras**. A validação funcional (`inspect.getsource`) confirmou que as três
alterações chegaram, não só o arquivo: `pagadora: True` (`_is_own_company_name`), `confirma: True`
(confirmação da conta presumida em `apply_due_date_reminder`) e `nullable: True`
(`update_financial`). Primeiro sinal no dado: o lembrete da Leadster de ~17/09 ("vence em 10 dias na data de
27/09/2026") tem de trocar a marca da conta 1474 para "Vencimento confirmado por lembrete do
fornecedor: 27/09/2026", sem mudar a data
(`SELECT id, due_date, processing_notes FROM financial_account_control WHERE id = 1474`).

**Lição não-óbvia:** `update_financial` descarta campos `None`. Limpar `processing_notes`
quando a marca era a única nota não chegava ao banco, e o teste com FakeControl passava verde. Só o
re-review do diff da correção pegou o problema, e a solução foi o `nullable`. Teste de escrita que usa
dublê precisa de um caso que execute o filtro real.

## 2026-09-11 — Empresa pagadora LE BLANC (`sk_company = 4`)

**O que foi ao ar.** A 4ª empresa pagadora entrou na regra de precedência de `resolve_sk_company`:
menção a LE BLANC em qualquer grafia ("le blanc", "leblanc", "le_blanc", "le-blanc") e em qualquer
fonte — assunto, corpo, remetente, texto e nome do anexo, descrição, pagador e **fornecedor** — ou
`payer_cnpj` com a raiz `20584679` ⇒ `sk_company = 4`, **vencendo a ester**. As regras FARDOS,
LEBIANCO e o default OTIMOTEX TECIDOS seguem intactas abaixo dela. De carona foi o vínculo do anexo
à conta existente no caminho de dedup (contas 1238/1239/1240, ALKO), que já estava no mesmo
`read_emails.py`.

**Arquivos:** `read_emails.py`, `deploy-manifest.json`. Sem módulo novo, sem dependência nova,
sem re-registro de tarefa. **Migration 135** (backfill: 348, 759, 1350, 1351 → 4) já aplicada
antes do deploy — base compartilhada dev+prod.

**Verificação em produção:** `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0
divergentes, 0 extras**. O resultado também encerra a pendência da entrada de 2026-09-01: os 4
arquivos da cobrança que tinham mudado de hash (`run.py`, `run_cobranca.ps1`,
`setup-cobranca-task.ps1`, `setup-gatilhos-task.ps1`) conferem. Primeiro sinal no dado: o próximo e-mail que cite a LE BLANC tem de nascer com `sk_company = 4`
(`SELECT id, sk_company FROM financial_account_control WHERE created_at >= '2026-09-11' AND sk_company = 4`).

**Pendente fora do pipeline:** a mudança do chat de IA (`tools.ts`/`gateway.ts`, filtro pela
empresa 4) sai pelo Vercel via PR para `main`.

## 2026-09-01 — Cobrança de vencidos: horário movido para 10:00 + Return Path/DKIM da Locaweb

**O que mudou.** O horário da tarefa `Pagamentos - Cobrança Vencidos` foi alterado **direto no
Windows Task Scheduler da máquina de produção** (08:00 → 10:00), fora do fluxo de deploy normal.
Documentação e scripts do repositório foram sincronizados na sequência para não ficarem
divergentes da realidade: `CLAUDE.md`, `progress.md`, a skill `deploy-producao` (`pipelines.md`,
inclusive a nota de coincidência de horário com a Baixa Automática, que deixou de valer), a skill
`cobranca-vencidos` (`SKILL.md`, `task_scheduler_setup.md`), e os `.ps1`/`.py` com o horário
hardcoded (`run.py`, `run_cobranca.ps1`, `setup-cobranca-task.ps1` — inclusive `$TRIGGER_H`, para
que um reprovisionamento futuro da tarefa gere 10:00 e não volte a 08:00 — e o comentário em
`setup-gatilhos-task.ps1`).

Também foi resolvida a configuração de **Return Path + DKIM** no painel SMTP Locaweb, via o
subdomínio dedicado `envio.otimotex.com.br` (CNAME + CNAME DMARC + TXT DKIM, todos autenticados) —
ver [env_reference.md](../../skills/cobranca-vencidos/references/env_reference.md). Um domínio
`smtp.otimotex.com.br` cadastrado por engano em "Endereços de remetente" (tela distinta, não
obrigatória) foi excluído.

**Arquivos que MUDARAM HASH e ainda precisam ser copiados para produção** (o manifesto já foi
regravado com `--update`, mas a cópia física é manual, como sempre): `run.py`, `run_cobranca.ps1`,
`setup-cobranca-task.ps1`, `setup-gatilhos-task.ps1` (só comentário). Até a cópia, um
`check_deploy_parity.py` rodado em produção vai acusar esses 4 como **divergentes** — é esperado,
não é regressão.

**Verificação em produção (antes desta sincronização):** `check_deploy_parity.py` → **32/32
conferem, 0 faltando, 0 divergentes, 0 extras**, confirmando que a query nova (`CD_GP_NO`, ver
entrada de 2026-08-31 abaixo) já estava no ar.

## 2026-08-31 — Cobrança de vencidos: exclusão por grupo econômico (`CD_GP_NO`) substitui exclusão por `CD_ID`

**O que foi ao ar.** A query Firebird de títulos vencidos (`db_firebird.py`) trocou a exclusão por
`CD_ID <> 8949` / `<> 21775` por exclusão de 6 grupos econômicos via `CD_GP_NO`
(`INBRANDS`, `RESTOQUE`, `SHOULDER`, `SKAI`, `SOMA`, `LOJAS MEL`), replicada nos dois blocos do
`UNION ALL` (`VW_PSQ_FIN_REC_BAN` e `VW_PSQ_FIN_REC_BAN_004`). A exclusão antiga por `CD_ID` foi
**removida, não somada** — se algum dos dois clientes específicos ainda precisava ficar de fora por
outro motivo não coberto pelos grupos novos, ele volta a entrar na cobrança.

**Arquivos:** `db_firebird.py`, `deploy-manifest.json`. Sem `.env` novo, sem dependência nova, sem
re-registro de tarefa (mudança é só lógica, não `.ps1`).

**Verificação em produção:** `run.py --dry-run` caiu de 115–185 títulos/dia (patamar medido nos 5
dias anteriores à mudança) para **18**, assinatura do novo filtro ativo — a query antiga manteria a
contagem na casa das centenas. `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0
divergentes, 0 extras**.

## 2026-08-20 — Tipo `dar / dare`, fallback de fornecedor por e-mail encaminhado e contraprova da guia de arrecadação no Vision

**O que foi ao ar.** Três frentes do mesmo caso de origem (conta 1101), mescladas em
[PR #249](https://github.com/SHE-ADM/Pagamentos/pull/249): tipo `dar / dare` consolidado
(migrations 132/133), fallback 1b de fornecedor pelo e-mail do remetente original encaminhado
(migration 134, com supressão de write-back sobre curadoria já existente) e as duas regras da
guia de arrecadação (valor = total a recolher, vencimento = data-limite) estendidas às 3 fontes
visuais (`pdf_vision`/`image_vision`/`docx_vision`) — a data-limite transcrita pelo modelo ganhou
contraprova de coerência contra o vencimento lido do mesmo documento (teto de 180 dias).

**Arquivos:** `febraban.py`, `extract_pdf.py`, `read_emails.py`, `deploy-manifest.json` — nessa
ordem (`extract_pdf.py` importa `febraban.py` no topo; módulo ausente estoura e nenhum PDF é
extraído). **Migrations 132/133/134** já aplicadas (base compartilhada dev+prod).

**Verificação em produção:** `check_deploy_parity.py` → **32/32 conferem, 0 faltando, 0
divergentes, 0 extras**. Hash do `scheduler\deploy-manifest.json`
(`A1228BEB...A40678`) bateu byte a byte com o do repositório antes mesmo do verificador rodar —
o SHA-256 por arquivo do manifesto garante que o código publicado é idêntico ao do commit
`6b355a8` (merge do PR #249 em `main`).

## 2026-08-18 — Senha de boleto: o CNPJ completo (e a filial que não estava na conta)

**Sintoma.** O e-mail "PAGAMENTO BOLETO CABERNET 0108-1408" (`email_control` 1563, erro **314**)
em `extracao_falhou`: o anexo é um PDF cifrado e nenhuma senha candidata abria. A senha era o
**CNPJ inteiro do pagador**, e a regra só cobria os prefixos `[:4]`, `[:5]` e `[:6]`.

**O que o sintoma escondia.** O mesmo remetente já havia perdido o "0107-1507" em julho
(`email_control` 888, erro **257**) exatamente assim. Um e-mail em `falha` não chama atenção
sozinho — quem procurou foi o usuário, um mês depois, por outro e-mail do mesmo fornecedor.

**Causa:** a regra de senha era uma lista literal de prefixos, e a fonte era o CNPJ de **uma**
empresa (`sk_company=1`).

**A descoberta que ampliou o escopo.** As três pagadoras compartilham a raiz `47273917` — logo os
**prefixos coincidem** e a origem única nunca havia incomodado. Mas o **CNPJ completo difere por
filial** (`...0001-23` / `...0002-23` / `...0003-23`), e a empresa pagadora do e-mail só é
resolvida no **Passo 2**, depois da extração: no momento de abrir o PDF não se sabe de quem ele é.
Corrigir só o comprimento teria deixado LEBIANCO e FARDOS falhando pelo mesmo motivo, com o mesmo
sintoma mudo. Tentar uma senha errada custa uma chamada local ao `pypdf`; faltar a certa perde o
boleto em silêncio — daí tentar as de todas.

**Lição de teste.** Dos quatro mutantes instalados, o que restringia a query de volta a
`sk_company=eq.1` **passou**: o teste devolvia o mesmo payload mockado qualquer que fosse a URL, e
por isso não travava a garantia que o nome prometia. Foi corrigido para asserir a própria consulta.

**Arquivos:** `skills/email-reader/scripts/read_emails.py` (`PDF_PASSWORD_CNPJ_LENGTHS`,
`PDF_PASSWORD_MIN_DIGITS` derivado, `company_cnpjs`, `_payer_cnpjs`) ·
`skills/pdf-contas-pagar/scripts/extract_pdf.py` (só comentários da regra) · `deploy-manifest.json`
(hashes; segue em **32** arquivos). **Sem** migration, **sem** `.env` novo, **sem** dependência
nova (`pypdf` já era pré-requisito).

**Resultado do reprocessamento.** O 1563 abriu com **senha de 14 dígitos** e caiu em
`duplicidade` — correto: a conta **1094** (CABERNET, R$ 6.922,78, venc. 24/08) já havia sido
lançada à mão e foi **enriquecida com o código de barras** em vez de duplicada. O 888 não está
mais na INBOX nem no Storage: irrecuperável, mas sem perda — a quinzena está na conta **574**
(venc. 22/07, paga), que veio de um segundo e-mail com o mesmo boleto.

## 2026-08-17 — Anexo .docx com boleto (o descarte silencioso)

**Sintoma enganoso.** O e-mail `email_control` 1516 ("BOLETO: 0003150-04.2023.8.26.0577") estava em
`falha` com a nota *"Corpo sem sinal financeiro (sem valor nem documento)"* e `has_attachment =
false` — ou seja, o registro **acusava o corpo do e-mail** por um documento que o próprio pipeline
havia jogado fora. O filtro de `save_attachments` só conhecia PDF e imagem, e o `continue` do ramo
não logava nada: sem anexo salvo, sem linha em lugar nenhum, sem rastro.

**Causa:** allowlist de anexo fechada em PDF/imagem, com descarte mudo.

**Como foi encontrado:** pelo usuário, que sabia que o anexo existia. **Nenhum sinal automático
apontava para lá** — e essa é a lição que sobrevive a este deploy: o banco não registra anexo
rejeitado (`attachment_names` fica NULL), então não havia como medir o que se perdia. Por isso o
descarte passou a emitir `Anexo ignorado (tipo não suportado): <nome> | <content-type>`, hoje a
única fonte possível de "que formatos estamos perdendo" (`.doc`, `.odt`, `.xlsx`, `.msg` seguem
fora do escopo).

**Arquivos:** `skills/pdf-contas-pagar/scripts/docx_content.py` (**ARQUIVO NOVO** — leitura de
.docx, só stdlib) · `skills/pdf-contas-pagar/scripts/extract_pdf.py` (roteamento `_extract_docx`,
`VISION_SOURCES`, `_vision_source_block` e `_try_barcode_vision` estritos) ·
`skills/email-reader/scripts/read_emails.py` (`attachment_kind`/`attachment_ext` como fonte única,
`_attachment_text`, `_UPLOAD_CONTENT_TYPES`) · `deploy-manifest.json` (31 → **32**).

**Migrations 130 e 131**, aplicadas antes via psql — a 131 acrescenta `docx_text`/`docx_vision` ao
domínio de `extraction_source`. Base compartilhada dev+prod, portanto **sem passo de banco** na
máquina de produção.

**Sem** `.env` novo, **sem** dependência nova (`zipfile` é stdlib), **sem** `setup-*-task.ps1`.

**Validação:** `check_deploy_parity` **32/32** + smoke de import na própria máquina
(`py -3 -c "import extract_pdf, docx_content; …"` → `ok True ('pdf_vision', 'image_vision',
'docx_vision')`). Antes do deploy, os 3 e-mails afetados (1516, 1515, 1322) foram reprocessados do
dev, gerando as contas **1076/1077/1078** — guias do TJSP/FEDTJ, com o código de barras conferido
**dígito a dígito** contra a imagem do documento.

⚠️ **`docx_content.py` estoura se faltar — o OPOSTO do `cte_content.py`.** Ele é importado no
**topo** do `extract_pdf.py`, junto de `febraban`/`fiscal_key`: sem o arquivo, o import falha e
**nenhum PDF é extraído**, não só os .docx. É mais barulhento e por isso mais seguro que a
degradação silenciosa do `cte_content` — mas obriga a ORDEM de cópia: o módulo novo **primeiro**,
o `extract_pdf.py` depois.

📌 **O que a paridade não responde.** Ela compara bytes dos 32 arquivos (módulo esquecido aparece
como `faltando`), mas não diz se o ambiente consegue **importar** — versão de Python, `__pycache__`
antigo, dependência que só existe no dev. Com import no topo o modo de falha é total, e um
`py -3 -c "import extract_pdf"` separa as duas perguntas em segundos.

---

## 2026-08-12 — Barra na chave de acesso (61 CT-e perdidos) + conteúdo do CT-e (Onda 5)

**Sintoma: nenhum.** É o que torna este deploy diferente dos outros desta página — não houve
e-mail em `falha`, linha em `/erros` nem teste vermelho. O extrator errava **para menos**: a chave
de acesso do CT-e não era vista, e o acervo ficava menor do que devia parecendo completo. O sinal
mais próximo de um sintoma eram **39 dos 88 PDFs de transporte** registrados com `models=[55]` —
só a NF-e citada dentro do DACTE —, o que se lê como "documento sem CT-e", não como falha de
leitura.

**Causa:** `fiscal_key._DIGIT_RUN_RE` não tolerava **barra** no separador. Rodonaves, TRB e SSW
imprimem a chave com o CNPJ do emitente FORMATADO dentro dela
(`35.2608.44.914.992/0001-38-57-001-…`): o run de dígitos partia em 14 + 30 e nenhum pedaço
alcançava 44. **61 CT-e recuperados** no backfill (acervo 232 → 293).

**Como foi encontrado:** baixando os 144 PDFs fiscais do bucket e comparando o TEXTO com o que
estava gravado. Nenhuma métrica, log ou suíte apontava para lá.

**Arquivos:** `skills/pdf-contas-pagar/scripts/fiscal_key.py` (a barra) ·
`skills/pdf-contas-pagar/scripts/cte_content.py` (**ARQUIVO NOVO** — conteúdo do CT-e) ·
`skills/email-reader/scripts/read_emails.py` (`update_fiscal_content` + gancho) ·
`deploy-manifest.json`.

**Junto foi a Onda 5, item 5.3** (migration **119**, já aplicada no banco): rota, peso, NF
transportada, destinatário e frete, extraídos da **fatura agregada** da transportadora por regex —
sem LLM. O parser é fail-closed pelo SUB-TOTAL impresso: fatura que não fecha não grava nada.
Backfill de **57 CT-e**; e, cruzando pelo PDF de origem, **9 de 9** faturas com conta a pagar
vinculada batem exatamente com o `amount` da conta — o que prova que o frete é decomposição da
despesa já lançada, não uma despesa nova.

**Sem** `.env` novo, **sem** dependência nova, **sem** `setup-*-task.ps1`. A migration 119 foi
aplicada antes, via psql.

⚠️ **`cte_content.py` degrada em SILÊNCIO se faltar.** Ao contrário de `febraban`/`fiscal_key`
(importados no topo do `extract_pdf.py`, cuja ausência estoura), ele é importado **lazy** pelo
reader: sem ele o pipeline segue verde gravando documentos **sem** peso/rota/frete, e o único
sinal é a linha `modulo 'cte_content' indisponivel … Deploy parcial?` no log. É mais brando e por
isso mais fácil de esquecer.

**Implantado e validado em produção em 2026-08-12.** Paridade **28/28** (0 faltando · 0
divergentes · 0 extras) e, porque paridade prova o arquivo mas não a execução, dois smoke tests
na própria máquina:

```powershell
py -3 -c "import sys; sys.path.insert(0,'skills/email-reader/scripts'); sys.path.insert(0,'skills/pdf-contas-pagar/scripts'); import read_emails as R; print(hasattr(R,'_register_cte_content'), R._cte_content() is not None)"
py -3 -c "import sys; sys.path.insert(0,'skills/pdf-contas-pagar/scripts'); import fiscal_key as F; print(F.extract_access_keys('35.2608.44.914.992/0001-38-57-001-062.409.157-162.409.157-0'))"
```

Resultado: `gancho: True | modulo carregou: True` e a chave
`35260844914992000138570010624091571624091570` — que é justamente um dos 61 CT-e que antes se
perdiam. O primeiro comando é o que importa aqui: ele prova que o import lazy **encontra** o
módulo naquele Python, que é exatamente o que degradaria calado.

SHA-256 nesta versão: `fiscal_key.py` `2a6e34f3…90b9994` · `cte_content.py` `1877e67b…77aec29` ·
`read_emails.py` `ac298ec3…e7c0b99`.

**Lições não-óbvias:**

- **Extrator que erra PARA MENOS não gera sintoma.** Não há erro, não há linha em `/erros`, não há
  teste vermelho — só um acervo menor que parece completo. A única verificação que encontra isso é
  comparar o **conteúdo da fonte** com o que foi gravado; auditoria por métrica agregada não vê.
- **Classificar documento por assunto ou nome de arquivo erra.** Foi a classificação por metadados
  que sustentou a premissa errada do levantamento anterior (41 DACTEs, quando são 83).
- **Ao auditar um campo, varra TODAS as origens.** A auditoria de 17/07 cobriu só `pdf_text` (205
  contas) e concluiu "1 divergência"; o defeito morava em `pdf_vision`. Restringir a varredura à
  origem que se suspeita confirma a suspeita e deixa o resto invisível.

## 2026-08-07 — Vision multi-boleto: carnê escaneado deixava de virar conta

**Sintoma:** e-mail com boletos escaneados ficava `extraído` com **0 contas** e uma linha
`sem_valor` em `/erros`. Medido: 3 e-mails do dia, **21 boletos, R$ 315.556,57**, recuperados por
`scripts/reprocess_message.py` depois da correção.

**Arquivos:** `skills/pdf-contas-pagar/scripts/extract_pdf.py` (núcleo) ·
`skills/pdf-contas-pagar/scripts/febraban.py` (`barcode_self_refuted`) ·
`skills/email-reader/scripts/read_emails.py` (assinatura de e-mail) · `deploy-manifest.json`.

**Segunda entrega do mesmo dia — barcode corrompido pelo OCR:** auditadas as 442 contas com
código de barras, **18 estavam corrompidas** (valor 10×, fator impossível), todas `pdf_vision`
— fecha em 442 com 349 consistentes + 68 não-boleto + 7 em que só o valor diverge (preservados).
Foram limpas (`barcode = NULL`) com prova por hash — 784 contas antes e depois, conteúdo idêntico.
O gate `barcode_self_refuted` impede novas. **Contraintuitivo, mas é o ponto:** apagar o código
REDUZ duplicata — corrompido, ele não casa o boleto real na 2ª via e a dedup cria conta nova;
ausente, ela recai nas impressões 2/3 (documento+valor, valor+vencimento), que funcionam.

**Sem** `.env` obrigatório (`VISION_MAX_TOKENS` tem default 8000), **sem** dependência nova,
**sem** migration, **sem** `setup-*-task.ps1`.

**Implantado em produção em 2026-08-10** (informado pelo operador), a partir do merge do PR #219
em `main` (`3f9e87c`). O que foi para a máquina inclui uma **terceira** correção da mesma onda, que
não estava na entrega original de 07/08 e veio do code review: o `EXTRACTION_PROMPT` é
**compartilhado** pelos dois caminhos, então o modelo passou a devolver ARRAY também no `pdf_text`
— onde ele caía num `except` genérico e virava **1 conta de regex marcada como sucesso**, perdendo
os demais pagáveis. Ou seja, a correção do multi-boleto reintroduziu, pela outra porta, exatamente
a perda silenciosa que existia para matar. Hoje `_build_records_text` detecta ≥2 itens e devolve
`_failure_record`, que cai no fallback tier-2 (Vision). **Lição:** ao ensinar UM caminho a consumir
um formato novo de resposta, verifique quem mais recebe o mesmo prompt.

SHA-256 dos três arquivos nesta versão (conferíveis na máquina de produção):
`read_emails.py` `bc7c89a1…76aa0a7` · `extract_pdf.py` `0b3afd8f…602654586` ·
`febraban.py` `1ccb90f8…4666bcb1ce`. A fonte da verdade do estado continua sendo
`py -3 scheduler\check_deploy_parity.py` **executado em produção** (exit 0 = paridade).

**Lições não-óbvias:**

- **`stop_reason` ignorado torna o truncamento invisível.** A resposta cortada no teto de tokens
  não gera erro nenhum: o JSON pela metade só "não parseia", e o registro vazio resultante era
  logado contra o DOCUMENTO (`sem_valor`) em vez de contra o EXTRATOR. Todo teto de tokens precisa
  de uma checagem do motivo de parada — o número sozinho não avisa quando é atingido.
- **O split por página não cobre o que mais precisa dele.** `_payable_pages` lê TEXTO; o carnê
  escaneado não tem nenhum. Justamente o arquivo com N boletos era o que ia inteiro numa leitura só.
  A saída foi aceitar **N registros por leitura**, não melhorar a detecção de páginas.
- **Ao conferir o resultado, `gmail_message_id` casa com `LIKE '<id>#%'`.** A igualdade simples
  mostrou "1 conta" logo após o pipeline gravar 6 — quase virou um diagnóstico de perda inexistente.

---

## Deploys anteriores do pipeline Python (produção)

Registro condensado dos deploys manuais para `C:\Sheild\API\Pagamentos`. Extraído do `CLAUDE.md`
em 2026-08-04, quando os blocos somavam ~490 linhas de passo-a-passo **já cumprido**.

**Isto é histórico, não procedimento.** O procedimento vivo está no `CLAUDE.md`:

- **"COMO SABER SE PRODUÇÃO ESTÁ ATUALIZADA"** — `check_deploy_parity.py` é a fonte da verdade do
  estado; as lições transversais (manifesto viaja junto, `EXTRA` = régua obsoleta, contar pelo que
  MUDOU, nunca `--update` em produção) vivem lá.
- **"Deploy manual do Email Reader em produção"** — quais arquivos copiar e como validar.

Cada entrada guarda **o que mudou** e **a lição não-óbvia**, quando houver. O passo-a-passo
operacional foi descartado por já ter sido executado; o texto integral continua recuperável em
`git show <commit>:CLAUDE.md` (o corte é do commit de 2026-08-04).

> A regra de negócio de cada item **não** está aqui — ela vive na seção correspondente do
> `CLAUDE.md` (ex.: "Normalização de `document_type`", "Auto-resolução de fornecedor"). Aqui fica
> só o que diz respeito a **levar aquilo para produção**.

---

## 2026-08-04

| # | Mudança | Arquivos |
|---|---|---|
| 5º | **HOTFIX `pdf_links`** — o 4º deploy do dia quebrou o caminho principal (todo e-mail com anexo → `falha`) | `read_emails.py` + manifesto |
| 4º | E-mail não-pagável deixa de virar `falha` (`email_sem_conteudo_extraivel`, `is_disposable_sender`) | `read_emails.py` + manifesto |
| 3º | Guarda de TÍTULO na dedup por nosso número + status `duplicidade` para dedup só-PDF | `read_emails.py` + manifesto |
| 2º | Guia de arrecadação: valor = total a recolher (do barcode) e vencimento = data-limite | `febraban.py`, `extract_pdf.py` + manifesto |
| 1º | Fornecedor rotulado no corpo vence o nome do anexo sem identificador forte | `read_emails.py` + manifesto |

**Lições que ficaram:**

- 🔴 **Ordem de cópia importa quando o módulo é importado no topo.** O `extract_pdf.py` do 2º
  deploy importa `amount_from_arrecadacao`/`arrecadacao_dv_refuted` de `febraban.py` **no topo** —
  com o `febraban.py` antigo o import falha e **nenhum PDF é extraído**, não só a guia. Copie o
  módulo novo primeiro, ou os dois juntos. Assimetria deliberada: o `read_emails.py` **degrada**
  (avisa no log e segue), o `extract_pdf.py` **estoura** — é o que faz um rename futuro aparecer
  alto e cedo em vez de virar silêncio.
- ⚠️ **Comando de uma linha para produção é PowerShell — a quebra de linha vai como `\r\n`, nunca
  como `` `r`n ``.** O PowerShell escapa com backtick, então dentro de aspas duplas o `` `r`n ``
  vira CR/LF **reais**, que partem a string Python no meio (`SyntaxError: unterminated string
  literal`). A barra invertida não é escape do PowerShell, então `\r\n` chega literal ao Python,
  que o interpreta. Forma que funciona nos dois shells: **aspas duplas externas + aspas simples
  internas + `\r\n`**. Trocar as aspas de lugar também quebra (com aspas simples externas o
  PowerShell consome as duplas ao repassar ao executável nativo).
- O 5º deploy é a origem da **lição 6 da §2** do `CLAUDE.md` (guarda de wiring por texto não cobre
  o call site executado). A lição está lá, não aqui.

---

## 2026-08-03 — corpo PLACEHOLDER ("conteúdo em HTML")

`read_emails.py` passou a cair no HTML quando o texto plano é só o aviso de que a mensagem está em
HTML. Copiado com o manifesto.

**Lição:** o manifesto esquecido produz um **veredito enganoso** — o `check_deploy_parity.py` lê o
manifesto **do diretório de produção**, então com a régua velha o arquivo recém-copiado aparece
como `DIVERGENTE` e o script manda recopiar justamente o que está certo. Sinal que distingue os
dois lados: **a validação funcional responde `True` e o verificador acusa divergência ⇒ o problema
é o manifesto**. O branch/merge não influencia — produção não é clone git.

---

## 2026-08-01 — Onda 3: documento fiscal pela chave de acesso

`fiscal_key.py` (**arquivo NOVO**), `extract_pdf.py` (reexport) e `read_emails.py` (gancho), mais o
manifesto — que foi de 26 para 27 arquivos.

**Lições:** o `extract_pdf.py` importa `fiscal_key` no topo → sem ele, `ModuleNotFoundError` e
**nenhum PDF extraído**; copiar o novo primeiro. E foi aqui que se descobriu que **`EXTRA` casando
`DEPLOY_GLOBS` significa manifesto obsoleto**, não arquivo sobrando (produção não cria arquivo) —
a lição está no bloco de paridade do `CLAUDE.md`.

---

## 2026-07-31 — Onda 2: corpo completo do e-mail

`read_emails.py` passou a gravar `email_control.body_full`. Migrations 105/106 já aplicadas na
Supabase compartilhada.

**Lição de verificação:** a presença de uma constante prova só que o arquivo mudou; para provar que
a **alteração** está lá, use `inspect.getsource` da função em produção —
`print('grava:', 'body_full' in inspect.getsource(R.process_message))`. Vale para qualquer deploy
do reader em que o horário da cópia seja incerto.

**Nota:** e-mail processado logo ANTES da cópia fica sem `body_full` e a dedup **não** o
reprocessa. Esperado; esses corpos eram alvo da Onda 4.

---

## 2026-07-28 — quatro deploys

| Mudança | Arquivos |
|---|---|
| Endurecimento do caminho do corpo + **`febraban.py` (arquivo NOVO)** | `read_emails.py`, `extract_pdf.py`, `febraban.py` |
| Regra de SEGURADORA + porta livre no guard SSRF + PDF espelhado | `read_emails.py`, `extract_pdf.py` |
| Tabela de faturas achatada no corpo | `read_emails.py`, `extract_pdf.py` |
| Ignorar "Recebemos o seu pagamento" · notificação de cobrança de plataforma | `read_emails.py` |

**Lição:** o `febraban.py` foi o **primeiro** arquivo novo a revelar que `DEPLOY_GLOBS` precisa ser
estendido — sem ele o corpo degrada para validação só por comprimento **e avisa no log**
(`[BARCODE] … Deploy parcial?`). É assim que se detecta uma cópia incompleta.

---

## 2026-07-23 · 2026-07-20 · 2026-07-16 · 2026-07-15 · 2026-07-10 · 2026-07-06

Todos em `read_emails.py` (salvo onde indicado), todos com migrations já aplicadas na Supabase
compartilhada — portanto **sem passo de banco** em produção.

| Data | Mudança |
|---|---|
| 07-23 | NFS-e/NF-e combinada com boleto vira conta · remetente encaminhado no corpo + "Fatura No:" |
| 07-20 | Descartar extrato/relatório que acompanha o boleto |
| 07-17 | `sk_company` como chave de relacionamento · empresa pagadora por precedência (3 empresas) |
| 07-16 | Contato do fornecedor · dedup por nosso número · **Beneficiário Final** (`extract_pdf.py`) |
| 07-15 | Vínculo do anexo do e-mail (migration 079) |
| 07-10 | `pix` deixa de ser tipo de documento (`extract_pdf.py` junto) · autoria `created_by` |
| 07-06 | Cartório + classificação contábil forçada — **único que exigiu `.env`** (`EMAIL_KEYWORDS`) |

**Lições:**

- **Os deltas de `read_emails.py` são cumulativos.** Cada cópia carrega as pendências anteriores —
  por isso a lista acima não precisa ser aplicada em ordem, basta a versão mais recente.
- **`sk_company` degradou com segurança** porque `company_id` foi preservado (NOT NULL UNIQUE): o
  código antigo seguiu funcionando entre a migration e a cópia. Migration que **substitui** coluna
  deve manter a antiga até o deploy do consumidor.
- **07-06 é o único caso de `.env`** nesta série. O `.env` não é versionado, então mudança em
  `EMAIL_KEYWORDS` exige edição manual no arquivo de produção — não vem junto com o `.py`.

---

## 2026-06-29 — dependência nova: `pypdf`

A descriptografia de boletos com senha e o split de carnê exigem `pypdf` na máquina do scheduler:
`py -3 -m pip install "pypdf~=6.13"`. Sem ele, `import extract_pdf` falha e a extração para.
**Dependência nova é o único caso em que copiar arquivo não basta** — está no `CLAUDE.md`, junto do
procedimento.

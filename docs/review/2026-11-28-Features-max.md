# Correção a pedido — Features (2026-11-28): itens 1 e 2 do review de 27/11

## Resumo
Alvo: os dois itens abertos de [2026-11-27-Features-max-2.md](2026-11-27-Features-max-2.md)
(correções do texto perdidas no Vision; divergência entre a skill e `reprocess_message.py`)
Modo: correção com ataque independente (2 rodadas) e validação por mutante
Gates: pytest 2417 · paridade 34/34 após regravar o manifesto · ruff (F) limpo nos arquivos de
código verificados · gates TS não executados (sem TypeScript no delta)

## O que mudou
- Registro do Vision no tier 2: Beneficiário Final aplicado; datas impressas aplicadas só com o
  código igual ao do texto, com regra própria para guia de tributo; a troca gera nota.
- `extract_beneficiario_final` ignora CNPJ precedido de "Pagador"/"Sacado" (vale nos dois caminhos).
- Reprocessadores: releitura provada pelo conteúdo do Storage; duplicata resolve o e-mail no `retry`;
  limpeza própria do leitor suspensa no `reprocess_message`.

## Achados e desfecho
| # | Origem | Achado | Desfecho |
|---|---|---|---|
| 0 | análise própria | Guia com código do Vision descartado gravava o vencimento do tributo (presente na 5ª cópia) | corrigido |
| A1 | ataque 1 | Data-limite absurda aceita sem referência | corrigido |
| A2 | ataque 1 | Builder aceita data-limite sem vencimento lido, com nota contraditória | corrigido no tier 2; fora dele o builder segue como antes |
| A3 | ataque 1 | Conta de concessionária nascia vencida | corrigido |
| A4 | ataque 1 | CNPJ do pagador virava fornecedor | corrigido |
| A5 | ataque 1 | Primeiro rótulo "Vencimento" sobrepunha a data certa | corrigido |
| B1/B2 | ataque 1 | Anexo "relido" pelo nome apagava erro de outro documento | corrigido |
| B3 | ataque 1 | E-mail resolvido só por duplicata ficava preso em `/erros` | corrigido |
| B4 | ataque 1 | Nome com sufixo prendia o erro | coberto pelo conteúdo; download com bytes diferentes segue preservado |
| C1 | ataque 2 | Guia sem data lida recebia vencimento passado sem aviso | passa a avisar (a data impressa segue valendo) |
| C2 | ataque 2 | Data de frase de instrução substituía a lida sem aviso | passa a avisar |

## Verificação
- Mutantes em cópia isolada sobre as garantias novas: vermelhos (os que sobreviveram em rodadas
  intermediárias ganharam teste).
- Medição em PDFs reais do cache: 249 lidos; 17 com Beneficiário Final e CNPJ, 0 mudanças; 8 de 47
  boletos com data rotulada têm mais de uma data (neles a leitura visual é mantida, com nota).
- A nota criada para C1 e C2 foi validada por teste, sonda e mutante, **sem terceira rodada** do
  atacante.
- O 2º atacante revisou os reprocessadores apenas por leitura e não achou caminho que apague erro
  não resolvido.

## Riscos residuais
- A data de uma frase de instrução ou o vencimento do tributo ainda podem ser gravados, agora com nota.
- No caminho de texto, `_TEXT_DUE_RE` e a guia sem data-limite têm o mesmo comportamento, sem nota
  (anterior).
- "Beneficiário Final Pagador" na mesma linha, com o credor na linha seguinte, deixa de aplicar o
  override (caso sintético; 0 em 249 PDFs).
- Reprocesso em máquina sem cache pode sobrescrever objeto de mesmo nome no bucket (anterior).
- `_patch_email_control` recebe status nulo quando o `process_message` termina em exceção (anterior).
- Produção não foi acessada; nenhuma chamada real ao Claude, ao Storage ou ao IMAP.

## Complemento — sobrescrita de anexo no bucket (a pedido)
Decisão do usuário sobre a guia sem data lida: manter o comportamento (data impressa com nota).

Corrigido: o envio não usa mais upsert; nome ocupado por outro conteúdo gera nome com hash; todos
os anexos são publicados antes da extração. Documentação do Supabase consultada: sem `x-upsert`, o
envio para chave existente é recusado, inclusive em concorrência. Isso não foi exercido contra o
Storage real.

| # | Achado do atacante | Desfecho |
|---|---|---|
| D1 | Falha de leitura local devolvia o nome ocupado | corrigido |
| D2 | Falha no meio da publicação gravava em `email_control` nomes não conferidos | corrigido |

Gates: pytest 2435 · mutantes sobre o envio vermelhos no código final. A correção de D1 e D2 foi
validada por teste e mutante, sem segunda rodada do atacante. O risco "reprocesso em máquina sem
cache sobrescreve objeto" listado acima está encerrado no código.

Achados anteriores, não corrigidos:
- `Emails.tsx` separa `attachment_names` por vírgula; o leitor junta com barra vertical.
- `varredura_historica.storage_key_for` considera o mesmo anexo por tamanho igual.
- A "conversa da cobrança própria" grava em `attachment_names` nomes nunca publicados (corrigido no complemento abaixo).
- `retry_extraction` extrai também o arquivo local que diverge do Storage e cria conta sob o
  Message-ID dele (agora sem sobrescrever o objeto).

## Complemento — observações do log de 28/11 (a pedido)
| Observação | Desfecho |
|---|---|
| `Janela AMPLIADA` toda madrugada | WARNING só quando há item anterior à janela pedida; a margem de um dia vira INFO. A janela de busca não mudou |
| Anexo listado sem publicação (conversa da cobrança) | `attachment_names` NULL; nomes em `notes`. Histórico: 33 e-mails e 36 nomes ausentes do bucket, corrigidos pela migration 155 (autorizada) |
| Execução das 02:15 com 75 s | sem alteração: 1 em 150 execuções (mediana 5 s, nenhuma sem fim); causa não identificada |

Gates: pytest verde; 8 mutantes vermelhos. Sem atacante independente neste complemento.
7ª cópia (`read_emails.py` e `deploy-manifest.json`) feita pelo usuário em 28/11: paridade 34/34
e hashes conferidos na tela.

## Publicação
`read_emails.py`, `extract_pdf.py` e `deploy-manifest.json` copiados pelo usuário em 28/11:
paridade 34/34 e SHA-256 dos três arquivos conferidos na tela. Log de 28/11: execução das 12:23 com
exit 0 e sem e-mail novo; o envio de anexo pela versão nova ainda não foi exercido. Os scripts de reprocessamento rodam só no desenvolvimento. Nada foi commitado.

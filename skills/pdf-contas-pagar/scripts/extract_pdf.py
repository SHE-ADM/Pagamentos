"""
extract_pdf.py — Extração de dados financeiros de PDFs para CSV
Projeto: pagamentos | Skill: pdf-contas-pagar | v1.0.0
"""

import os, re, sys, json, argparse, logging, unicodedata, tempfile
from datetime import datetime, timezone, date
from functools import cache
from itertools import pairwise
from pathlib import Path

import pdfplumber
import pypdf
import pandas as pd
from dotenv import load_dotenv

load_dotenv(Path(__file__).parents[3] / ".env")

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger("pdf-contas-pagar")

# Console do Windows (cp1252) nao encoda os simbolos de log (✓/→/✗).
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

CSV_COLUMNS = [
    "source_file","document_type","extraction_source",
    "supplier_name","supplier_cnpj","supplier_cpf","invoice_number",
    "competence_date","due_date","issue_date",
    "amount","currency","payment_method",
    "barcode","description","status",
    "nosso_numero","discount","other_deductions",
    "fine_interest","other_additions","amount_charged",
    "payer_name","payer_cnpj",
    "processing_notes","extracted_at",
]

# Anexos de IMAGEM lidos via Claude Vision (foto/scan de recibo, comprovante,
# "Valor do porte" dos Correios etc.). Mapeia a extensao ao media_type aceito pela
# Anthropic API (bloco type=image). PDF segue pelo bloco type=document.
_IMAGE_MEDIA_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp",
}


def _is_image_file(path) -> bool:
    """True se o arquivo for uma imagem suportada (pela extensao)."""
    return Path(path).suffix.lower() in _IMAGE_MEDIA_TYPES


# Assinaturas (magic bytes) dos quatro formatos de imagem que a Anthropic API aceita.
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"
_GIF_SIGNATURES = (b"GIF87a", b"GIF89a")
_WEBP_CONTAINER, _WEBP_FORMAT = b"RIFF", b"WEBP"   # RIFF <tamanho:4 bytes> WEBP


def _sniff_image_media_type(data: bytes) -> str | None:
    """media_type REAL da imagem, lido dos primeiros bytes; None se nao for um dos 4 aceitos.

    🔴 O CONTEUDO e a unica fonte confiavel do tipo. A extensao vem do NOME do anexo, que o
    remetente escolhe, e o Content-Type do MIME tambem mente: em 19/11/2026 a assinatura de
    e-mail `a66c1adb.png` (nome .png, MIME image/png) era um WebP, e em 18/11 uma `image.png`
    inline era um GIF. A Anthropic confere os bytes e respondeu 400 nas duas — e esse 400,
    lido como "API fora do ar", parou a fila de e-mails financeiros por dois dias.
    """
    if not data:
        return None
    if data.startswith(_PNG_SIGNATURE):
        return "image/png"
    if data.startswith(_JPEG_SIGNATURE):
        return "image/jpeg"
    if data.startswith(_GIF_SIGNATURES):
        return "image/gif"
    if data[:4] == _WEBP_CONTAINER and data[8:12] == _WEBP_FORMAT:
        return "image/webp"
    return None


# 🔴 FONTE UNICA das fontes cuja resposta e JSON (o modelo LEU o documento e devolveu campos),
# em oposicao as de TEXTO cru, que ainda passam pelo Claude em `_build_records_text`.
#
# O motivo de existir: `build_records` roteava por `source in ("pdf_vision", "image_vision")`.
# Ao acrescentar `docx_vision`, esquecer aquela tupla mandaria uma resposta JSON para o parser de
# TEXTO — sem erro, sem excecao, produzindo registro vazio que o pipeline leria como "documento
# sem valor". Falha silenciosa e a pior classe possivel aqui, entao a lista virou constante e
# ganhou guarda de teste.
VISION_SOURCES = ("pdf_vision", "image_vision", "docx_vision")


# Modelo Claude usado tanto na extracao por texto quanto na visao.
CLAUDE_MODEL = "claude-sonnet-4-6"

# Timeout (segundos) por requisicao a Claude API. Sem timeout explicito o SDK
# usa ~10 min/request; num run sincrono que processa muitos PDFs, um request
# travado congela o pipeline inteiro — mesma falha ja resolvida no IMAP.
CLAUDE_API_TIMEOUT_SECONDS = int(os.getenv("CLAUDE_API_TIMEOUT", "90"))

# Teto de tokens da RESPOSTA de extracao (texto e visao usam o mesmo).
#
# Um carne ESCANEADO chega como um PDF unico de N boletos e o split por pagina
# NAO o alcanca: `_payable_pages` depende de TEXTO e devolve 0 num PDF de imagem.
# O documento inteiro vai numa chamada so e o modelo responde um ARRAY com um
# objeto por boleto. Com o teto antigo (1200) a resposta era CORTADA no meio:
# stop_reason='max_tokens' -> JSON invalido -> registro vazio -> o e-mail era
# logado como 'sem_valor'. Ou seja: o modelo LIA os boletos corretamente e o
# pipeline descartava o resultado, culpando o documento.
# Medido em 07/08/2026 nos 3 PDFs "BOLETOS SAMUEL - SHADOW" (6 a 8 paginas):
# ~330 tokens por boleto, 1200 tokens consumidos antes do 3o boleto fechar.
VISION_MAX_TOKENS = int(os.getenv("VISION_MAX_TOKENS", "8000"))

# Tentativas totais da leitura por texto quando o JSON do modelo vem malformado.
JSON_PARSE_ATTEMPTS = 2


class VisionTruncatedError(Exception):
    """Resposta do modelo cortada pelo teto de tokens (stop_reason='max_tokens').

    NAO e falha de API (nao dispara o circuit breaker do lote) NEM documento sem
    valor: e uma extracao INCOMPLETA de UM documento. Vira falha EXPLICITA em vez
    de registro vazio — aproveitar o pedaco parcial gravaria alguns boletos e
    perderia os demais em silencio, que e exatamente o defeito que esta classe
    existe para impedir. O e-mail cai em 'pendente' e reaparece para reprocesso.
    """


# Campos de valor que, em branco no boleto, sao gravados como 0.
VALUE_FIELDS_ZERO = [
    "discount", "other_deductions", "fine_interest",
    "other_additions", "amount_charged",
]


# Erros de nivel de API (credito esgotado, auth invalida, rate-limit, servidor,
# chave ausente) NAO sao falhas de um documento especifico: a API inteira esta
# indisponivel. Isso nao e falha do documento: tratar como tal o daria por perdido
# em vez de adiado. Sinalizamos esse erro a parte para
# o pipeline parar com seguranca (read_emails) em vez de poluir o banco.
class ApiUnavailableError(Exception):
    """API Anthropic indisponivel (credito/auth/rate-limit/servidor/sem chave)."""


# Status HTTP em que a recusa pode descrever O DOCUMENTO enviado, e nao a API.
_HTTP_BAD_REQUEST = 400
_HTTP_REQUEST_TOO_LARGE = 413

# Forma da recusa de CONTEUDO: a API aponta o bloco que recebeu
# ("messages.0.content.0.image.source.base64: The image was specified using the image/png
# media type, but the image appears to be a image/webp image"). E a unica forma MEDIDA
# (18 e 19/11/2026); frase nova so entra aqui depois de confirmada na documentacao de erros.
_DOCUMENT_BLOCK_PATH_RE = re.compile(r"messages\.\d+\.content\.\d+\.(?:image|document)\b")

# Recusa de CONTA que a Anthropic devolve com o MESMO status 400 da recusa de documento
# ("Your credit balance is too low to access the Anthropic API"). Sem este corte, credito
# esgotado seria lido como "documento ruim" e o pipeline gravaria falha em tudo.
_ACCOUNT_ERROR_HINTS = ("credit balance", "billing", "quota")


def _api_rejected_document(exc: Exception) -> bool:
    """True SO quando a API recusou ESTE documento — nao a conta, nao o pedido em geral.

    🔴 LISTA FECHADA, e o default e "indisponivel". Um 400 pode ser do documento (tipo de
    imagem divergente), da CONTA (credito) ou do PEDIDO inteiro (parametro que o modelo deixou
    de aceitar, modelo inexistente). So o primeiro e culpa do arquivo; os outros dois atingem
    TODO documento, e classifica-los aqui faria o pipeline registrar falha em cada e-mail em
    vez de adiar e avisar. Por isso so entra o que foi medido: 413 (corpo grande demais) e o
    400 que aponta o bloco de conteudo enviado. Decide pelo `status_code`, nunca pela
    subclasse — nem todo status tem classe propria exportada pelo SDK.
    """
    try:
        import anthropic
    except ImportError:
        return False
    if not isinstance(exc, anthropic.APIStatusError):
        return False
    status = getattr(exc, "status_code", None)
    if status == _HTTP_REQUEST_TOO_LARGE:
        return True
    if status != _HTTP_BAD_REQUEST:
        return False
    msg = str(exc).lower()
    if any(hint in msg for hint in _ACCOUNT_ERROR_HINTS):
        return False
    return bool(_DOCUMENT_BLOCK_PATH_RE.search(msg))


def _is_api_unavailable(exc: Exception) -> bool:
    """True quando a excecao indica a API inteira indisponivel (nao um documento ruim).

    Decide pela CLASSE, nunca pelo texto: `ApiUnavailableError` ja classificado e todo
    `anthropic.APIError` que NAO seja a recusa de um documento (`_api_rejected_document`).

    🔴 NAO HA HEURISTICA POR SUBSTRING — havia, e era uma segunda porta para o mesmo defeito.
    O nome do arquivo salvo carrega remetente e assunto do e-mail e viaja na mensagem de
    qualquer `OSError`/`ValueError` local: um anexo de "billing@...", um
    "Quota_Condominial.pdf" ou um `PermissionError` de arquivo bloqueado casavam os hints e
    ligavam o circuit breaker, adiando TODOS os e-mails financeiros por causa de um arquivo.
    Toda chamada a API passa pelo SDK (excecao tipada) e a chave ausente levanta
    `ApiUnavailableError` — nao sobra excecao nao tipada que signifique "API fora".
    """
    if isinstance(exc, ApiUnavailableError):
        return True
    if isinstance(exc, VisionTruncatedError):
        return False
    try:
        import anthropic
    except ImportError:
        return False
    if isinstance(exc, anthropic.APIError):
        return not _api_rejected_document(exc)
    return False


def _api_error_record(pdf_path, message: str) -> dict:
    """Registro de falha de API — extraction_source='erro_api'.

    Esse marcador sinaliza ao read_emails para registrar um erro do tipo
    'erro_api' e NAO gravar conta a pagar.
    """
    base = ["source_file", "document_type", "extraction_source",
            "status", "processing_notes", "extracted_at"]
    return {
        "source_file": pdf_path.name,
        "document_type": "ERRO_API",
        "extraction_source": "erro_api",
        "status": "falha",
        "processing_notes": f"ERRO_API: {message}"[:500],
        "extracted_at": datetime.now(timezone.utc).isoformat(),
        **{c: None for c in CSV_COLUMNS if c not in base},
    }


# --- Sonda de saude da API ---
# Timeout (segundos) da sonda. Curto: ela so precisa separar "a API responde" de "nao responde".
API_PROBE_TIMEOUT_SECONDS = int(os.getenv("CLAUDE_API_PROBE_TIMEOUT", "20"))
# Lado (pixels) da imagem da sonda. Minimo que ainda e uma imagem de verdade.
_PROBE_IMAGE_SIDE = 8


def _probe_png_bytes(side: int = _PROBE_IMAGE_SIDE) -> bytes:
    """PNG valido minimo (cinza 8 bits, `side` x `side`, branco) — o conteudo da sonda.

    Gerado em vez de embutido em base64: um literal opaco nao se revisa nem se testa.
    """
    import struct
    import zlib

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0)   # 8 bits, tipo 0 = cinza
    scanlines = (b"\x00" + b"\xff" * side) * side                 # filtro 0 + pixels brancos
    return (_PNG_SIGNATURE + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b""))


def api_health_probe() -> tuple[bool, str | None]:
    """A API responde a uma requisicao MINIMA? Devolve `(True, None)` ou `(False, motivo)`.

    🔴 POR QUE EXISTE. Quando a extracao de UM e-mail falha com erro "de indisponibilidade",
    o pipeline precisa saber se a API caiu (adiar todos os financeiros e avisar) ou se so
    AQUELE documento a derruba (timeout num scan pesado, 500 num PDF malformado, 400 que a
    lista fechada de `_api_rejected_document` nao conhece). Sem esta pergunta, um unico e-mail
    capturava a fila inteira a cada run — o incidente de 18 a 21/11/2026.

    Espelha a requisicao REAL (mesmo modelo, mesma `temperature`, um bloco de imagem): um 400
    sistemico — parametro que o modelo deixou de aceitar, modelo inexistente — falha aqui
    tambem, e continua sendo tratado como indisponibilidade. `max_retries=0` e timeout curto:
    a sonda nao pode custar mais que a falha que ela investiga.

    NUNCA levanta: qualquer falha da sonda e a resposta "nao saudavel".
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return False, "ANTHROPIC_API_KEY não definida no .env"
    try:
        import anthropic
        import base64
        client = anthropic.Anthropic(api_key=api_key, timeout=API_PROBE_TIMEOUT_SECONDS,
                                     max_retries=0)
        client.messages.create(
            model=CLAUDE_MODEL, max_tokens=1, temperature=0,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {
                    "type": "base64", "media_type": "image/png",
                    "data": base64.standard_b64encode(_probe_png_bytes()).decode()}},
                {"type": "text", "text": "ok"},
            ]}],
        )
        return True, None
    except Exception as e:  # noqa: BLE001
        # A sonda responde "saudavel ou nao": toda falha, esperada ou nao, e a resposta "nao".
        log.warning(f"  Sonda da API Anthropic falhou: {e}")
        return False, str(e)[:200]

# Schema unico de extracao (texto e visao usam o mesmo).
EXTRACTION_PROMPT = (
    "Analise este documento financeiro brasileiro (normalmente um boleto) e "
    "retorne APENAS um JSON valido, sem markdown e sem explicacoes.\n"
    "FORMATO DA RESPOSTA: se o arquivo contiver UM unico pagavel, retorne UM OBJETO "
    "JSON. Se contiver VARIOS pagaveis (carne, lote de boletos escaneados, uma "
    "pagina por boleto), retorne um ARRAY JSON com UM OBJETO POR PAGAVEL — nunca "
    "resuma varios boletos num objeto so e nunca some os valores deles. Paginas de "
    "instrucoes/demonstrativo, sem valor e sem linha digitavel, NAO entram no array.\n"
    "Cada objeto tem EXATAMENTE estes campos:\n"
    "- document_type: identifique o tipo EXATO do documento. Use um dos valores abaixo.\n"
    "  Tipos gerais: boleto (cobrancas bancarias, carnes, faturas de servico avulso) | "
    "seguro (apolices, premios de seguro) | fechamento (extrato mensal, fatura de fechamento) | "
    "CT-e (Conhecimento de Transporte, DACTE) | NF-e (DANFE, Nota Fiscal Eletronica) | "
    "nfse (Nota Fiscal de Servicos Eletronica) | recibo | contrato | "
    "honorários (recibo/cobranca de honorarios advocaticios, contabeis ou profissionais) | "
    "container (frete/demurrage/movimentacao de conteineres) | "
    "multa (multa/penalidade/juros avulsos, auto de infracao) | outro\n"
    "  Tributos — use o subtipo especifico quando identificado. IMPORTANTE: para guias "
    "estaduais quase identicas (DAR / DARE, GARE, GNRE), copie EXATAMENTE o acronimo IMPRESSO "
    "no cabecalho/titulo do documento — NUNCA infira pelo estado nem troque um pelo outro. "
    "ATENCAO ao PREFIXO: 'DAR' e 'DARF' sao tipos DIFERENTES — se o cabecalho diz apenas "
    "'DAR' (ex.: 'DOCUMENTO DE ARRECADACAO - DAR MODELO 1 - AUT'), responda 'DAR', NUNCA "
    "'DARF':\n"
    "  DARF (Documento de Arrecadacao de Receitas Federais) | "
    "GPS (Guia da Previdencia Social) | "
    "DAS (Simples Nacional, SIMEI, Documento de Arrecadacao do Simples) | "
    "GRU (Guia de Recolhimento da Uniao) | "
    "DAE (Documento de Arrecadacao do eSocial) | "
    "DAR / DARE (Documento de Arrecadacao estadual — vale para as DUAS formas impressas: "
    "'DARE'/'Documento de Arrecadacao de Receitas Estaduais' e 'DAR'/'DAR MODELO 1'/"
    "'DAR-1/AUT'/'DAR avulso', comum em guias de Junta Comercial e SEFAZ estadual) | "
    "GNRE (Guia Nacional de Recolhimento de Tributos Estaduais) | "
    "IPVA (Guia de IPVA) | IPTU (Guia de IPTU) | "
    "DAM / DUAM (Documento de Arrecadacao Municipal) | "
    "ISS (Guia de ISS, Imposto Sobre Servicos) | "
    "ITBI (Guia de ITBI, Imposto de Transmissao de Bens Imoveis) | "
    "GARE (Guia de Arrecadacao de Receitas Estaduais) | "
    "tributo (qualquer outro documento de arrecadacao tributaria nao identificado acima)\n"
    "- supplier_name: nome do BENEFICIARIO/CEDENTE/FORNECEDOR (quem RECEBE). "
    "Preferencia: label 'fornecedor' > 'beneficiario final' > 'beneficiario' > 'cedente' > 'remetente'. "
    "NUNCA use o pagador/sacado.\n"
    "- supplier_cnpj: CNPJ do BENEFICIARIO (apenas digitos, 14 caracteres). "
    "Prefira identificar o CNPJ no formato mascarado com 18 caracteres (XX.XXX.XXX/XXXX-XX). "
    "Em boletos, procure o campo 'CNPJ Beneficiario', 'CNPJ/CPF' do beneficiario/cedente "
    "ou o campo 'Beneficiario Final' seguido de CNPJ/CPF (formato Banco Inter). "
    "O texto pode conter anotacoes '[RTL: XX.XXX.XXX/XXXX-XX]' que indicam o valor corrigido. "
    "Retorne null se nao houver. NUNCA use o CNPJ do pagador/sacado.\n"
    "- supplier_cpf: CPF do BENEFICIARIO (apenas digitos, 11 caracteres). "
    "Prefira o formato mascarado com 14 caracteres (XXX.XXX.XXX-XX). "
    "Somente quando beneficiario for pessoa fisica sem CNPJ. NUNCA o do pagador.\n"
    "- invoice_number: identificador principal do documento. "
    "Para boletos bancarios (boleto, seguro, fatura): use o 'Nr. do Documento' / "
    "'N do Documento' / 'Numero do Documento' da ficha de compensacao — o numero que o "
    "beneficiario deu ao titulo, ex: 'NF16751-7', '96325/1', '6173-01'. "
    "NUNCA use o 'Nosso Numero' aqui (ele vai no campo nosso_numero), EXCETO quando o "
    "boleto nao tiver campo de numero do documento. "
    "Para NF-e/NFS-e: numero da nota fiscal. "
    "Para outros: qualquer campo rotulado 'n documento', 'numero documento', "
    "'documento', 'fatura', 'numero da fatura', 'n fatura' ou 'n do documento'. "
    "NUNCA use um CNPJ (XX.XXX.XXX/XXXX-XX) como invoice_number. "
    "NUNCA retorne a Especie do Documento (siglas DM, DMI, DS, NP, RC, LC). "
    "Use null se ausente.\n"
    "- issue_date: data de emissao do documento. Labels: 'Data do Documento', "
    "'Data de Emissao', 'Emissao', 'Data Emissao'. Formato YYYY-MM-DD.\n"
    "- due_date: data de vencimento. Labels: 'Vencimento', 'Data de Vencimento', "
    "'Data Vencimento'. NAO confundir com 'Data do Documento' (issue_date) "
    "nem com 'Data do Processamento'. Formato YYYY-MM-DD. "
    "EXCECAO — GUIA DE ARRECADACAO (GNRE, DARE, GARE, DARF, DAM/DUAM e afins): use a "
    "data-limite de pagamento, rotulada 'Documento Valido para pagamento' / 'Valido para "
    "pagamento ate' / 'Pagar ate'. Nessas guias 'Data de Vencimento' e o vencimento do "
    "TRIBUTO (ja passou, e o que gera os juros) e NAO deve ser usado.\n"
    "- payment_deadline: TRANSCREVA a data que aparece sob o rotulo 'Documento Valido para "
    "pagamento' / 'Valido para pagamento ate' / 'Pagar ate' / 'Pague ate' / 'Data limite "
    "para pagamento'. Formato YYYY-MM-DD. null quando o documento NAO tiver esse rotulo. "
    "Nao escolha nem interprete: copie o que esta impresso ali. Numa guia de arrecadacao "
    "essa data e a MESMA que voce ja pos em due_date pela excecao acima — devolva as duas, "
    "e nao mude o due_date por causa deste campo. Se o rotulo nao existir, este campo e "
    "null e o due_date segue a regra normal.\n"
    "- amount: Valor do Documento (numero decimal com ponto). Em recibo/comprovante "
    "de postagem (Correios), use o 'Valor do porte' / 'Valor total' do recibo. "
    "EXCECAO — GUIA DE ARRECADACAO (GNRE, DARE, GARE, DARF, DAM/DUAM e afins): use o "
    "'Total a Recolher' / 'Valor Total' (principal + atualizacao monetaria + juros + "
    "multa), NUNCA o 'Valor Principal' isolado.\n"
    "- discount: (-) Desconto / Abatimentos (decimal; 0 se em branco)\n"
    "- other_deductions: (-) Outras deducoes (decimal; 0 se em branco)\n"
    "- fine_interest: (+) Mora / Multa (decimal; 0 se em branco)\n"
    "- other_additions: (+) Outros acrescimos (decimal; 0 se em branco)\n"
    "- amount_charged: (=) Valor cobrado (decimal; 0 se em branco)\n"
    "- nosso_numero: Nosso Numero (texto)\n"
    "- barcode: TRANSCREVA a LINHA DIGITAVEL exatamente como impressa, digito a digito. "
    "Em boletos bancarios ela tem 47 digitos e aparece acima ou abaixo do codigo de barras, "
    "no formato XXXXX.XXXXX XXXXX.XXXXXX XXXXX.XXXXXX X XXXXXXXXXXXXXX; em guias de "
    "arrecadacao tem 48 digitos, em 4 blocos. Retorne apenas os digitos (sem pontos, "
    "espacos ou separadores). NUNCA converta, reordene ou resuma os digitos: nao transforme "
    "a linha digitavel de 47 em codigo de barras de 44 nem remova digitos verificadores — a "
    "conversao e feita depois, por codigo. So devolva 44 digitos quando o documento NAO "
    "imprimir a linha digitavel e voce estiver lendo o codigo de barras/chave de acesso. "
    "null se ausente.\n"
    "- payment_method: boleto|pix|ted|cartao|outro. IMPORTANTE: se o documento e um "
    "boleto/guia com codigo de barras ou linha digitavel E TAMBEM mostra um QR Code "
    "PIX ou 'PIX copia e cola', classifique como 'boleto' (nao 'pix') e extraia a "
    "linha digitavel no campo barcode. So use 'pix' quando NAO houver codigo de barras "
    "nem linha digitavel de boleto/arrecadacao.\n"
    "- competence_date: competencia no formato YYYY-MM, ou null\n"
    "- currency: moeda (BRL por padrao)\n"
    "- payer_name: nome do SACADO/PAGADOR (quem PAGA o documento). "
    "NUNCA use o beneficiario/cedente.\n"
    "- payer_cnpj: CNPJ do SACADO/PAGADOR (apenas digitos). NUNCA o do beneficiario.\n"
    "- description: texto das Instrucoes/observacoes do beneficiario\n"
    "REGRAS ESPECIFICAS PARA CT-e / DACTE (Conhecimento de Transporte Eletronico) — "
    "o documento tem varias partes, escolha corretamente:\n"
    "  - PRIORIDADE DO CEDENTE DO BOLETO: se o documento for uma FATURA/BOLETO de transporte "
    "(tem linha digitavel, campo 'Cedente', 'Beneficiario' ou 'Nosso Numero') que AGREGA um ou "
    "mais CT-e, o supplier_name/supplier_cnpj e o CEDENTE/BENEFICIARIO DO BOLETO — a "
    "transportadora que EMITE A FATURA e RECEBE o pagamento (ex: 'CAMPINENSE TRANSPORTE DE "
    "CARGAS LTDA') — NUNCA o EMITENTE do CT-e agregado (transportadora subcontratada que "
    "aparece no bloco 'IDENTIFICACAO DO EMITENTE'). A regra de EMITENTE abaixo vale SOMENTE "
    "para um DACTE/CT-e PURO, sem boleto/fatura de cobranca.\n"
    "  - supplier_name / supplier_cnpj (CT-e PURO, sem boleto): use o EMITENTE / TRANSPORTADORA "
    "(bloco 'IDENTIFICACAO DO EMITENTE' — a empresa de transporte que emite o CT-e e RECEBE o "
    "frete, ex: 'RODONAVES TRANSPORTES E ENCOMENDAS LTDA'). NUNCA use REMETENTE, "
    "DESTINATARIO nem TOMADOR DO SERVICO (esses sao quem PAGA o frete).\n"
    "  - amount: use o VALOR TOTAL DO SERVICO / VALOR DO FRETE / VALOR A RECEBER (custo do "
    "frete). NUNCA use o VALOR TOTAL DA MERCADORIA / VALOR DA CARGA (valor dos produtos).\n"
    "  - invoice_number: o NUMERO do CT-e (campo 'NUMERO', ex: 61304241), nunca a chave de "
    "acesso de 44 digitos.\n"
    "  - issue_date: 'DATA E HORA DE EMISSAO' do CT-e.\n"
    "  - due_date: CT-e normalmente NAO tem vencimento — retorne null.\n"
    "  - payer_name / payer_cnpj: o TOMADOR DO SERVICO ou o REMETENTE.\n"
    "Use null para campos de TEXTO ausentes e 0 para os campos de VALOR em branco."
)

_DAM_DUAM = "DAM / DUAM"
# DAR / DARE — entrada UNICA do Documento de Arrecadacao estadual: os dois acronimos
# nomeiam o mesmo instrumento e variam por estado (migration 133, que consolidou o antigo
# 'dare'). Mesmo padrao de _DAM_DUAM.
_DAR_DARE = "DAR / DARE"
_HONORARIOS = "honorários"
_CONTAINER = "container"

def _ns(s: str) -> str:
    """normalize_search equivalente em Python: remove acentos + lowercase."""
    return unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().strip().lower()

# Chaves normalizadas via _ns() para lookup case+accent insensitive.
_DOC_TYPE_NORM = {
    _ns("boleto"):     "boleto",
    _ns("ct-e"):       "cte",
    _ns("cte"):        "cte",
    _ns("nf-e"):       "nfe",
    _ns("nfe"):        "nfe",
    _ns("nfse"):       "nfse",
    _ns("tributo"):    "tributo",
    _ns("seguro"):     "seguro",
    _ns("recibo"):     "recibo",
    _ns("contrato"):   "contrato",
    _ns("fatura"):     "boleto",   # fatura de servico = boleto bancario
    _ns("fechamento"): "boleto",   # extrato de fechamento = boleto
    _ns("cobranca"):   "boleto",
    _ns("cobrança"):   "boleto",
    _ns("outros"):     "outro",
    _ns("outro"):      "outro",
    # Honorários (serviços profissionais — advocatícios/contábeis); pagamento PIX.
    _ns("honorario"):              _HONORARIOS,
    _ns("honorarios"):             _HONORARIOS,
    _ns("honorarios advocaticios"): _HONORARIOS,
    _ns("recibo de honorarios"):   _HONORARIOS,
    # Container (frete/demurrage/movimentação de contêineres).
    _ns("container"):  _CONTAINER,
    _ns("conteiner"):  _CONTAINER,
    _ns("contêiner"):  _CONTAINER,
    # Subtipos de tributo
    _ns("darf"):            "DARF",
    _ns("gps"):             "GPS",
    _ns("das"):             "DAS",
    _ns("simples nacional"): "DAS",
    _ns("simei"):           "DAS",
    _ns("gru"):             "GRU",
    _ns("dae"):             "DAE",
    _ns("dare"):            _DAR_DARE,
    _ns("gnre"):            "GNRE",
    _ns("ipva"):            "IPVA",
    _ns("iptu"):            "IPTU",
    _ns("dam"):             _DAM_DUAM,
    _ns("duam"):            _DAM_DUAM,
    _ns("dam / duam"):      _DAM_DUAM,
    _ns("iss"):             "ISS",
    _ns("itbi"):            "ITBI",
    _ns("gare"):            "GARE",
    # DAR — variantes do mesmo tipo estadual de _ns("dare") acima (migration 133).
    # 🔴 ESTE E' O VETOR PRIMARIO do tipo, e e' seguro porque _DOC_TYPE_NORM e' lookup
    # EXATO por dict: "darf" e' CHAVE DISTINTA e continua ganhando. Trocar este dict por
    # prefixo/startswith faria todo DARF virar DAR / DARE.
    # As variantes cobrem o que o modelo pode devolver copiando o cabecalho impresso.
    _ns("dar"):                 _DAR_DARE,
    _ns("dar-1"):               _DAR_DARE,
    _ns("dar 1"):               _DAR_DARE,
    _ns("dar modelo 1"):        _DAR_DARE,
    _ns("dar modelo 1 - aut"):  _DAR_DARE,
    _ns("dar/aut"):             _DAR_DARE,
    _ns("dar-1/aut"):           _DAR_DARE,
    _ns("dar avulso"):          _DAR_DARE,
    _ns("dar / dare"):          _DAR_DARE,
    # Multa / penalidade avulsa (auto de infracao, juros/multa isolados).
    _ns("multa"):           "multa",
    _ns("penalidade"):      "multa",
    # Cartorio — custas de tabelionato/registro/protesto. _ns() remove o acento na
    # CHAVE; o VALOR "cartório" (com acento) sobrevive ao .lower() de _normalize_doc_type
    # e casa o CHECK/enum.
    _ns("cartorio"):        "cartório",
    _ns("tabelionato"):     "cartório",
    # Cheque — o cheque como documento da conta (migration 086). Só normaliza o rótulo
    # EXPLICITO "cheque"; nao ha auto-classificacao pela palavra no corpo/assunto (evita
    # falso positivo com o payment_method 'cheque').
    _ns("cheque"):          "cheque",
    # Comprovante — comprovante/recibo como documento da conta (migration 087). Só normaliza
    # o rotulo EXPLICITO "comprovante"; nao ha auto-classificacao pela palavra no corpo/
    # assunto (evita conflito com subject_is_payment_confirmation, que ja IGNORA e-mail de
    # "comprovante de pagamento" antes de extrair).
    _ns("comprovante"):     "comprovante",
}

def _normalize_doc_type(raw: str) -> str:
    """Normaliza document_type para valores aceitos pelo CHECK constraint da tabela.

    Aplica _ns() tanto na chave (field) quanto no valor buscado (value) — case e accent insensitive.
    Sempre retorna minúsculo — CHECK constraint e frontend usam lower().
    """
    return _DOC_TYPE_NORM.get(_ns(raw or "outro"), "outro").lower()


# Guias de arrecadacao/tributo: nao tem "data de emissao" significativa — o que
# importa e a competencia (apuracao) e o vencimento. O issue_date extraido nessas
# guias costuma ser um campo errado (validade, periodo de apuracao); nulo e mais
# correto do que uma data incorreta, e ordena de forma previsivel em /consulta.
TAX_DOC_TYPES = {
    _normalize_doc_type(t) for t in (
        "tributo", "dar", "darf", "gps", "das", "gru", "dae", "dare", "gnre",
        "ipva", "iptu", "dam", "duam", "iss", "itbi", "gare", "simples nacional",
    )
}

# Codigos de pagamento FEBRABAN: modulo proprio, SEM dependencias pesadas — o caminho do
# corpo do e-mail importa `febraban` direto, sem arrastar pandas/pdfplumber. Reexportado
# aqui para que todo call site (e teste) que ja usava `extract_pdf.<nome>` siga valendo.
from febraban import (  # noqa: F401 — reexport intencional
    _coerce_date, _due_date_plausible, _normalize_barcode_format,
    amount_from_arrecadacao, amount_from_barcode, arrecadacao_44,
    arrecadacao_dv_refuted, arrecadacao_line_is_consistent, arrecadacao_value_refuted,
    BARCODE_DISCARDED_NOTE_PREFIX, DAMSP_DUE_NOTE_PREFIX, damsp_due_date, damsp_due_date_note,
    authoritative_barcode_due_date, barcode_discarded_note,
    barcode_due_date_supersedes, barcode_dv_refuted, barcode_was_discarded, is_tax_guide,
    due_date_corrected_from, due_date_corrected_note, due_date_extension_note,
    strip_due_date_notes,
    barcode_from_printed_line, barcode_self_refuted, due_date_from_barcode,
    extract_linha_digitavel, is_bank_slip_on_federal_guide, is_boleto_barcode, normalize_barcode,
    normalize_barcode_allow_misread,
)

# Chave de acesso SEFAZ (NF-e/CT-e/CF-e/NFC-e): mesmo padrao do `febraban` — modulo sem
# dependencias, reexportado aqui. NAO confundir os dois DVs: o do boleto fica na posicao 4
# (resto => 1) e o da SEFAZ na 43 (resto => 0); trocar um pelo outro devolve veredito
# plausivel e errado, sem levantar erro.
from fiscal_key import (  # noqa: F401 — reexport intencional
    ACCESS_KEY_LEN, FISCAL_MODELS, access_key_dv_ok, extract_access_keys,
    parse_access_key,
)

# Anexo .docx (ZIP+XML): mesmo padrao dos tres acima — modulo sem dependencia, importado NO TOPO.
# A assimetria com o `read_emails` (que resolve `cte_content` de forma lazy, degradando com aviso)
# e deliberada: aqui um deploy que esqueca `docx_content.py` estoura no import, alto e cedo, em vez
# de produzir extracao silenciosamente pior. Por isso a ORDEM DE COPIA do deploy manda o modulo
# novo PRIMEIRO — ver a skill `deploy-producao`.
from docx_content import (  # noqa: F401 — reexport intencional
    docx_largest_image, docx_text, is_docx,
)






















def apply_barcode_due_date(rec: dict) -> bool:
    """Vencimento pelo FATOR do codigo de barras — quando a politica canonica disser que ele
    vence a data LIDA do documento.

    O fator e deterministico e imune a inversao dia/mes do Vision/OCR, mas NAO acompanha uma
    PRORROGACAO: o beneficiario reimprime a data nova (e os juros "a partir de" dela) mantendo
    o fator ORIGINAL na linha digitavel. Quem arbitra e `barcode_due_date_supersedes` (fonte
    unica, compartilhada com `read_emails._apply_barcode_due_date`); aqui so se aplica a
    decisao. Barcode mal lido (valor divergente) nem chega ate ela —
    `authoritative_barcode_due_date` ja devolve None (id 463).

    Duas saidas, NENHUMA silenciosa: sobrescreve com nota, ou PRESERVA a data lida com a nota
    de divergencia. Retorna True somente quando ALTEROU a data.

    🔴 A nota e ESTADO, nao evento: a anterior e REMOVIDA (`strip_due_date_notes`) antes de a
    nova entrar. Isso cobre as duas passagens do caminho de texto (builder e pos-processamento)
    e, principalmente, o caso em que `apply_text_due_date` troca a data DEPOIS — ali a nota
    escrita aqui passaria a citar um vencimento que o registro nao tem mais. A conta 1613
    gravou duas notas contraditorias por esse caminho."""
    bc_due = authoritative_barcode_due_date(
        rec.get("barcode"), rec.get("amount"),
        rec.get("issue_date") or rec.get("extracted_at"),
        issue_date=rec.get("issue_date"))
    if not bc_due:
        return False
    cur = str(rec.get("due_date") or "")[:10]
    if cur == bc_due:
        return False
    # A nota de vencimento e ESTADO: a anterior sai antes de a nova entrar (ver
    # `strip_due_date_notes`). Sem isso ficavam duas, com datas diferentes, e a mais antiga
    # citava uma data que o registro nao tem mais — o `apply_text_due_date` roda DEPOIS desta
    # funcao e pode trocar a data de novo.
    rec["processing_notes"] = strip_due_date_notes(rec.get("processing_notes"))
    if not barcode_due_date_supersedes(cur, bc_due, rec.get("issue_date"),
                                       tax_guide=is_tax_guide(rec.get("document_type"))):
        _append_note(rec, due_date_extension_note(cur, bc_due))
        return False
    rec["due_date"] = bc_due
    _drop_absent_due_date_note(rec)
    _append_note(rec, due_date_corrected_note(cur, bc_due))
    return True


# Vencimento IMPRESSO no texto do boleto: ancorado no rotulo "Vencimento" (ignora "Data do
# Documento"/"Data Movto"). Ate 80 chars sem digito/barra entre o rotulo e a data (o texto
# "PAGAVEL... APOS O" costuma se intercalar). DOTALL p/ cruzar linhas.
_TEXT_DUE_RE = re.compile(r"(?i)\bvencimento\b[^\d/]{0,80}?(\d{2}/\d{2}/\d{4})", re.DOTALL)


def extract_due_date_from_text(text) -> "str | None":
    """Vencimento IMPRESSO extraido DETERMINISTICAMENTE do texto do PDF (rotulo 'Vencimento').
    Prioriza a analise do PDF REAL sobre o LLM e o fator do barcode — a data impressa e a verdade
    do boleto (ex.: securitizado/renegociado com fator STALE, id 473/474 HYOSUNG). Retorna
    'YYYY-MM-DD' ou None. So faz sentido em PDF de TEXTO (no Vision o `raw` e o JSON, nao o boleto)."""
    if not text:
        return None
    m = _TEXT_DUE_RE.search(text)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None


# Data-LIMITE de pagamento de uma GUIA DE ARRECADACAO. Numa GNRE convivem DUAS datas, e a
# util e a segunda:
#   "Data de Vencimento"            = vencimento do TRIBUTO (ja passou; e o que gera os juros)
#   "Documento Valido para pagamento" = ate quando ESTA guia pode ser paga pelo valor impresso
# Gravar a primeira produzia guia "vencida" no mesmo instante em que era emitida — medido:
# 31 das 32 GNRE tinham vencimento ANTERIOR a propria emissao.
# Rotulos aceitos sao ancorados em "pagamento"/"pagar" para nao casar "valido ate" de outra
# coisa (certidao, garantia). Ate 40 chars sem digito/barra entre o rotulo e a data.
_TEXT_PAYMENT_DEADLINE_RE = re.compile(
    r"(?i)(?:documento\s+v[aá]lido\s+para\s+pagamento"
    r"|v[aá]lid[oa]\s+para\s+pagamento(?:\s+at[eé])?"
    r"|pag(?:ar|ue|amento)\s+at[eé]"
    r"|data\s+limite\s+(?:de|para)\s+pagamento)"
    r"[^\d/]{0,40}?(\d{2}/\d{2}/\d{4})",
    re.DOTALL,
)


def extract_payment_deadline_from_text(text) -> "str | None":
    """Data-limite de pagamento IMPRESSA no texto ('Documento Válido para pagamento').

    Determinística, como `extract_due_date_from_text` — só muda o rótulo. Retorna
    'YYYY-MM-DD' ou None. Só faz sentido sobre TEXTO do documento: no caminho visual o
    `raw` é o JSON do modelo, e a data-limite chega pelo campo `payment_deadline`
    (ver `apply_arrecadacao_deadline`)."""
    if not text:
        return None
    m = _TEXT_PAYMENT_DEADLINE_RE.search(text)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None


def _append_note(rec: dict, note: str) -> None:
    """Acrescenta uma nota de auditoria a `processing_notes`, preservando as anteriores.

    Idioma que estava duplicado em cada `apply_*`; num lugar so para que nenhuma correcao
    nova sobrescreva a nota da anterior por descuido."""
    rec["processing_notes"] = (
        f'{rec["processing_notes"]} | {note}' if rec.get("processing_notes") else note
    )


def _append_note_once(rec: dict, note: str) -> None:
    """`_append_note` IDEMPOTENTE: nao repete uma nota que ja esta em `processing_notes`.

    O caminho de TEXTO passa pelo mesmo `apply_*` duas vezes (uma no builder, outra no
    pos-processamento do documento inteiro), e a nota de vencimento saia duplicada — a conta
    1613 gravou a mesma frase duas vezes, em duas grafias. Nota repetida nao e cosmetica: ela
    e o que o operador le na coluna 'Observações' para decidir se confere o papel."""
    if note in (rec.get("processing_notes") or ""):
        return
    _append_note(rec, note)


def _iso_date(value) -> "str | None":
    """Data 'YYYY-MM-DD' a partir de um valor de PROCEDENCIA NAO CONFIAVEL, ou None.

    Aceita ISO ('2026-07-31', com ou sem sufixo de hora) e o formato brasileiro
    ('31/07/2026'); qualquer outra coisa — prosa, data impossivel ('32/13/2026'), vazio —
    devolve None. Existe porque a data-limite do caminho VISUAL vem do MODELO, e dado que
    entra de fora e validado ANTES de ser usado: gravar texto arbitrario em `due_date`
    empurraria a falha para o INSERT no PostgREST, longe da causa.

    🔴 O QUE VEM DEPOIS DOS 10 PRIMEIROS CHARS PRECISA SER SEPARADOR DE HORA. O parse
    era por PREFIXO, entao '31/07/20260' e '2026-07-3199' — um digito a mais, que e a
    assinatura de um deslocamento na transcricao — passavam como 2026-07-31, com o
    excedente descartado em silencio: o valor MALFORMADO virava uma data plausivel em vez
    de virar None. Sufixo de hora ('T00:00:00', ' 12:00') continua valendo, que e a forma
    como um timestamp ISO chega."""
    if value in (None, ""):
        return None
    s = str(value).strip()
    if not s:
        return None
    for fmt, corte in (("%Y-%m-%d", 10), ("%d/%m/%Y", 10)):
        resto = s[corte:]
        if resto and resto[0] not in ("T", "t", " "):
            continue
        try:
            return datetime.strptime(s[:corte], fmt).date().isoformat()
        except ValueError:
            continue
    return None


# Folga MEDIDA entre a data-limite de pagamento e o vencimento do tributo na MESMA guia:
# 0 a 3 dias nas 31 guias do acervo. E |due_date - data de extracao| nas 38 guias lidas por
# Vision: -11 a +16 dias (988 contas do acervo inteiro, ZERO acima de 180). O teto abaixo e
# ~60x a folga medida e ~11x o extremo observado.
_ARRECADACAO_DEADLINE_MAX_GAP_DAYS = 180


def arrecadacao_deadline_refuted(deadline, doc_due_date) -> bool:
    """A data-limite TRANSCRITA pelo modelo se refuta contra a data do documento?
    (True = implausivel.)

    Contraparte de `arrecadacao_value_refuted` para a OUTRA METADE da regra da guia, e com
    a MESMA semantica de nome: False significa NAO REFUTADA (confere OU nao ha o que
    refutar), nunca "correta".

    Por que so o caminho VISUAL precisa dela: no TEXTO a data-limite sai de um regex sobre
    o proprio documento (`extract_payment_deadline_from_text`, deterministico); no VISUAL
    ela e TRANSCRITA pelo modelo e o `_iso_date` valida so a FORMA. Um digito de ANO
    trocado atravessa a validacao inteira — e o estrago nao e simetrico ao do valor:
    'payment_deadline' de 2126 grava um vencimento que NUNCA chega, e a conta desaparece
    de todo KPI, do aging e da cobranca sem levantar erro nenhum; 2016 a faz nascer
    vencida ha dez anos. Era a assimetria que sobrou do conserto do Vision — o VALOR ganhou
    segunda barreira, a DATA nao tinha nenhuma.

    O cruzamento e com a data que o MODELO leu do MESMO documento (o vencimento do
    tributo): as duas convivem na mesma guia e estao a DIAS uma da outra. Erro de ANO
    desloca por 365 dias ou mais e nao sobrevive ao teto. Erro de MES ou DIA (ate ~31 dias)
    NAO e separavel de uma validade longa legitima, e esta guarda deliberadamente nao
    tenta pega-lo — declarar o que ela nao cobre e parte do contrato.

    DUAS direcoes, ao contrario da guarda de VALOR: la refutar o lado oposto preservaria o
    numero errado do LLM (o estrago original); aqui a recusa preserva a data do DOCUMENTO
    nos dois sentidos, entao nenhuma direcao e perigosa.

    O QUE ELA PROVA e COERENCIA ENTRE DUAS LEITURAS, nao correcao de nenhuma delas: as
    duas datas vem do MESMO modelo. Se quem ele errou foi a REFERENCIA, a recusa cai sobre a
    data-limite BOA — e o registro fica com o vencimento do tributo, que e o estado anterior
    a esta correcao, visivel e anotado. E a direcao conservadora do erro: incoerencia entre
    duas leituras nao diz QUAL delas errou, e preservar o que ja estava gravado e a unica
    escolha que nao inventa informacao.

    Retorna False quando nao ha o que refutar: sem data-limite legivel, ou sem data do
    documento com que cruzar (o modelo nao leu o vencimento do tributo)."""
    d = _iso_date(deadline)
    r = _iso_date(doc_due_date)
    if d is None or r is None:
        return False                    # nada com que cruzar
    gap = abs((date.fromisoformat(d) - date.fromisoformat(r)).days)
    return gap > _ARRECADACAO_DEADLINE_MAX_GAP_DAYS


def _damsp_code_due(rec: dict) -> "str | None":
    return damsp_due_date(rec.get("barcode"), rec.get("amount"),
                          rec.get("issue_date") or rec.get("extracted_at"))


def apply_damsp_due_date(rec: dict) -> bool:
    """Vencimento pelo codigo de barras da guia de Sao Paulo. True somente quando a data MUDOU.

    Deterministico, entao vence a data lida pelo modelo ou pelo regex, com nota."""
    code_due = _damsp_code_due(rec)
    if code_due is None:
        return False
    _drop_absent_due_date_note(rec)
    current = rec.get("due_date")
    if str(current or "").startswith(code_due):
        return False
    rec["processing_notes"] = strip_due_date_notes(rec.get("processing_notes"))
    rec["due_date"] = code_due
    _append_note(rec, damsp_due_date_note(current, code_due))
    _settle_due_date_dependents(rec)            # o numero sintetico embute o vencimento
    return True


def apply_arrecadacao_deadline(rec: dict, deadline, *, doc_due_date=None) -> bool:
    """Data-LIMITE de pagamento da GUIA DE ARRECADACAO — a regra canonica, num lugar so.

    Numa guia convivem DUAS datas: "Data de Vencimento" e o vencimento do TRIBUTO (ja
    passou; e o que gera os juros) e "Documento Valido para pagamento" e ate quando ESTA
    guia pode ser paga. Adotar a primeira fazia a conta NASCER vencida — 31 das 32 GNRE.

    🔴 O GATE E O BARCODE, nunca o `document_type` do LLM: so age quando `arrecadacao_44`
    reconhece um codigo de arrecadacao. Num boleto comum um "valido para pagamento ate"
    significa outra coisa, e sobrepor o vencimento seria regressao.

    🔴 FONTE UNICA das DUAS procedencias da data. O caminho de TEXTO a extrai por regex
    (`extract_payment_deadline_from_text`, deterministico) e o VISUAL a recebe do campo
    `payment_deadline` do modelo — mas a DECISAO de adota-la e sempre desta funcao. Uma
    segunda copia da regra divergiria no primeiro ajuste, e o sintoma seria a guia de um
    dos caminhos voltar a nascer vencida, sem erro nenhum.

    🔴 `doc_due_date` e a CONTRAPROVA, e SO o caminho VISUAL a passa: la a data vem
    TRANSCRITA pelo modelo e cruza com o vencimento que ele leu do MESMO documento (ver
    `arrecadacao_deadline_refuted`). O caminho de TEXTO nao passa nada — a data de la e
    deterministica, e uma guarda ali custaria correcoes boas, exatamente pelo mesmo motivo
    que o `ocr_barcode` da guarda de VALOR e opt-in. Recusada a data, o vencimento ja
    gravado e PRESERVADO e a divergencia vai para `processing_notes`: nunca silenciosa.

    NAO passa por `_due_date_plausible` de proposito — ver `apply_text_due_date`.
    Idempotente: devolve True somente quando a data MUDOU.

    Guia de Sao Paulo (`damsp_due_date`): a data do CODIGO vence a transcrita/impressa."""
    if _damsp_code_due(rec) is not None:
        return apply_damsp_due_date(rec)
    if arrecadacao_44(rec.get("barcode")) is None:
        return False
    iso = _iso_date(deadline)
    if iso is None:
        return False
    if doc_due_date is not None and arrecadacao_deadline_refuted(iso, doc_due_date):
        _append_note_once(rec, f"Data-limite da guia DESCARTADA — {iso} é implausível ante o "
                          f"vencimento lido do documento ({doc_due_date}); "
                          f"transcrição visual da data refutada")
        return False
    anterior = rec.get("due_date")
    if iso == anterior:
        return False
    rec["due_date"] = iso
    _drop_absent_due_date_note(rec)
    _append_note(rec, f"Vencimento corrigido para a data-limite da guia de arrecadação: "
                      f"{anterior or '—'} → {iso}")
    return True


def apply_text_due_date(rec: dict, raw) -> bool:
    """Vencimento pela ANALISE DO TEXTO do PDF — a cadeia de precedencia num lugar so.

    Ordem (a de baixo vence a de cima):
      1. rotulo "Vencimento" impresso, quando plausivel (>= emissao). Prioridade sobre o
         LLM e sobre o fator do barcode: a data impressa e a verdade do boleto (id
         473/474, securitizado com fator STALE de 2025 contra vencimento impresso de 2026).
      2. data-LIMITE de uma GUIA DE ARRECADACAO ("Documento Valido para pagamento"), que
         vence ate o item 1 — numa guia, "Vencimento" e o vencimento do TRIBUTO, que ja
         passou, e adota-lo fazia a conta NASCER vencida.

    O item 2 e restrito ao documento de ARRECADACAO, decidido pelo BARCODE (deterministico,
    nao pelo `document_type` do LLM): num boleto comum um eventual "valido para pagamento
    ate" significa outra coisa e sobrepor o vencimento seria regressao.

    O item 2 NAO passa por `_due_date_plausible` de proposito. Em guia de tributo o
    `issue_date` do documento e ANULADO logo abaixo (TAX_DOC_TYPES — guia nao tem data de
    emissao confiavel), e quem preenche a coluna e o fallback do reader: a data do
    E-MAIL. Um reenvio/reprocessamento dias depois poe essa data DEPOIS do dia-limite, e a
    guarda `>= emissao` descartaria justamente a data correta. Medido nas 31 guias atuais:
    a data-limite nunca e anterior, mas a folga e de 0 a 3 dias — nao ha margem para
    depender disso. Retorna True se alterou. Funcao pura sobre (rec, raw).

    O item 2 e DELEGADO a `apply_arrecadacao_deadline`, que e a mesma funcao usada pelo
    caminho visual: o gate por barcode e a adocao da data existem uma vez so."""
    alterou = False
    text_due = extract_due_date_from_text(raw)
    if text_due and _due_date_plausible(text_due, rec.get("issue_date")):
        if str(rec.get("due_date") or "")[:10] != text_due:
            # 🔴 A nota de vencimento escrita por `apply_barcode_due_date` foi decidida contra
            # a data do MODELO; trocando a data aqui, ela passaria a citar um valor que o
            # registro nao tem mais. Sai agora — quem reavalia a divergencia contra a data
            # FINAL e o choke point de gravacao (`read_emails._apply_barcode_due_date`), que
            # usa a mesma politica e a mesma redacao.
            rec["processing_notes"] = strip_due_date_notes(rec.get("processing_notes"))
            _drop_absent_due_date_note(rec)
        rec["due_date"] = text_due
        alterou = True
    if apply_arrecadacao_deadline(rec, extract_payment_deadline_from_text(raw)):
        alterou = True
    return alterou


def apply_arrecadacao_amount(rec: dict, *, ocr_barcode: bool = False) -> bool:
    """Valor AUTORITATIVO da guia de arrecadação = o embutido no código de barras.

    Diferente de `apply_barcode_amount` (que só PREENCHE quando o valor está ausente),
    este **SOBRESCREVE**: numa guia, o número impresso que o LLM tende a copiar é o
    "Valor Principal", enquanto o que se paga é o "Total a Recolher" — e é este que o
    emissor codifica no código de barras. Só age quando `amount_from_arrecadacao` confia
    no código (valor efetivo + DV geral não refutado), então um barcode corrompido por
    OCR não estraga um valor que o LLM leu certo. Idempotente.

    🔴 `ocr_barcode=True` nos caminhos VISUAIS (`VISION_SOURCES`), em que os próprios
    dígitos do código foram lidos por OCR. Ali o DV geral ainda pega ~87% das corrupções
    de um dígito, mas as que passam sobrescreveriam a dívida por 10× — então entra a
    segunda barreira, `arrecadacao_value_refuted`. Recusada a sobrescrita, o valor do
    documento é PRESERVADO e a divergência vai para `processing_notes`: nunca silenciosa.
    O default `False` é o caminho de TEXTO, onde os dígitos vêm do texto do PDF (228/228
    medidos conferindo) e a guarda custaria correções boas.

    🔴 `amount_charged` recebe o total DIRETAMENTE — nunca via `resolve_amount_charged`.
    Aquela função aplica a aritmética de BOLETO (amount - descontos + mora/multa), e numa
    guia os juros ja estao DENTRO do total: recalcular somaria `fine_interest` uma segunda
    vez (medido no id 773: 47,51 + 0,47 = 47,98, um valor que nao existe no documento).
    Os componentes (fine_interest, other_additions) sao PRESERVADOS como detalhe do que
    compoe o total — deixam de ser parcelas a somar e passam a ser memoria de calculo.
    Consequencia assumida: em guia de arrecadacao a identidade "amount - desc + juros =
    amount_charged" NAO vale, porque a guia nao tem "valor do documento" separado do
    total; ela tem Valor Principal + acrescimos = Total a Recolher, e e o total que se paga."""
    bc_amount = amount_from_arrecadacao(rec.get("barcode"))
    if bc_amount is None:
        return False
    try:
        atual = float(rec.get("amount")) if rec.get("amount") not in (None, "") else None
    except (TypeError, ValueError):
        atual = None
    if atual is not None and abs(atual - bc_amount) < 0.005:
        return False                                  # ja e o valor correto
    if ocr_barcode and arrecadacao_value_refuted(rec.get("barcode"), atual):
        _append_note(rec, f"Valor do código de barras de arrecadação DESCARTADO — "
                          f"{bc_amount} é implausível ante o valor lido ({atual}); "
                          f"leitura visual do código refutada")
        return False
    rec["amount"] = bc_amount
    rec["amount_charged"] = bc_amount
    _append_note(rec, f"Valor corrigido pelo código de barras de arrecadação "
                      f"(total a recolher): {atual if atual is not None else '—'} → {bc_amount}")
    return True



def apply_boleto_barcode_override(rec: dict) -> dict:
    """Boleto com PIX -> paga-se como boleto (regra de negocio: barcode vence pix).

    Quando ha codigo de barras / linha digitavel de BOLETO valido, o pagamento e
    boleto — mesmo que o documento tambem exiba um QR Code PIX / 'copia e cola'.
    O document_type so troca quando indefinido/pix; tipos fiscais reais
    (cte/nfe/darf/das/...) sao preservados. Idempotente.
    """
    if not is_boleto_barcode(rec.get("barcode")):
        return rec
    rec["payment_method"] = "boleto"
    if (rec.get("document_type") or "outro").lower() in ("pix", "outro", ""):
        rec["document_type"] = "boleto"
    return rec


# Prompt mínimo usado apenas para recuperar o barcode via Vision.
# Aceita qualquer código de pagamento (linha digitável, código de barras ou
# chave de acesso) — útil quando o texto vem ilegível ou impresso na vertical.
_BARCODE_ONLY_PROMPT = (
    "Este documento brasileiro contém um código de pagamento. "
    "Encontre UM destes (nesta ordem de preferência): "
    "(1) linha digitável bancária — 47 dígitos no formato "
    "XXXXX.XXXXX XXXXX.XXXXXX XXXXX.XXXXXX X XXXXXXXXXXXXXX; "
    "(2) linha digitável de arrecadação (água/luz/tributo) — 48 dígitos em 4 blocos; "
    "(3) código de barras — 44 dígitos; "
    "(4) chave de acesso de NF-e/CT-e — 44 dígitos. "
    "Pode estar impresso na horizontal OU na vertical, ao lado do código de barras. "
    "Retorne SOMENTE os dígitos, sem pontos, espaços ou outros caracteres. "
    "Se não encontrar nenhum, retorne null."
)


def _try_barcode_vision(pdf_path: Path) -> str | None:
    """Extrai linha digitável via Claude Vision quando o texto não a entrega.

    Envia o PDF (ou a IMAGEM) diretamente para o Claude (sem pdftoppm/poppler).
    Claude renderiza internamente e lê fontes OCR-B ilegíveis pelo pdfplumber.
    Retorna 47, 48 ou 44 dígitos, ou None se não encontrada.

    🔴 SÓ ACEITA PDF OU IMAGEM — o bloco sai de `_vision_source_block`, que ROTEIA pela
    extensão (imagem × PDF). O guard fica AQUI, e não no call site: quem chamasse com outro
    formato mandaria bytes declarados com o tipo errado (um .docx é um ZIP) e receberia 400 da
    Anthropic — requisição paga, erro remoto e longe da causa. Chegou a ser alcançável: o
    caminho `docx_text` passa por `_build_records_text`, que chama esta função quando
    `extract_linha_digitavel` não casa (boleto de arrecadação de 48 dígitos, por exemplo).
    A IMAGEM entrou para que a releitura da arrecadação descartada
    (`_recover_arrecadacao_barcode`) valha também em `image_vision` e `docx_vision`.
    """
    import anthropic
    sufixo = Path(pdf_path).suffix.lower()
    if sufixo != ".pdf" and sufixo not in _IMAGE_MEDIA_TYPES:
        log.debug(f"  barcode Vision pulado ({Path(pdf_path).name}): só PDF ou imagem")
        return None
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    try:
        block, _src = _vision_source_block(Path(pdf_path))
        client = anthropic.Anthropic(api_key=api_key, timeout=CLAUDE_API_TIMEOUT_SECONDS)
        resp = client.messages.create(
            model=CLAUDE_MODEL, max_tokens=100, temperature=0,
            messages=[{"role": "user", "content": [
                block,
                {"type": "text", "text": _BARCODE_ONLY_PROMPT},
            ]}],
        )
        raw_resp = resp.content[0].text.strip().lower()
        if raw_resp in ("null", "", "none"):
            return None
        # Extrai a primeira sequência isolada de 47 (linha digitável bancária),
        # 48 (arrecadação) ou 44 dígitos (código de barras / chave de acesso).
        # Evita concatenar múltiplas ocorrências caso o modelo seja verboso.
        digits = re.sub(r"[ .\-]", "", raw_resp)
        for n in (47, 48, 44):
            m = re.search(rf"(?<!\d)(\d{{{n}}})(?!\d)", digits)
            if m:
                return m.group(1)
        return None
    except Exception as e:
        log.warning(f"  Vision barcode fallback: {e}")
        return None


# --- Nº do Documento do boleto (linha "Data do Documento | Nº do Documento | Espécie") ---
# O "Nº do Documento" é o número que o BENEFICIÁRIO deu ao título (NF, duplicata, parcela) — é
# o que o usuário confere no papel e o que a coluna "Nº Documento" de /consulta mostra. O
# "Nosso Número" é o controle do BANCO e tem coluna própria (`nosso_numero`). Até 2026-09-15 o
# prompt pedia o Nosso Número em `invoice_number`, e o modelo ALTERNAVA entre os dois dentro do
# MESMO carnê (RAINHA MARIA, contas 1499-1525: 'NF16513-7' numa parcela, '35803290000004158' na
# seguinte). Leitura DETERMINÍSTICA pelo texto — mesma precedência da data impressa: a linha de
# rótulos da ficha de compensação é padrão FEBRABAN (medida em 25 fornecedores).
_DOCNUM_DATE = r"\d{2}[/.\-]\d{2}[/.\-]\d{2,4}"
# Linha de VALORES sob o cabeçalho: começa na Data do Documento, depois o Nº do Documento (pode
# ter espaço: '504811 01'), até 2 tokens SEM dígito (Espécie 'DM', Aceite 'N'/'NÃO') e a Data de
# Processamento. Âncora no início da linha: o layout "Carteira | Data do Documento | Nº" começa
# por '109' e ali o regex não casa (a ordem das colunas é outra — não adivinhar).
_DOCNUM_ROW_RE = re.compile(
    rf"^\s*{_DOCNUM_DATE}\s+(?P<doc>.+?)\s+(?:[^\s\d]{{1,5}}\s+){{0,2}}{_DOCNUM_DATE}(?!\d)")
_DOCNUM_MONEY_RE = re.compile(r"^\d{1,3}(?:\.\d{3})*,\d{2}$")
# Mesmo teto da coluna `invoice_number` no schema do CSV.
_DOCNUM_MAX_LEN = 30


def _is_docnum_header(line: str) -> bool:
    """Cabeçalho da ficha: 'Data do Documento' → 'Nº do Documento' → 'Espécie', NESTA ordem.

    Sobre o texto normalizado (`_ns`): o pdfplumber entrega 'Nº'/'Número' como 'N\\ufffd'/
    'N\\ufffdmero', e o `_ns` descarta o caractere — daí 'n documento' e 'nmero documento'."""
    n = _ns(line)
    data = re.search(r"\bdata\s+(?:do\s+|de\s+)?doc", n)
    num = re.search(r"\b(?:n|nr|no|num|numero|nmero)\.?\s*(?:do\s+|de\s+)?documento", n)
    esp = re.search(r"\besp", n)
    return bool(data and num and esp and data.start() < num.start() < esp.start())


def _is_valid_docnum(doc: str) -> bool:
    return (any(c.isdigit() for c in doc)
            and len(doc) <= _DOCNUM_MAX_LEN
            and "$" not in doc
            and not _DOCNUM_MONEY_RE.match(doc)
            and not re.fullmatch(_DOCNUM_DATE, doc))


def extract_boleto_document_number(text):
    """'Nº do Documento' da ficha de compensação, ou None.

    Conservador: a ficha repete a linha (recibo do pagador + ficha), e só devolve quando TODAS
    as leituras concordam. Valores divergentes (PDF com vários boletos) ⇒ None, e o que o modelo
    leu é mantido — escolher um carimbaria o número do primeiro boleto nos demais."""
    if not text:
        return None
    lines = text.splitlines()
    values = []
    for header, row in pairwise(lines):
        if not _is_docnum_header(header):
            continue
        m = _DOCNUM_ROW_RE.match(row)
        if not m:
            continue
        tokens = m.group("doc").split()
        # Cauda SEM dígito é Espécie/Aceite que o grupo preguiçoso absorveu quando o token passa
        # do teto {1,5} do regex: 'NAO ACEITO' e 'RECIBO' gravaram '1606 DS NAO ACEITO' e
        # '0008901683 RECIBO' (contas 123/147/558/1043/1051, 2026-09-15).
        while tokens and not any(c.isdigit() for c in tokens[-1]):
            tokens.pop()
        doc = " ".join(tokens)
        if _is_valid_docnum(doc):
            values.append(doc)
    if len(set(values)) != 1:
        return None
    return values[0]


def apply_boleto_document_number(rec: dict, text) -> dict:
    """O 'Nº do Documento' IMPRESSO vence o `invoice_number` do modelo. Idempotente.

    Quando substitui um número SINTÉTICO, retira a nota que o anunciava — senão "Observações"
    diria "N documento ausente" numa conta que tem o número."""
    doc = extract_boleto_document_number(text)
    if not doc or doc == rec.get("invoice_number"):
        return rec
    log.info(f"  → Nº do Documento lido do texto: {doc!r} (modelo: {rec.get('invoice_number')!r})")
    rec["invoice_number"] = doc
    notes = rec.get("processing_notes")
    if notes:
        kept = [p for p in notes.split(" | ") if p != SYNTHETIC_INVOICE_NOTE]
        rec["processing_notes"] = " | ".join(kept) or None
    return rec


# --- Beneficiário Final vence Beneficiário/Cedente (boleto securitizado) ---
# Em boleto securitizado/factoring, o "Beneficiário"/"Cedente" é a securitizadora/empresa
# de cobrança e o "Beneficiário Final" é o credor REAL (o fornecedor que vendeu). O
# fornecedor da conta deve ser o BENEFICIÁRIO FINAL. Override DETERMINÍSTICO (imune à
# escolha do LLM). Caso de origem: ids 561/562 (MB COBRANCAS LTDA → INORGAN INDUSTRIA
# QUIMICA LTDA). Só atua quando o rótulo "Beneficiário Final" existe no texto do PDF.
_BENEF_FINAL_LABEL_RE = re.compile(r'(?i)benefici[aá]rio\s+final')
_CNPJ_ANY_RE = re.compile(r'\d{2}\.?\d{3}\.?\d{3}/\d{4}-?\d{2}')
# Sobre texto ja normalizado por `_ns`. "Sacador" (avalista) nao casa.
_PAYER_LABEL_RE = re.compile(r'\b(pagador|sacado)\b')

def extract_beneficiario_final(text):
    """(nome, cnpj_digitos) do 'Beneficiário Final' do boleto, ou (None, None). O
    nome/CNPJ pode estar na MESMA linha do rótulo ou nas 1-2 linhas seguintes."""
    if not text:
        return (None, None)
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "beneficiario final" not in _ns(line):
            continue
        m_lab = _BENEF_FINAL_LABEL_RE.search(line)
        after = line[m_lab.end():] if m_lab else ""
        window = " ".join(
            [after.strip()] + [lines[j].strip() for j in range(i + 1, min(i + 3, len(lines)))]
        ).strip()
        if not window:
            continue
        m = _CNPJ_ANY_RE.search(window)
        cnpj = re.sub(r"\D", "", m.group(0)) if m else None
        name_part = window[:m.start()] if m else window
        # Campo VAZIO: o CNPJ que vem depois de "Pagador"/"Sacado" e o do pagador.
        if _PAYER_LABEL_RE.search(_ns(name_part)):
            continue
        # Corta o rótulo 'CNPJ'/'CPF' e a pontuação da cauda do nome.
        name = re.split(r'(?i)\bcnpj\b|\bcpf\b', name_part)[0].strip(" ,.-:;/")
        if len(name) >= 4:
            return (name, cnpj if (cnpj and len(cnpj) == 14) else None)
    return (None, None)

def apply_beneficiario_final(rec, text):
    """Beneficiário Final SEMPRE vence Beneficiário/Cedente: sobrescreve o fornecedor
    extraído (nome + CNPJ) quando o boleto traz 'Beneficiário Final' COM CNPJ. Idempotente
    e best-effort (não deve derrubar a extração).

    EXIGE o CNPJ do beneficiário final (não regredir): "Beneficiário Final" também aparece
    como RÓTULO DE COLUNA no cabeçalho de muitos boletos (ex.: "Ag./Cód. Beneficiário Final")
    — nesses o texto ao lado é lixo/o próprio beneficiário, SEM CNPJ. Exigir CNPJ distingue a
    securitização REAL (INORGAN: nome + CNPJ juntos) do rótulo de coluna, evitando corromper o
    fornecedor (revelado pelo backfill: 2 casos reais com CNPJ vs 36 rótulos-de-coluna sem)."""
    try:
        name, cnpj = extract_beneficiario_final(text)
    except Exception:
        return
    if not cnpj:  # sem CNPJ do beneficiário final → é rótulo de coluna, não securitização
        return
    changed = False
    if cnpj != rec.get("supplier_cnpj"):
        rec["supplier_cnpj"] = cnpj
        rec["supplier_cpf"] = None  # há CNPJ do beneficiário final → não é pessoa física
        changed = True
    if name and name != rec.get("supplier_name"):
        rec["supplier_name"] = name
        changed = True
    if changed:
        note = "Fornecedor = Beneficiário Final do boleto (vence Beneficiário/Cedente)"
        rec["processing_notes"] = (
            f"{rec['processing_notes']} | {note}" if rec.get("processing_notes") else note
        )

# --- Verificar se PDF é scan ---
# Abaixo disto o texto extraível não descreve documento nenhum: o PDF é imagem.
MIN_CONTENT_TEXT_CHARS = 80

# Cabeçalho/rodapé que o NAVEGADOR imprime em "Salvar como PDF" — não é conteúdo do documento.
#   cabeçalho: "05/10/2026, 14:32   <título da aba>"   (Chrome/Edge; hora 12h aceita AM/PM)
#   rodapé:    "https://…/guiaprint.aspx?guia=…   1/1"  (URL da página + contador)
# 🔴 Caso de origem: conta 1863 (DAMSP/ISS da Prefeitura de SP, 05/10/2026). A guia é uma
# IMAGEM dentro da página impressa; o único texto do PDF era essa moldura (~220 chars), que
# passava no limiar acima. O modelo de TEXTO não viu a guia, o vencimento caiu no default
# "data da extração" (05/10) em vez de 13/10, e o tier 2 não disparou porque o VALOR veio do
# código de arrecadação. A moldura é removida SÓ para MEDIR o conteúdo — o texto enviado ao
# modelo não muda, então um PDF digital impresso pelo navegador segue no caminho de texto.
_BROWSER_PRINT_HEADER_RE = re.compile(
    r"^\s*\d{1,2}/\d{1,2}/\d{2,4},?\s+\d{1,2}:\d{2}(?::\d{2})?"
    r"(?:\s*[AaPp]\.?\s?[Mm]\.?)?(?:\s.*)?$")
# Contador "N/M" (ou "N de M", "N of M"), isolado ou no fim da linha da URL. Os dois números
# têm até 3 dígitos e N <= M (`_is_page_counter`): sem isso, uma linha isolada de COMPETÊNCIA
# ("09/2026") ou de data parcial ("12/10") seria tomada por moldura.
_BROWSER_PRINT_URL_RE = re.compile(
    r"^\s*(?:https?|file)://\S*(?:\s+(\d{1,3})\s*(?:/|de|of)\s*(\d{1,3}))?\s*$", re.IGNORECASE)
_BROWSER_PRINT_COUNTER_RE = re.compile(
    r"^\s*(?:p[áa]gina\s+|page\s+)?(\d{1,3})\s*(?:/|de|of)\s*(\d{1,3})\s*$", re.IGNORECASE)


def _is_page_counter(n, m) -> bool:
    """'N/M' só é contador de página se 1 <= N <= M."""
    return 1 <= int(n) <= int(m)


def _is_browser_print_chrome_line(line: str) -> bool:
    """A linha é moldura de impressão do navegador (cabeçalho, URL ou contador)?"""
    if _BROWSER_PRINT_HEADER_RE.match(line):
        return True
    m = _BROWSER_PRINT_URL_RE.match(line)
    if m:
        return m.group(1) is None or _is_page_counter(m.group(1), m.group(2))
    m = _BROWSER_PRINT_COUNTER_RE.match(line)
    return bool(m) and _is_page_counter(m.group(1), m.group(2))


def strip_browser_print_chrome(text) -> str:
    """Texto sem as linhas de moldura de impressão do navegador (data/hora, URL, contador).

    Usada só para decidir se o PDF tem CONTEÚDO em texto (`content_text_len`). Uma linha de
    conteúdo que por acaso case um padrão (ex.: começa com data e hora) só pode empurrar o
    PDF para o Vision — a direção segura: custa uma leitura visual, nunca perde o documento."""
    if not text:
        return ""
    return "\n".join(line for line in str(text).splitlines()
                     if not _is_browser_print_chrome_line(line))


def content_text_len(text) -> int:
    """Tamanho do texto que descreve o DOCUMENTO (moldura do navegador excluída)."""
    return len(strip_browser_print_chrome(text).strip())


def is_scanned_pdf(pdf_path):
    """Heurística sem dependência externa: PDF com pouco/nenhum texto extraível
    é provavelmente escaneado (imagem). Usa pdfplumber (já requerido) em vez de
    pdffonts/poppler. Em qualquer erro, assume digital (não bloqueia o fluxo).

    A moldura de impressão do navegador NÃO conta como texto (ver
    `_is_browser_print_chrome_line`): uma guia impressa da web como imagem é um scan."""
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            text = "\n".join((p.extract_text() or "") for p in pdf.pages[:2])
        return content_text_len(text) < MIN_CONTENT_TEXT_CHARS
    except Exception:
        log.warning(f"  is_scanned_pdf: falha ao ler texto de {Path(pdf_path).name} "
                    f"— assumindo PDF digital", exc_info=True)
        return False

# --- Pré-processamento: corrige linhas invertidas (boletos RTL) ---
_REV_CNPJ_RE   = re.compile(r'^\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}')
_REV_CPF_RE    = re.compile(r'^\d{3}\.\d{3}\.\d{3}-\d{2}$')
_REV_DATE_RE   = re.compile(r'^\d{2}/\d{2}/(\d{4})$')
_REV_AMOUNT_RE = re.compile(r'^R\$\s[\d.,]+$')
# Valor monetário sem R$: ex. "133,94" (2 casas decimais exatas)
_REV_VALUE_RE  = re.compile(r'^\d{1,8},\d{2}$')
_REV_NN_RE     = re.compile(r'^\d{2,4}/\d{5,}-?\d?$')   # Nosso Número: XXX/XXXXXXXXX-D

def fix_reversed_lines(text: str) -> str:
    """Alguns boletos (ex: Itaú) têm a coluna de campos extraída pelo pdfplumber
    em ordem invertida (RTL). Esta função detecta padrões conhecidos e os adiciona
    ao texto com a label [RTL:] para que Claude os identifique corretamente.
    Os valores não reconhecidos como padrão são mantidos sem alteração.
    """
    out = []
    for line in text.splitlines():
        out.append(line)
        s = line.strip()
        if len(s) < 4:
            continue
        rev = s[::-1]
        m_date = _REV_DATE_RE.match(rev)
        is_reversed = (
            _REV_CNPJ_RE.match(rev)
            or _REV_CPF_RE.match(rev)
            or (m_date and int(m_date.group(1)) >= 1990)
            or _REV_AMOUNT_RE.match(rev)
            or _REV_VALUE_RE.match(rev)
            or _REV_NN_RE.match(rev)
        )
        if is_reversed:
            out.append(f"[RTL: {rev}]")
    return "\n".join(out)


# --- Página INTEIRA espelhada (≠ campo isolado em coluna RTL) ---
# Rótulos de boleto usados como sonda. Só palavras isoladas: no PDF espelhado cada
# LINHA vem invertida, então um termo de duas palavras cai em linhas separadas.
_MIRRORED_PROBE_TOKENS = ("vencimento", "beneficiario", "documento", "pagamento",
                          "valor", "banco", "cedente", "sacado", "parcela",
                          "carteira", "agencia", "juros", "multa")
_MIRRORED_MIN_LINES = 3


def is_mirrored_text(text: str) -> bool:
    """True quando o pdfplumber entrega a PÁGINA INTEIRA espelhada — cada linha com os
    caracteres em ordem invertida ("otnemicneV"=Vencimento, "49,331 $R"=R$ 133,94,
    "A/S ARUS SORUGES"=SEGUROS SURA S/A). Caso real: boleto das seguradoras (SURA).

    Diferente de fix_reversed_lines, que anota CAMPOS isolados (CNPJ/data/valor/nosso
    número) invertidos numa coluna RTL: aqui vêm ao contrário os rótulos, os nomes e a
    LINHA DIGITÁVEL — e esta fica ainda fragmentada entre colunas, logo irrecuperável
    por regex mesmo depois de inverter. Por isso o caller manda o PDF ao Vision, que lê a
    página RENDERIZADA (visualmente correta) e recupera a linha digitável.

    Heurística por LINHA, não por contagem global: conta as linhas em que um rótulo de
    boleto aparece SÓ na versão invertida. Num PDF normal essas linhas não existem (lá o
    rótulo está no texto direto), então o falso positivo é improvável; exige
    _MIRRORED_MIN_LINES linhas para não disparar por coincidência. Contar por linha
    também cobre o PDF MISTO — páginas normais + a do boleto espelhada (caso SURA) —,
    em que somar acertos do documento inteiro poderia empatar."""
    hits = 0
    for line in (text or "").splitlines():
        s = line.strip()
        if len(s) < 4:
            continue
        direct  = _ns(s)
        flipped = _ns(s[::-1])
        if any(t in flipped and t not in direct for t in _MIRRORED_PROBE_TOKENS):
            hits += 1
            if hits >= _MIRRORED_MIN_LINES:
                return True
    return False


# --- Camada de texto ILEGÍVEL (fonte sem ToUnicode) ---
# Termos de documento financeiro, sem acento e sem espaço. Basta UM para a página ser legível.
_LEGIBLE_TEXT_TERMS = ("vencimento", "valor", "pagamento", "documento", "cnpj", "total", "banco",
                       "boleto", "fatura", "nota", "data", "pagador", "beneficiario", "recibo",
                       "cpf", "servico")
# Abaixo disto a página não é julgada: rodapé curto e legítimo pode não trazer termo nenhum.
_UNREADABLE_MIN_PAGE_CHARS = 400
# Nota da coluna "Observações" de /consulta: o modelo leu a página sem o resto do documento.
UNREADABLE_PAGE_NOTE = ("Página do PDF com texto ilegível, lida à parte pela leitura visual: "
                        "confira o papel")


def is_unreadable_page_text(text) -> bool:
    """True quando a página tem texto de sobra e NENHUM termo de documento financeiro.

    Fonte em subset sem ToUnicode: o PDF renderiza perfeito, mas o pdfplumber devolve milhares de
    caracteres de cifra (ou da área de uso privado). Passa pelo limiar de texto e pelo detector
    de espelhamento, e o modelo de texto INVENTA fornecedor, valor e datas a partir dela — com
    confiança alta (conta 3261: R$ 332,70 em 14/02/2025 num boleto de R$ 445,45 de 17/12/2026).

    Medido em 1.513 PDFs de contas `pdf_text`: por documento disparou nos 5 cifrados e em nenhum
    outro. Falso positivo custa uma leitura visual (num carnê, um registro sem valor em /erros);
    a falha dessa leitura também fica em /erros, nunca some."""
    if content_text_len(text) < _UNREADABLE_MIN_PAGE_CHARS:
        return False
    folded = re.sub(r"\s+", "", _ns(str(text)))
    return not any(term in folded for term in _LEGIBLE_TEXT_TERMS)


def unreadable_text_pages(pdf_path) -> "list[int]":
    """Índices 0-based das páginas com camada de texto ilegível.

    🔴 Por PÁGINA: há PDF misto (boleto cifrado depois de uma página legível), e no texto
    concatenado os termos da página boa esconderiam a cifrada.
    Falha ao abrir devolve []: o caminho de sempre segue e reporta o erro do arquivo."""
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            return [i for i, p in enumerate(pdf.pages)
                    if is_unreadable_page_text(p.extract_text() or "")]
    except Exception:
        log.warning(f"  unreadable_text_pages: falha ao ler texto de {Path(pdf_path).name} "
                    f"— seguindo sem o detector", exc_info=True)
        return []


# --- Extração via pdfplumber ---
def extract_with_pdfplumber(pdf_path):
    full_text = ""
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            full_text += (page.extract_text() or "") + "\n"
    return fix_reversed_lines(full_text.strip()), "pdf_text"

# --- Extração via Claude Vision ---
def _vision_source_block(path: Path):
    """Monta o bloco de conteudo Vision (base64) conforme o tipo do arquivo e
    devolve (bloco, extraction_source).

    - Imagem (jpg/png/...): bloco type=image + media_type da imagem → 'image_vision'.
    - PDF: bloco type=document + application/pdf → 'pdf_vision' (Claude renderiza).

    🔴 SUFIXO DESCONHECIDO E RECUSADO — antes caia no bloco de PDF por default.
    Qualquer arquivo que nao fosse imagem era declarado `application/pdf` a Anthropic, ainda que
    fosse .docx/.txt/.xml. O sintoma disso nao e um erro local legivel: e um **400 remoto** depois
    de montar e trafegar o base64 inteiro, com mensagem sobre o formato do documento — longe da
    causa, que e o roteamento daqui. Recusar torna a falha imediata e nomeavel.

    🔴 O media_type DA IMAGEM SAI DOS BYTES, NAO DA EXTENSAO (`_sniff_image_media_type`). A
    extensao so ROTEIA (imagem x PDF); o tipo declarado a API e o do conteudo. Conteudo que nao e
    nenhum dos quatro formatos aceitos e recusado AQUI, pelo mesmo motivo do sufixo desconhecido:
    a API recusaria de qualquer forma, e a recusa local e imediata, nomeavel e gratuita.
    """
    import base64
    suffix = path.suffix.lower()
    if suffix in _IMAGE_MEDIA_TYPES:
        raw = path.read_bytes()
        media_type = _sniff_image_media_type(raw)
        if media_type is None:
            raise ValueError(
                f"conteudo de '{path.name}' nao e PNG, JPEG, GIF nem WebP "
                f"(extensao '{suffix}', {len(raw)} bytes) — imagem nao enviada ao Vision")
        if media_type != _IMAGE_MEDIA_TYPES[suffix]:
            log.info(f"  → {path.name}: extensao '{suffix}' mas o conteudo e {media_type} "
                     f"— enviando pelo conteudo")
        data = base64.standard_b64encode(raw).decode()
        block = {"type": "image", "source": {"type": "base64",
                 "media_type": media_type, "data": data}}
        return block, "image_vision"
    if suffix != ".pdf":
        raise ValueError(
            f"Vision nao aceita '{suffix or path.name}' — envie PDF ou imagem "
            f"({', '.join(sorted(_IMAGE_MEDIA_TYPES))})")
    data = base64.standard_b64encode(path.read_bytes()).decode()
    block = {"type": "document", "source": {"type": "base64",
             "media_type": "application/pdf", "data": data}}
    return block, "pdf_vision"


def extract_with_vision(pdf_path):
    """Extrai os campos lendo o documento diretamente pelo Claude (sem pdftoppm/poppler).

    PDF → enviado como documento base64 (Claude renderiza internamente — cobre
    PDFs escaneados/imagem e fontes OCR-B ilegíveis pelo pdfplumber). IMAGEM (foto/
    scan de recibo, ex.: "Valor do porte" dos Correios) → enviada como bloco de
    imagem. Não depende de binário externo. Retorna (texto, extraction_source).
    """
    import anthropic
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        # Tipada: sem chave, NENHUM documento e extraido — e indisponibilidade, nao falha deste.
        raise ApiUnavailableError("ANTHROPIC_API_KEY não definida no .env")

    block, src = _vision_source_block(Path(pdf_path))
    client = anthropic.Anthropic(api_key=api_key, timeout=CLAUDE_API_TIMEOUT_SECONDS)
    # JSON malformado apos as tentativas devolve o texto mesmo assim: quem transforma isso em
    # registro de falha (reprocessavel) e `_build_records_vision`.
    text, _data, _error = _request_json(
        lambda: client.messages.create(
            model=CLAUDE_MODEL, max_tokens=VISION_MAX_TOKENS, temperature=0,
            messages=[{"role":"user","content":[
                block,
                {"type":"text","text":EXTRACTION_PROMPT}
            ]}]
        ),
        f"Vision ({Path(pdf_path).name})")
    return text, src


def _response_text(resp, origem: str) -> str:
    """Texto da resposta do modelo — concatena os blocos de texto e recusa truncagem.

    Duas armadilhas que `resp.content[0].text` escondia:
      - resposta CORTADA no teto de tokens (stop_reason='max_tokens'): o JSON sai
        pela metade e o `json.loads` falha; sem checar o stop_reason isso virava
        "documento sem valor". E a causa real dos 3 e-mails de 07/08/2026.
      - `content` vazio ou primeiro bloco nao-textual: IndexError/AttributeError
        engolidos pelo `except` do chamador como se o PDF fosse ruim.
    """
    if getattr(resp, "stop_reason", None) == "max_tokens":
        raise VisionTruncatedError(
            f"resposta de {origem} cortada no teto de {VISION_MAX_TOKENS} tokens — "
            f"documento com pagaveis demais para uma unica leitura"
        )
    # `type` com default 'text': exclui bloco declaradamente nao-textual (ex.:
    # 'thinking') sem descartar um bloco que so exponha `.text` — descartar o
    # texto inteiro por causa de um atributo ausente reintroduziria, calado, o
    # mesmo "documento sem valor" que esta funcao existe para eliminar.
    return "".join(
        b.text for b in (getattr(resp, "content", None) or [])
        if getattr(b, "type", "text") == "text" and isinstance(getattr(b, "text", None), str)
    ).strip()


def _request_json(create, origem: str) -> tuple:
    """Chama o modelo ate a resposta ser JSON: `(texto, dados, erro)` — `erro` None = parseou.

    🔴 Retry SÓ para JSON malformado: mesmo com temperature=0 o modelo as vezes emite
    `"...".replace(" ","")` no campo do barcode (conta 2678, 2026-11-25) e o parse falha.
    A falha e intermitente, entao uma releitura resolve. Erro de API e truncagem sobem
    direto (tem tratamento proprio no chamador)."""
    for attempt in range(1, JSON_PARSE_ATTEMPTS + 1):
        text = _response_text(create(), origem)
        try:
            data = _parse_json_payload(text)
        except json.JSONDecodeError as exc:
            if attempt == JSON_PARSE_ATTEMPTS:
                log.warning(f"  Resposta de {origem} com JSON inválido após "
                            f"{JSON_PARSE_ATTEMPTS} tentativas ({exc})")
                return text, None, exc
            log.warning(f"  Resposta de {origem} com JSON inválido ({exc}) — "
                        f"nova tentativa {attempt + 1}/{JSON_PARSE_ATTEMPTS}")
            continue
        if attempt > 1:
            log.info(f"  Leitura de {origem} recuperada na tentativa {attempt}")
        return text, data, None


# --- Extração de campos via Claude (texto do PDF) ---
def extract_fields_with_claude(text: str) -> dict:
    """Envia o texto do PDF ao Claude e retorna os campos como dict.

    Lanca excecao se o retorno nao for JSON, para que o chamador possa cair no fallback por
    regex. Chave ausente levanta `ApiUnavailableError` (indisponibilidade — sem fallback).
    """
    import anthropic
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise ApiUnavailableError("ANTHROPIC_API_KEY não definida no .env")

    client = anthropic.Anthropic(api_key=api_key, timeout=CLAUDE_API_TIMEOUT_SECONDS)
    _text, data, error = _request_json(
        lambda: client.messages.create(
            model=CLAUDE_MODEL, max_tokens=VISION_MAX_TOKENS, temperature=0,
            messages=[{"role":"user","content":
                f"{EXTRACTION_PROMPT}\n\nTEXTO DO DOCUMENTO:\n{text[:12000]}"
            }]
        ),
        "Claude (texto)")
    if error is not None:
        raise error
    return data

# --- Helpers de normalizacao ---
def _strip_json_fences(text: str) -> str:
    """Remove cercas markdown (```json ... ```) que o modelo possa incluir."""
    t = re.sub(r"^```(?:json)?\s*", "", text.strip())
    # Sem regex no fim: `\s*```$` e quadratico numa resposta com longa sequencia de espacos.
    return t.removesuffix("```").strip()


def _parse_json_payload(text: str):
    """Primeiro valor JSON da resposta — dict ou list. Levanta JSONDecodeError.

    `_strip_json_fences` so remove cerca no INICIO e no FIM da string, entao uma
    resposta valida precedida de prosa ("Segue o JSON extraido:") nao era parseada
    e um documento perfeitamente lido virava 'sem_valor'. Aqui, se o parse direto
    falhar, procuramos o primeiro '{' ou '[' e decodificamos o valor BALANCEADO a
    partir dali, ignorando o que houver em volta.
    """
    t = _strip_json_fences(text)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    candidatos = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not candidatos:
        raise json.JSONDecodeError("nenhum JSON na resposta do modelo", t or "", 0)
    # raw_decode le UM valor e ignora o resto; propaga JSONDecodeError se truncado.
    obj, _fim = json.JSONDecoder().raw_decode(t[min(candidatos):])
    return obj


def _json_records(data) -> list:
    """Normaliza o payload do modelo em LISTA de documentos (dicts).

    Um PDF com N pagaveis (carne escaneado) faz o modelo responder um ARRAY, e
    `build_record_from_json` espera dict — mesmo com o JSON integro o array
    quebraria com AttributeError. Aceitar os dois formatos e o que transforma
    "1 leitura Vision = 1 conta" em "1 leitura Vision = N contas", cobrindo o
    carne ESCANEADO, que o split por pagina (dependente de texto) nunca alcanca.
    """
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    return []


def _to_decimal(value, default=None):
    """Converte texto/numero em float (2 casas). Aceita formato BR e 'R$'."""
    if value is None:
        return default
    s = str(value).strip().replace("R$", "").replace(" ", "")
    if s == "" or s.lower() in ("none", "nan", "null"):
        return default
    # Formato brasileiro (1.234,56) -> 1234.56
    if re.search(r",\d{1,2}$", s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return round(float(s), 2)
    except ValueError:
        return default


def resolve_amount_charged(rec: dict) -> float:
    """Valor a pagar (amount_charged).

    Quando o campo "(=) Valor cobrado" vem em branco no boleto (0), calcula a
    partir do documento: amount - desconto - outras deducoes + mora/multa +
    outros acrescimos. Em boleto simples (sem deducoes/acrescimos) o resultado
    e o proprio valor do documento. Se o campo (=) ja veio preenchido, respeita.
    """
    ac = rec.get("amount_charged") or 0
    if ac:
        return ac
    base = rec.get("amount")
    if base is None:
        return 0
    computed = (base
                - (rec.get("discount") or 0)
                - (rec.get("other_deductions") or 0)
                + (rec.get("fine_interest") or 0)
                + (rec.get("other_additions") or 0))
    return round(computed, 2) if computed > 0 else 0


def apply_barcode_amount(rec: dict) -> bool:
    """Tier 1 do resgate de valor: deriva amount do codigo de barras.

    So age quando amount esta ausente/zero E ha um boleto bancario FEBRABAN.
    Recalcula amount_charged e anota a origem. Retorna True se preencheu o valor.
    """
    if rec.get("amount"):
        return False
    bc_amount = amount_from_barcode(rec.get("barcode"))
    if not bc_amount:
        return False
    rec["amount"] = bc_amount
    rec["amount_charged"] = resolve_amount_charged(rec)
    _append_note(rec, "Valor derivado do código de barras FEBRABAN (texto sem valor)")
    return True


def _due_date_ddmmyy(due_date) -> str:
    """Converte vencimento 'YYYY-MM-DD' em 'DDMMYY' (ano com 2 digitos).

    Sem vencimento (ou data invalida), usa a data de extracao (hoje).
    """
    if due_date:
        try:
            return datetime.strptime(str(due_date)[:10], "%Y-%m-%d").strftime("%d%m%y")
        except ValueError:
            pass
    return datetime.now().strftime("%d%m%y")


def _format_brl(value) -> str:
    """Formata um valor numerico como moeda BR: 10999.99 -> 'R$ 10.999,99'."""
    # f-string usa formato US ('10,999.99'); troca os separadores para o padrao BR.
    s = f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


SYNTHETIC_INVOICE_NOTE = "N documento ausente — gerado de tipo+vencimento"


def fallback_invoice_number(doc_type: str, due_date, amount=None, payment_method="") -> str:
    """invoice_number sintetico quando o documento nao traz N do Documento.

    Regra de negocio:
    - Pagamento PIX sem tipo claro (payment_method='pix' E document_type='outro'):
      forma de pagamento + '_' + valor em moeda BR. Ex.: 'pix_R$ 10.999,99'.
    - Demais tipos: tipo_documento + '_' + vencimento em DDMMYY.
      Ex.: 'tributo_030626', 'boleto_100726'.
    A deduplicacao de sufixos '(2)', '(3)'... e feita no momento da gravacao
    no banco (read_emails.py — SupabaseControl.unique_invoice_number).
    """
    pm = (payment_method or "").lower()
    if pm == "pix" and (doc_type or "").lower() == "outro" and amount is not None:
        return f"{pm}_{_format_brl(amount)}"
    return f"{doc_type}_{_due_date_ddmmyy(due_date)}"


def has_document_number(value) -> bool:
    """True se ha um N do Documento utilizavel.

    Considera AUSENTE: vazio, ou valores sem nenhum digito — caso tipico do
    modelo capturar a Especie do Documento (DM, DS, NP) ou 'S/N' no lugar do
    numero. Um numero de documento valido sempre contem ao menos um digito.
    """
    s = (value or "").strip()
    return bool(s) and any(c.isdigit() for c in s)


# Marca do vencimento PRESUMIDO pela data da extracao. Lida pelo tier 2 (`_text_read_incomplete`)
# para reconhecer guia de arrecadacao cujo texto nao trouxe data — fonte unica da frase.
DUE_DATE_ABSENT_NOTE = "Vencimento ausente — usando data da extração"


def _drop_absent_due_date_note(rec: dict) -> None:
    """Retira `DUE_DATE_ABSENT_NOTE` — chamada por quem SUBSTITUI a data presumida por uma lida.

    Sem isso a marca sobrevivia na coluna "Observações" afirmando "usando data da extração"
    sobre um vencimento que veio do documento (GNRE digital: data-limite pelo regex)."""
    notas = rec.get("processing_notes")
    if not notas or DUE_DATE_ABSENT_NOTE not in notas:
        return
    restantes = [seg for seg in notas.split(" | ") if seg != DUE_DATE_ABSENT_NOTE]
    rec["processing_notes"] = " | ".join(restantes) or None


def ensure_due_date(rec: dict, notes: list) -> None:
    """Regra de negocio: vencimento ausente -> usa a data da extracao (hoje).

    Alguns documentos (ex.: CT-e/DACTE) chegam sem 'Vencimento'. Sem isso a conta
    fica sem data de pagamento. Preenche in-place com a data local do dia e
    registra a nota de auditoria.
    """
    if not rec.get("due_date"):
        rec["due_date"] = datetime.now().strftime("%Y-%m-%d")
        notes.append(DUE_DATE_ABSENT_NOTE)


# Motivo do descarte por TAMANHO: o modelo inseriu ou comeu digitos da linha de arrecadacao.
ARRECADACAO_LENGTH_DISCARD_REASON = "linha de arrecadação lida com tamanho inválido"
# Faixa de comprimento em que o texto devolvido e claramente uma linha digitavel mal transcrita.
_MISREAD_LINE_LENGTHS = range(40, 57)
BANK_LENGTH_NOTE_PREFIX = "Linha digitável lida com tamanho inválido"
_NOTE_DOC_TYPES = frozenset({"nfe", "nfse", "cte"})


def _read_date(data: dict, field: str, notes: list) -> "str | None":
    """Data do modelo (transcrita DD/MM/AAAA, ou ISO) em ISO. Ilegivel => None, com nota."""
    raw = data.get(field)
    iso = _iso_date(raw)
    if iso is None and raw not in (None, "") and str(raw).strip().lower() not in ("null", "none"):
        notes.append(f"Data ilegível descartada ({field}: {str(raw)[:30]!r})")
    return iso


def _misread_barcode_note(raw, barcode) -> "str | None":
    """Nota para o codigo que o modelo devolveu e a normalizacao RECUSOU. None = nada a dizer.

    Arrecadacao leva a marca canonica de descarte (aciona a releitura dedicada e protege o
    titulo na dedup). Nos demais so informa: marcar como descartado um numero qualquer que o
    modelo pos no campo mudaria as regras de fatura x boleto."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if barcode or len(digits) not in _MISREAD_LINE_LENGTHS:
        return None
    if digits.startswith("8"):
        return barcode_discarded_note(f"{ARRECADACAO_LENGTH_DISCARD_REASON} ({len(digits)} dígitos)")
    return f"{BANK_LENGTH_NOTE_PREFIX} ({len(digits)} dígitos) — não gravada"


# --- Montar registro a partir de JSON (Claude texto ou visao) ---
def build_record_from_json(pdf_path, data: dict, source: str) -> dict:
    notes = []
    cnpj    = re.sub(r"\D", "", str(data.get("supplier_cnpj") or ""))
    cpf     = re.sub(r"\D", "", str(data.get("supplier_cpf")  or ""))
    # Vision/LLM leu o DOCUMENTO: DV que nao fecha e OCR errando um codigo REAL.
    barcode = normalize_barcode_allow_misread(data.get("barcode"))
    due_date = _read_date(data, "due_date", notes)
    issue_date = _read_date(data, "issue_date", notes)
    if source in VISION_SOURCES:
        misread = _misread_barcode_note(data.get("barcode"), barcode)
        if misread:
            notes.append(misread)
    rec = {
        "source_file": pdf_path.name,
        "document_type": _normalize_doc_type(data.get("document_type") or "outro"),
        "extraction_source": source,
        "supplier_name": data.get("supplier_name"),
        "supplier_cnpj": cnpj if len(cnpj) == 14 else None,
        "supplier_cpf":  cpf  if len(cpf)  == 11 else None,
        "invoice_number": data.get("invoice_number"),
        "competence_date": data.get("competence_date"),
        "due_date": due_date,
        "issue_date": issue_date,
        "amount": _to_decimal(data.get("amount")),
        "currency": data.get("currency") or "BRL",
        "payment_method": data.get("payment_method") or "outro",
        "barcode": barcode or None,
        "description": data.get("description"),
        "status": "pendente",
        "nosso_numero": data.get("nosso_numero"),
        "payer_name": data.get("payer_name"),
        "payer_cnpj": re.sub(r"\D", "", str(data.get("payer_cnpj") or "")) or None,
        "processing_notes": None,
        "extracted_at": datetime.now(timezone.utc).isoformat(),
    }
    for vf in VALUE_FIELDS_ZERO:
        rec[vf] = _to_decimal(data.get(vf), 0)
    rec["amount_charged"] = resolve_amount_charged(rec)
    if cnpj and len(cnpj) != 14:
        notes.append("CNPJ do beneficiario invalido")
    # Boleto ESCANEADO: o OCR desloca digitos e o codigo, ainda com 44, fica corrompido
    # (valor 10x, fator impossivel). Descartado AQUI, antes de qualquer uso — abaixo ele
    # alimentaria o vencimento e, em `build_records`, o proprio VALOR da conta via
    # `apply_barcode_amount`. So no caminho VISUAL: no `pdf_text` os digitos vem do texto
    # do PDF e conferem (228/228 medidos), e o gate custaria barcodes bons.
    # `ref_date` = a data LIDA do documento, nunca "hoje": num reprocessamento historico
    # (varredura de meses atras) o fator legitimo ficaria a mais de 2 anos de hoje e o
    # gate apagaria codigo bom. O vencimento do documento e exatamente o que o fator
    # deveria reproduzir — e a referencia certa para julga-lo.
    #
    # 🔴 A CONSTANTE, nunca uma tupla literal: `docx_vision` (Vision sobre a imagem embutida
    # no Word) ficou de fora por dois meses justamente porque a lista estava escrita a mao
    # aqui — e' o OCR de uma imagem como os outros dois, e o print de boleto colado no Word
    # corrompe digito igual. E' a classe de defeito que `VISION_SOURCES` existe para impedir.
    # 🔴 EXCECAO: boleto de banco em guia FEDERAL segue no registro, mesmo refutado — e a prova
    # que faz o leitor RETER o documento (suspeita de guia falsa). Apagado aqui, ele nasceria conta.
    if source in VISION_SOURCES and not is_bank_slip_on_federal_guide(
            rec["document_type"], rec["barcode"]) and barcode_self_refuted(
            rec["barcode"], rec.get("amount"),
            rec.get("due_date") or rec.get("issue_date")):
        rec["barcode"] = None
        notes.append(barcode_discarded_note(
            "leitura visual refutada pelo próprio código"))
    # 🔴 As notas acumuladas ate aqui sao MATERIALIZADAS antes dos `apply_*` abaixo: eles
    # escrevem em `processing_notes` (via `_append_note`), e o join no FIM da funcao — como
    # era — apagava o que eles tinham anotado. A troca de vencimento pelo fator ficava sem
    # rastro nenhum no caminho visual (as 5 contas do scan de 21/09/2026).
    rec["processing_notes"] = " | ".join(notes) if notes else None
    apply_boleto_barcode_override(rec)
    apply_barcode_due_date(rec)   # fator do barcode x data lida — politica em barcode_due_date_supersedes
    notes = []
    ensure_due_date(rec, notes)
    # Emissao nao confiavel em guia de tributo: prefira nulo a uma data errada.
    if rec["document_type"] in TAX_DOC_TYPES and rec.get("issue_date"):
        rec["issue_date"] = None
        notes.append("Emissão ignorada (guia de tributo não tem data de emissão confiável)")
    if not has_document_number(rec["invoice_number"]):
        rec["invoice_number"] = fallback_invoice_number(
            rec["document_type"], rec["due_date"], rec.get("amount"), rec.get("payment_method"))
        notes.append(SYNTHETIC_INVOICE_NOTE)
    for nota in notes:
        _append_note(rec, nota)
    return rec


# --- Montar registro (dispatcher) ---
def build_records(pdf_path, raw, source, doc_text=None) -> list:
    """Registros de um arquivo — UM por pagavel (carne escaneado devolve N).

    `process_pdf` ja devolve lista, entao N registros aqui viram N contas sem
    nenhuma mudanca a jusante. Fonte unica: `build_record` e um wrapper desta.

    `doc_text` e o TEXTO REAL do documento, quando existir, e so o caminho visual o
    consome: ha casos em que o texto foi extraido e MESMO ASSIM se recorre ao Vision (o
    tier 2, em que o texto nao trouxe valor, e a pagina espelhada). Sem repassa-lo, o
    resultado do Vision substituia a extracao de texto INTEIRA e a data-limite
    deterministica se perdia junto.
    """
    if source in VISION_SOURCES:
        return _build_records_vision(pdf_path, raw, source, doc_text)
    return _build_records_text(pdf_path, raw, source)


# Motivo do descarte de codigo de ARRECADACAO no visual — lido por `_extract_records` para
# tentar a releitura dedicada da linha de 48 (`_recover_arrecadacao_barcode`).
ARRECADACAO_DV_DISCARD_REASON = "DV geral da arrecadação não confere na leitura visual"


def _discard_dv_refuted_barcode(rec: dict) -> bool:
    """2a barreira do caminho VISUAL: o DV geral do codigo de barras. Retorna True se descartou.

    O `barcode_self_refuted` (no builder) so pega o codigo cujo VALOR e FATOR saem deslocados;
    o modo de falha MEDIDO no acervo e outro — o modelo CONVERTE por conta propria a linha
    digitavel de 47 para 44 e erra o campo livre, deixando valor e fator INTACTOS (e por isso
    nao refutados). Medido: 20 barcodes assim, 100% `pdf_vision` — ZERO em pdf_text/email_body,
    onde os digitos vem do texto do PDF. Codigo errado e pior que ausente: nao casa a 2a via na
    dedup e nasce conta DUPLICADA.

    🔴 RODA NO FIM DA CADEIA, depois de `apply_barcode_due_date`/`apply_barcode_amount`, e nao
    dentro do builder. O motivo e o modo de falha: valor e fator continuam CERTOS num codigo
    assim, entao anula-lo antes da derivacao jogava fora a unica fonte deterministica do
    vencimento — desligando no Vision a rede que existe desde o id 435 (inversao dia/mes). O
    codigo alimenta a derivacao e so DEPOIS sai, porque o que nao se pode gravar e a chave de
    dedup corrompida.

    🔴 A NOTA e a marca canonica (`barcode_discarded_note`): `read_emails.find_financial_duplicate`
    a le para nao fundir este boleto com um irmao de mesmo valor e vencimento.

    🔴 ARRECADACAO tambem (`arrecadacao_dv_refuted`, modulo 10/11 pelo id_valor). A
    `barcode_dv_refuted` declara nao cobri-la, e o modo de falha existe la: na conta 1863 o
    Vision devolveu a guia DAMSP com os blocos EMBARALHADOS (44 digitos, comeca por '8', DV
    geral refutado) — passava inteiro e seria gravado como chave de dedup. O valor ja nao e
    adotado de codigo refutado (`amount_from_arrecadacao`); faltava nao GRAVA-LO."""
    barcode = rec.get("barcode")
    if is_bank_slip_on_federal_guide(rec.get("document_type"), barcode):
        return False    # o leitor retem o documento; sem o codigo ele nasceria conta
    if barcode_dv_refuted(barcode):
        motivo = "DV não confere na leitura visual"
    elif arrecadacao_dv_refuted(barcode):
        motivo = ARRECADACAO_DV_DISCARD_REASON
    else:
        return False
    rec["barcode"] = None
    _append_note_once(rec, barcode_discarded_note(motivo))
    return True


def _build_records_vision(pdf_path, raw, source, doc_text=None) -> list:
    """Registros a partir da resposta JSON do modelo (fontes de `VISION_SOURCES`).

    Contraparte simetrica de `_build_records_text`. A simetria e o ponto: enquanto este
    ramo era codigo INLINE no dispatcher e o outro tinha funcao propria, as duas correcoes
    de GUIA DE ARRECADACAO existiam so num lado — o invariante do valor "total a recolher"
    e do vencimento "data-limite" nao valia para guia ESCANEADA.
    """
    try:
        data = _parse_json_payload(raw)
    except json.JSONDecodeError:
        # Falha de EXTRACAO, nao documento sem valor. Como registro de falha,
        # nao entra no CSV: o e-mail fica 'pendente' (visivel, reprocessavel)
        # e cai no fallback do corpo, em vez de virar 'extraído' com 0 contas
        # e uma linha 'sem_valor' que culpa o documento pelo erro do extrator.
        return [_failure_record(pdf_path, "Vision retornou resposta não-JSON")]
    itens = _json_records(data)
    # Data-limite impressa: quando ha texto do documento, o regex DETERMINISTICO vence o
    # modelo — e a mesma precedencia do caminho de texto. Num PDF escaneado (ou imagem)
    # nao ha texto nenhum, e ai a unica fonte possivel e o campo que o prompt pede.
    #
    # 🔴 SO COM UM PAGAVEL. O regex e do documento INTEIRO e devolve a PRIMEIRA data-limite
    # que encontrar; com N pagaveis ela seria carimbada em TODOS, dando a guia 2 o dia-limite
    # da guia 1 — data errada, plausivel e silenciosa. E' a mesma armadilha que faz o caminho
    # de TEXTO recusar N pagaveis (o barcode do primeiro indo para todos). Com N itens, cada
    # um usa o `payment_deadline` que o modelo leu DELE.
    text_deadline = extract_payment_deadline_from_text(doc_text) if len(itens) == 1 else None
    recs = []
    for item in itens:
        rec = build_record_from_json(pdf_path, item, source)
        apply_barcode_amount(rec)  # tier 1: valor via codigo de barras
        # GUIA DE ARRECADACAO — as duas correcoes, agora tambem no caminho visual.
        # `ocr_barcode=True`: aqui os digitos do codigo sao OCR, entao a sobrescrita do
        # valor passa pela segunda barreira (ver `apply_arrecadacao_amount`).
        apply_arrecadacao_amount(rec, ocr_barcode=True)
        # A data-limite tem DUAS procedencias aqui, e a contraprova segue a PROCEDENCIA,
        # nao o call site: a do TEXTO e deterministica e entra sem cruzamento; a do MODELO
        # cruza com o vencimento que ele leu do MESMO documento. Colapsar os dois num
        # `text_deadline or ...` com contraprova fixa submeteria a data deterministica a
        # uma guarda que ela nao precisa — e sem contraprova nenhuma deixaria a transcricao
        # do modelo entrar crua, que e o buraco que isto fecha.
        if text_deadline is not None:
            apply_arrecadacao_deadline(rec, text_deadline)
        else:
            apply_arrecadacao_deadline(rec, item.get("payment_deadline"),
                                       doc_due_date=_iso_date(item.get("due_date")))
        # Nº do Documento pelo texto: mesma precedência e mesmo corte de UM pagável da
        # data-limite acima (o regex é do documento inteiro).
        if len(itens) == 1:
            apply_boleto_document_number(rec, doc_text)
        _discard_dv_refuted_barcode(rec)
        recs.append(rec)
    if not recs:
        return [_failure_record(
            pdf_path, "Vision retornou JSON sem nenhum documento reconhecível")]
    return recs


def _build_records_text(pdf_path, raw, source) -> list:
    """Registro a partir da leitura do TEXTO pelo Claude — a unica leitura do texto.

    🔴 NAO HA contingencia por regex, e nao reintroduzir: quando a leitura falha, o resultado e
    um registro de FALHA (o `_extract_records` ainda tenta o Vision no PDF; falhando tambem, o
    erro fica visivel e reprocessavel). Valor, vencimento, fornecedor e CNPJ deduzidos do texto
    viravam conta "bem-sucedida" e errada — a unica que essa via gravou em 1.365 contas de
    texto saiu com R$ 1,00 no lugar de R$ 716,14 (conta 2678). Erro de API propaga como
    ApiUnavailableError.
    """
    try:
        data = extract_fields_with_claude(raw)
        itens = _json_records(data)
        if len(itens) > 1:
            # N pagaveis num PDF de TEXTO que `_payable_pages` nao separou (linha digitavel
            # quebrada — caso id 473/474). O EXTRACTION_PROMPT e compartilhado com o Vision e
            # pede ARRAY, entao o modelo responde N aqui tambem. Gravar os N neste ponto NAO
            # da: o pos-processamento abaixo (`extract_linha_digitavel(raw)`, `apply_*`) e do
            # documento INTEIRO e daria a TODOS o barcode do PRIMEIRO — colisao na dedup, que
            # faz os demais sumirem. Devolver FALHA aqui e melhor que 1 conta "bem-sucedida"
            # com os outros pagaveis perdidos em silencio — e, na pratica, RECUPERA o
            # documento: sem `amount`, o `_extract_records` cai no fallback tier-2, que manda
            # o PDF inteiro ao Vision — o caminho que ACEITA array e devolve os N com o
            # barcode de CADA item. So se o Vision tambem falhar a falha persiste, e ai o
            # e-mail fica 'pendente' (visivel, reprocessavel) em vez de 'extraído' com 1
            # conta errada.
            log.warning(f"  {len(itens)} pagáveis num único PDF de texto — split por página "
                        f"não separou; registro de falha (reprocessável)")
            return [_failure_record(
                pdf_path,
                f"{len(itens)} pagáveis num único PDF de texto — split por página não separou")]
        if not itens:
            raise ValueError("resposta do modelo sem nenhum documento reconhecível")
        rec = build_record_from_json(pdf_path, itens[0], source)
    except VisionTruncatedError as e:
        # Truncagem NAO e "documento ruim": o modelo leu, nos cortamos. O motivo proprio vai na
        # falha, para /erros distinguir teto de tokens de documento ilegivel. Precede o
        # `except Exception`.
        log.warning(f"  Extração via Claude (texto) truncada — registro de falha ({e})")
        return [_failure_record(pdf_path, f"Resposta do modelo truncada: {e}")]
    except Exception as e:
        if _is_api_unavailable(e):
            raise ApiUnavailableError(str(e)) from e
        if _api_rejected_document(e):
            # A API recusou ESTE documento. Falha explicita, com o motivo que a API deu.
            log.warning(f"  API recusou o documento ({e}) — registro de falha")
            return [_failure_record(pdf_path, f"Documento recusado pela API: {e}")]
        # Traceback preservado para o inesperado; JSON invalido ja foi relido e logado.
        log.warning(f"  Leitura do texto pelo Claude falhou ({e}) — registro de falha",
                    exc_info=not isinstance(e, json.JSONDecodeError))
        return [_failure_record(pdf_path, f"Leitura do texto pelo modelo falhou: {e}")]

    # Barcode: regex deterministica tem prioridade sobre o LLM.
    # Se nao encontrar no texto (ex: fonte OCR-B ilegivel), tenta Vision.
    # Se nenhum metodo deterministico funcionar, preserva o que Claude extraiu.
    ld = extract_linha_digitavel(raw)
    if ld is None:
        log.info("  → linha digitável não encontrada no texto — tentando Vision barcode")
        ld = _try_barcode_vision(pdf_path)
        if ld:
            log.info(f"  → barcode recuperado via Vision ({len(ld)} dígitos)")
    recovered = normalize_barcode_allow_misread(ld)
    if recovered:
        rec["barcode"] = recovered
    # Tier 1: valor ausente no texto mas presente no codigo de barras bancario.
    apply_barcode_amount(rec)
    # GUIA DE ARRECADACAO (GNRE/DARE/tributo): o valor a pagar e o "Total a Recolher"
    # (principal + atualizacao + juros + multa), que o emissor codifica no codigo de
    # barras — e NAO o "Valor Principal" que o LLM copia do lado. SOBRESCREVE, porque o
    # numero errado tambem e um numero e o `apply_barcode_amount` acima nao o corrigiria.
    apply_arrecadacao_amount(rec)
    # 🔴 Data PRESUMIDA sai antes de o fator decidir: o codigo recuperado AQUI chega depois de o
    # builder ter posto "hoje", que passava por data lida e vencia o fator de um boleto atrasado.
    bank_code = bool(rec.get("barcode")) and arrecadacao_44(rec["barcode"]) is None
    presumed = bank_code and _clear_presumed_due_date(rec)
    # Vencimento pelo fator do barcode recuperado aqui (regex/Vision) — idempotente com o
    # builder; cobre o caso do LLM ter perdido o barcode que o regex/Vision recuperou. Os gates
    # (valor + venc >= emissao) evitam sobrescrever com fator mal lido/stale.
    apply_barcode_due_date(rec)
    # PRIORIDADE MAXIMA (analise do PDF REAL): a data de vencimento IMPRESSA no texto do PDF, quando
    # presente e plausivel (>= emissao), VENCE o LLM e o fator do barcode — a data impressa e a
    # verdade do boleto (id 473/474 securitizado: fator stale de 2025 vs vencimento impresso de 2026).
    apply_text_due_date(rec, raw)
    if presumed:
        _settle_due_date_dependents(rec)  # sem outra fonte, volta a presumida, marcada
    # Boleto com PIX: barcode de boleto valido (recuperado aqui via regex/Vision)
    # define o pagamento como boleto, sobrepondo um payment_method='pix' do LLM.
    apply_boleto_barcode_override(rec)
    # Beneficiário Final vence Beneficiário/Cedente (boleto securitizado): override
    # determinístico do fornecedor a partir do TEXTO do PDF (imune à escolha do LLM).
    apply_beneficiario_final(rec, raw)
    # Nº do Documento IMPRESSO vence o do modelo (que alternava com o Nosso Número no carnê).
    apply_boleto_document_number(rec, raw)
    return [rec]

# --- Falha genérica (registro de erro) ---
def _failure_record(pdf_path, note: str) -> dict:
    return {"source_file": pdf_path.name, "document_type": "ERRO",
            "extraction_source": "falha", "status": "falha",
            "processing_notes": note, "extracted_at": datetime.now(timezone.utc).isoformat(),
            **{c: None for c in CSV_COLUMNS if c not in
               ["source_file", "document_type", "extraction_source",
                "status", "processing_notes", "extracted_at"]}}


# --- Descriptografia de PDF protegido por senha ---
def _pdf_is_encrypted(pdf_path) -> bool:
    """True se o PDF exige senha para abrir. Em erro, assume não-cifrado (não bloqueia)."""
    try:
        return pypdf.PdfReader(str(pdf_path)).is_encrypted
    except Exception:
        return False


def _pdf_text_readable(pdf_path) -> bool:
    """True se o pdfplumber/pdfminer consegue LER texto do PDF sem senha. Cobre o caso
    comum de boleto cifrado só com senha de DONO (senha de USUARIO vazia + flags de
    restrição): o pypdf marca is_encrypted=True e reader.decrypt('') devolve 0 (nao
    decifra), mas o pdfminer abre o arquivo transparentemente. Sem esse fallback, o
    boleto legivel era descartado como 'protegido por senha' (caso SB Credito)."""
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            return any((page.extract_text() or "").strip() for page in pdf.pages[:2])
    except Exception:
        return False


def _decrypt_pdf(pdf_path, passwords) -> "Path | None":
    """Tenta abrir o PDF cifrado com cada senha candidata (senha vazia primeiro, depois
    as fornecidas — prefixos e CNPJ completo do pagador; ver read_emails.
    pdf_password_candidates). Em sucesso, grava uma cópia
    DESCRIPTOGRAFADA num arquivo temporário e devolve seu Path. Sem senha que abra →
    None (o PDF segue ilegível e o caller cai no fallback do corpo). Um PdfReader novo
    por tentativa evita estado residual de uma senha incorreta anterior."""
    for pw in ["", *(passwords or [])]:
        try:
            reader = pypdf.PdfReader(str(pdf_path))
            if reader.decrypt(pw):  # > 0 = senha aceita
                writer = pypdf.PdfWriter()
                for page in reader.pages:
                    writer.add_page(page)
                fd, tmp = tempfile.mkstemp(suffix=".pdf", prefix="dec_")
                with os.fdopen(fd, "wb") as fh:
                    writer.write(fh)
                log.info(f"  → PDF descriptografado (senha de {len(pw)} dígitos)" if pw
                         else "  → PDF aberto sem senha (só restrições de dono)")
                return Path(tmp)
        except Exception:
            continue
    return None


# --- Documento com VÁRIOS pagáveis (carnê de boletos, guias FGTS Digital, etc.) ---
# Regex de PIX Copia-e-Cola (payload EMV do BR Code). Âncoras fortes de PIX de COBRANÇA:
# o payload começa em "000201..." e a chave de cobrança do BC é "br.gov.bcb.pix". Não casam
# texto comum. (Comprovante de pagamento JÁ feito é barrado a montante por
# subject_is_payment_confirmation, então isto não vira conta espúria.)
def _has_pix_emv(text: str) -> bool:
    """True se o texto tem um PIX Copia-e-Cola (payload EMV / BR Code)."""
    norm = re.sub(r"\s+", "", text or "").lower()
    return "br.gov.bcb.pix" in norm or "00020101" in norm


# Linha digitável de ARRECADAÇÃO: 4 blocos de 11 dígitos + 1 DV cada (48 no total),
# ou o código de barras contínuo de 48. Ancorado no FORMATO (não num "44+ chars" ganancioso,
# que casaria uma tabela de valores/CPFs numa página de detalhamento).
_ARRECADACAO_LINE_RE = re.compile(
    r"\d{11}[-.\s]?\d[-.\s]+\d{11}[-.\s]?\d[-.\s]+\d{11}[-.\s]?\d[-.\s]+\d{11}[-.\s]?\d"
)
_BARCODE_48_RE = re.compile(r"(?<!\d)\d{48}(?!\d)")
# Mesma forma, testada a cada INICIO de grupo de digitos (lookahead permite sobreposicao):
# um numero longo antes da linha fazia o casamento comecar nele e consumir a linha real.
_ARRECADACAO_OVERLAP_RE = re.compile(
    r"(?<!\d)(?=(" + _ARRECADACAO_LINE_RE.pattern + r")(?!\d))")


def _text_arrecadacao_barcode(text: str) -> "str | None":
    """A linha digitável/código de ARRECADAÇÃO de 48 dígitos do texto, ou None.

    Tributo, guia ou concessionária — validado por is_boleto_barcode. extract_linha_digitavel
    só cobre o boleto FEBRABAN de 47; esta é a outra família de pagável impressa."""
    t = text or ""
    for m in _ARRECADACAO_LINE_RE.finditer(t):
        digits = re.sub(r"\D", "", m.group())
        if is_boleto_barcode(digits):
            return digits
    for m in _BARCODE_48_RE.finditer(t):
        if is_boleto_barcode(m.group()):
            return m.group()
    # Ultima passada, so aceita com TODOS os DVs conferindo.
    for m in _ARRECADACAO_OVERLAP_RE.finditer(t):
        digits = re.sub(r"\D", "", m.group(1))
        if arrecadacao_line_is_consistent(digits):
            return digits
    return None


def _page_has_payable(text: str) -> bool:
    """True quando a página traz um INSTRUMENTO DE PAGAMENTO — a definição genérica de
    "página pagável", que distingue uma guia/boleto de uma página de detalhamento
    (relação de trabalhadores, instruções). Em ordem de confiabilidade:
      1) linha digitável de boleto (47 díg FEBRABAN — extract_linha_digitavel);
      2) linha/código de arrecadação (48 díg — tributo/guia/concessionária);
      3) PIX Copia-e-Cola (guias sem código de barras, ex.: FGTS Digital/GFD).
    Página de detalhamento NUNCA tem instrumento próprio → não conta (verificado no PDF
    real do FGTS: p.1-2 têm PIX, p.3-10 de relação de trabalhadores não têm nada)."""
    return (
        bool(extract_linha_digitavel(text))
        or _text_arrecadacao_barcode(text) is not None
        or _has_pix_emv(text)
    )


def _payable_pages(pdf_path) -> "list[int]":
    """Índices 0-based das páginas que são um PAGÁVEL (têm instrumento de pagamento — ver
    _page_has_payable). Com ≥2, process_pdf divide o PDF e emite um registro por página
    (carnê de boletos, guia FGTS Mensal + Consignado, etc.). Rede de segurança: se uma
    página não-pagável escapar do critério, o registro dela sai sem `amount` e o pipeline
    a jusante o descarta (validação `sem_valor` em extract_and_store_accounts) — não vira
    conta espúria; o gate ≥2 preserva o contrato "1 pagável ⇒ 1 registro"."""
    pages = []
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            for i, p in enumerate(pdf.pages):
                if _page_has_payable(p.extract_text() or ""):
                    pages.append(i)
    except Exception:
        pass
    return pages


def _write_single_page(pdf_path, index) -> Path:
    """Grava a página `index` num PDF temporário de uma página (para extrair 1 boleto)."""
    reader = pypdf.PdfReader(str(pdf_path))
    writer = pypdf.PdfWriter()
    writer.add_page(reader.pages[index])
    fd, tmp = tempfile.mkstemp(suffix=".pdf", prefix=f"p{index + 1}_")
    with os.fdopen(fd, "wb") as fh:
        writer.write(fh)
    return Path(tmp)


# --- Processar um PDF (orquestrador) ---
def process_pdf(pdf_path, force_vision=False, pdf_passwords=None):
    """Processa um PDF → LISTA de registros (1+).

    - PDF protegido por senha: tenta as senhas candidatas (prefixos e CNPJ completo do
      pagador, threaded pelo read_emails) e descriptografa; esgotadas as tentativas, devolve um
      registro de falha (o read_emails cai no fallback do corpo).
    - Carnê (vários boletos, N páginas com linha digitável): emite UM registro por
      boleto (o downstream já cria uma conta por linha do CSV).
    - Demais PDFs: um único registro.
    """
    # Anexo de IMAGEM (jpg/png/...): vai direto ao Claude Vision. Não passa por
    # pdfplumber/descriptografia/carnê (todos abrem o arquivo como PDF e quebrariam).
    if _is_image_file(pdf_path):
        recs = _extract_image(pdf_path)
        for rec in recs:
            rec["source_file"] = pdf_path.name
        return recs

    # Anexo .docx (Word): ZIP+XML, NUNCA um PDF. Roteado antes de descriptografia/`_payable_pages`/
    # pdfplumber (todos abrem o arquivo como PDF) e antes de qualquer caminho Vision, cujo bloco
    # declararia `application/pdf` para bytes de ZIP.
    if is_docx(pdf_path):
        recs = _extract_docx(pdf_path)
        for rec in recs:
            rec["source_file"] = pdf_path.name
        return recs

    tmps: list[Path] = []
    work = pdf_path
    try:
        if _pdf_is_encrypted(pdf_path):
            dec = _decrypt_pdf(pdf_path, pdf_passwords)
            if dec is not None:
                tmps.append(dec)
                work = dec
            elif _pdf_text_readable(pdf_path):
                # Cifrado apenas com senha de DONO (senha de usuario vazia): o pypdf
                # nao decifra, mas o pdfminer/pdfplumber le normalmente. Segue com o
                # ORIGINAL em vez de descartar como ilegivel (caso SB Credito).
                log.info(f"  → {pdf_path.name}: cifrado so com restricoes de dono — lido via pdfplumber")
                work = pdf_path
            else:
                log.warning(f"  ✗ {pdf_path.name}: protegido por senha — nenhuma senha candidata abriu")
                return [_failure_record(pdf_path, "PDF protegido por senha — nenhuma senha candidata (CNPJ) abriu")]

        # 🔴 Página CIFRADA (fonte sem ToUnicode) nunca é lida pelo texto, e não tem linha
        # digitável legível: `_payable_pages` não a conta, e o split por si só a deixaria de fora.
        unreadable = [] if force_vision else unreadable_text_pages(work)
        payable_pages = [i for i in _payable_pages(work) if i not in unreadable]
        if len(payable_pages) >= 2:
            # O split continua decidido pelas páginas LEGÍVEIS. Cada cifrada entra como página
            # a mais, lida ISOLADA pelo Vision: o documento inteiro numa leitura só fazia o carnê
            # depender de uma resposta que pode truncar (12 boletos legíveis → 0 contas).
            # 🔴 As cifradas vão ao FIM: o sufixo #N do gmail_message_id é posicional, e antes
            # elas não geravam registro — no fim, as legíveis já gravadas mantêm o id.
            pages = ([(i, force_vision) for i in payable_pages]
                     + [(i, True) for i in unreadable])
            log.info(f"  → {len(payable_pages)} pagáveis no PDF"
                     + (f" + {len(unreadable)} página(s) de texto ilegível ao Vision"
                        if unreadable else "")
                     + " — um registro por página")
            recs = []
            for idx, page_vision in pages:
                page_pdf = _write_single_page(work, idx)
                tmps.append(page_pdf)
                page_recs = _extract_records(page_pdf, force_vision=page_vision)
                for rec in page_recs:
                    rec["source_file"] = pdf_path.name  # preserva o nome do arquivo original
                    if idx in unreadable and rec.get("extraction_source") in VISION_SOURCES:
                        # Lida sem o resto do documento: pode ser o resumo do carnê, não um boleto.
                        _append_note_once(rec, UNREADABLE_PAGE_NOTE)
                recs.extend(page_recs)
                if any(r.get("extraction_source") == "erro_api" for r in page_recs):
                    break  # circuit breaker: não gasta chamadas nos demais pagáveis
            return recs

        # Documento único OU carnê ESCANEADO: sem texto, `_payable_pages` devolve 0 e
        # o PDF inteiro vai numa leitura só — o modelo responde um array e cada
        # pagável vira um registro aqui. Com página cifrada e menos de 2 pagáveis legíveis, o
        # documento inteiro vai ao Vision sem `doc_text` — a cifra não é fonte (conta 3261).
        if unreadable:
            log.info(f"  → {pdf_path.name}: camada de texto ilegível (fonte sem ToUnicode) "
                     f"— documento inteiro ao Vision")
        recs = _extract_records(work, force_vision=force_vision or bool(unreadable))
        for rec in recs:
            rec["source_file"] = pdf_path.name
        return recs
    finally:
        for t in tmps:
            try:
                t.unlink()
            except Exception:
                pass


# --- Releitura dedicada da DATA (dia e mês trocados) ---
# O modelo converte a data impressa para ISO e as vezes troca dia e mes (conta 2941). Pedir a
# transcricao no prompt PRINCIPAL corrige a data mas muda a leitura do codigo de barras (2 de 27
# documentos perderam o codigo) — por isso a transcricao e pedida aqui, a parte, e so a data.
_DUE_DATE_ONLY_PROMPT = (
    "Neste documento financeiro brasileiro, encontre a data limite para pagar. Se houver o rótulo "
    "'Documento Válido para pagamento', 'Válido para pagamento até', 'Pagar até' ou 'Data limite "
    "para pagamento', use essa data; senão use a data do rótulo 'Vencimento'. TRANSCREVA "
    "exatamente como impressa, no formato DD/MM/AAAA. Responda SOMENTE a data. Se não houver, "
    "responda null."
)
DUE_DATE_SWAP_NOTE_PREFIX = "Dia e mês corrigidos pela releitura dedicada da data"
DUE_DATE_DIVERGES_NOTE_PREFIX = "Releitura da data leu"
# Perdeu o codigo de barras (a fonte deterministica) e nenhuma releitura confirmou a data ambigua.
DUE_DATE_UNCONFIRMED_NOTE = ("Vencimento sem confirmação (código de barras descartado; dia e mês "
                             "podem estar trocados): confira o papel")

# --- Releitura dedicada das LINHAS DIGITAVEIS bancarias (codigo perdido na leitura principal) ---
# Defeito medido (conta 3022): num PDF com 6 boletos o modelo engoliu 3 digitos de UMA linha de 47,
# o resto passou por "codigo de 44", foi refutado e descartado — e com ele o fator, que era a unica
# coisa que desfaria o dia/mes trocado. Pedindo as linhas COMO IMPRESSAS, 6 de 6 voltaram integras.
_BANK_SLIPS_PROMPT = (
    "Este documento contém um ou mais boletos bancários brasileiros. Para CADA boleto, transcreva "
    "exatamente o que está impresso: a linha digitável (47 dígitos, com os pontos e espaços como no "
    "papel, SEM converter para código de barras), o vencimento no formato DD/MM/AAAA e o valor do "
    "documento. Recibo do pagador e ficha de compensação do mesmo boleto contam UMA vez. Responda "
    'SOMENTE um array JSON: [{"linha_digitavel": "...", "vencimento": "DD/MM/AAAA", '
    '"valor": "0.000,00"}]. Use null no que não estiver legível.'
)


def _try_bank_slips_vision(pdf_path) -> list:
    """Boletos do documento pela releitura dedicada: `[{barcode, due_date, amount}]`.

    `barcode` so vem preenchido com a linha impressa TOTALMENTE conferida; `due_date` so com a
    transcricao DD/MM/AAAA. Conferencia opcional: qualquer falha devolve [] com aviso."""
    import anthropic
    sufixo = Path(pdf_path).suffix.lower()
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key or (sufixo != ".pdf" and sufixo not in _IMAGE_MEDIA_TYPES):
        return []
    try:
        block, _src = _vision_source_block(Path(pdf_path))
        client = anthropic.Anthropic(api_key=api_key, timeout=CLAUDE_API_TIMEOUT_SECONDS)
        _text, data, error = _request_json(
            lambda: client.messages.create(
                model=CLAUDE_MODEL, max_tokens=VISION_MAX_TOKENS, temperature=0,
                messages=[{"role": "user", "content": [
                    block, {"type": "text", "text": _BANK_SLIPS_PROMPT}]}]),
            f"releitura dos boletos ({Path(pdf_path).name})")
        if error is not None:
            log.warning(f"  Releitura dos boletos sem JSON ({Path(pdf_path).name}): {error}")
            return []
        return [_read_slip(item) for item in _json_records(data)]
    except Exception as e:  # noqa: BLE001 — conferencia opcional: nunca derruba o registro
        log.warning(f"  Releitura dos boletos falhou ({Path(pdf_path).name}): {e}")
        return []


def _read_slip(item: dict) -> dict:
    printed = str(item.get("vencimento") or "").strip()
    return {
        "barcode": barcode_from_printed_line(item.get("linha_digitavel")),
        "due_date": _iso_date(printed) if re.fullmatch(r"\d{2}/\d{2}/\d{4}", printed) else None,
        "amount": _to_decimal(item.get("valor")),
    }


def _same_amount(a, b) -> bool:
    return a is not None and b is not None and abs(float(a) - float(b)) <= 0.01


def _lost_bank_code(rec: dict) -> bool:
    """O registro visual tinha um codigo BANCARIO e ficou sem ele?"""
    notes = rec.get("processing_notes") or ""
    if rec.get("barcode") or rec.get("extraction_source") not in VISION_SOURCES:
        return False
    if ARRECADACAO_DV_DISCARD_REASON in notes or ARRECADACAO_LENGTH_DISCARD_REASON in notes:
        return False
    if barcode_was_discarded(notes):
        return True
    # Documento fiscal traz chave longa no campo (NFS-e nacional: 50 digitos), nao linha de boleto.
    return BANK_LENGTH_NOTE_PREFIX in notes and rec.get("document_type") not in _NOTE_DOC_TYPES


def _bank_line_for(rec: dict, recs: list, slips: list) -> "str | None":
    """O codigo relido que pertence a `rec`, so quando a correspondencia e UNICA.

    O valor e a chave: um unico registro sem codigo com aquele valor e uma unica linha relida
    daquele valor que nenhum irmao ja usa. Carne de parcelas iguais com duas perdidas fica sem.
    Um boleto de mesmo valor SEM linha conferida tambem veta, salvo quando traz a MESMA data da
    linha candidata: com outra data, ou sem data legivel, a linha valida pode ser a do outro
    titulo e a que falhou, a deste."""
    amount = rec.get("amount")
    if not amount or sum(
            1 for r in recs if not r.get("barcode") and _same_amount(r.get("amount"), amount)) != 1:
        return None
    taken = {r.get("barcode") for r in recs}
    found = {s["barcode"] for s in slips
             if s["barcode"] and s["barcode"] not in taken
             and _same_amount(amount_from_barcode(s["barcode"]), amount)}
    if len(found) != 1:
        return None
    code = found.pop()
    own = {s["due_date"] for s in slips if s["barcode"] == code} - {None}
    unproven = {s["due_date"] for s in slips
                if not s["barcode"] and _same_amount(s["amount"], amount)}
    return None if unproven - own else code


def _recover_bank_barcodes(recs: list, read_slips) -> int:
    """Devolve o codigo de barras bancario perdido e reaplica o fator. Retorna quantos voltaram.

    `read_slips` e a releitura (preguicosa): so e chamada quando ha codigo a recuperar."""
    lost = [r for r in recs if _lost_bank_code(r) and r.get("amount")]
    if not lost:
        return 0
    # Casamento decidido sobre o estado ORIGINAL: recuperar um nao desambigua o irmao.
    slips = read_slips()
    found = [(rec, _bank_line_for(rec, recs, slips)) for rec in lost]
    recovered = 0
    for rec, code in found:
        if code is None:
            log.info("  → releitura não confirmou a linha digitável — segue sem barcode")
            continue
        # Nada do que o codigo perdido (ou a falta de data) decidiu pode passar por "data lida".
        _undo_discarded_barcode_due_date(rec)
        _clear_presumed_due_date(rec)
        _drop_barcode_discard_note(rec)
        _drop_notes_starting(rec, BANK_LENGTH_NOTE_PREFIX)
        rec["barcode"] = code
        apply_boleto_barcode_override(rec)
        apply_barcode_due_date(rec)
        _settle_due_date_dependents(rec)
        recovered += 1
        log.info("  → linha digitável recuperada pela releitura dedicada")
    return recovered


def _try_due_date_vision(pdf_path) -> "str | None":
    """Vencimento TRANSCRITO (DD/MM/AAAA) por uma leitura so da data, em ISO. Falha => None."""
    import anthropic
    sufixo = Path(pdf_path).suffix.lower()
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key or (sufixo != ".pdf" and sufixo not in _IMAGE_MEDIA_TYPES):
        return None
    try:
        block, _src = _vision_source_block(Path(pdf_path))
        client = anthropic.Anthropic(api_key=api_key, timeout=CLAUDE_API_TIMEOUT_SECONDS)
        resp = client.messages.create(
            model=CLAUDE_MODEL, max_tokens=30, temperature=0,
            messages=[{"role": "user", "content": [
                block, {"type": "text", "text": _DUE_DATE_ONLY_PROMPT}]}],
        )
        answer = resp.content[0].text.strip()
    except Exception as e:  # noqa: BLE001 — conferencia opcional: nunca derruba o registro
        log.warning(f"  Releitura da data falhou ({Path(pdf_path).name}): {e}")
        return None
    # So o formato pedido: uma resposta ISO seria a mesma conversao que se quer conferir.
    return _iso_date(answer) if re.fullmatch(r"\d{2}/\d{2}/\d{4}", answer) else None


def _swap_day_month(iso) -> "str | None":
    """A data com dia e mes trocados, quando a troca produz OUTRA data valida; senao None."""
    current = _coerce_date(iso)
    if current is None or current.day > 12 or current.day == current.month:
        return None
    return date(current.year, current.day, current.month).isoformat()


def _due_date_needs_check(rec: dict, doc_text) -> bool:
    """So vale pagar a releitura quando a data visual e ambigua e NADA deterministico a confirma."""
    if rec.get("extraction_source") not in VISION_SOURCES or not rec.get("amount"):
        return False                                   # sem valor nao vira conta
    if (rec.get("document_type") in _NOTE_DOC_TYPES and not rec.get("barcode")
            and rec.get("payment_method") not in ("boleto", "pix")):
        return False             # NF-e/NFS-e/CT-e pura e pulada: a data nao vira conta
        # (com PIX copia e cola o prompt classifica como 'boleto': ha instrumento pagavel)
    due = str(rec.get("due_date") or "")[:10]
    if _swap_day_month(due) is None:
        return False
    if DUE_DATE_ABSENT_NOTE in (rec.get("processing_notes") or ""):
        return False                                   # presumida: nao ha leitura a conferir
    if _damsp_code_due(rec) is not None:
        return False
    factor = authoritative_barcode_due_date(
        rec.get("barcode"), rec.get("amount"),
        rec.get("issue_date") or rec.get("extracted_at"), issue_date=rec.get("issue_date"))
    printed = (extract_due_date_from_text(doc_text), extract_payment_deadline_from_text(doc_text))
    return due != factor and due not in printed


def _slip_due_date(rec: dict, recs: list, slips: list) -> "str | None":
    """Vencimento relido do boleto de `rec` num documento com VARIOS pagaveis, ou None.

    Com codigo de barras, casa por ele. Sem codigo, por valor — e so se o valor for de um unico
    registro e TODAS as entradas daquele valor concordarem numa data. Entrada sem data legivel
    conta como discordancia: a unica data legivel pode ser a de outro titulo."""
    code, amount = rec.get("barcode"), rec.get("amount")
    if code:
        dates = {s["due_date"] for s in slips if s["barcode"] == code}
    elif sum(1 for r in recs if _same_amount(r.get("amount"), amount)) == 1:
        dates = {s["due_date"] for s in slips if _same_amount(s["amount"], amount)}
    else:
        return None
    return dates.pop() if len(dates) == 1 else None


def _verify_ambiguous_due_date(pdf_path, recs: list, doc_text=None, read_slips=None) -> int:
    """Confere dia x mes dos registros visuais ambiguos. Retorna quantas datas foram trocadas.

    Altera apenas quando a releitura devolve EXATAMENTE a troca; outra divergencia nao diz qual
    leitura errou e vira observacao. O texto do documento so confirma quando ha UM pagavel."""
    single = len(recs) == 1
    targets = [r for r in recs if _due_date_needs_check(r, doc_text if single else None)]
    swapped = 0
    for rec in targets:
        if single:
            reread = _try_due_date_vision(pdf_path)
        else:
            slips = read_slips() if read_slips else _try_bank_slips_vision(pdf_path)
            reread = _slip_due_date(rec, recs, slips)
        swapped += _apply_reread_due_date(rec, reread)
    return swapped


def _apply_reread_due_date(rec: dict, reread) -> bool:
    current = str(rec["due_date"])[:10]
    if reread is None:
        if _lost_bank_code(rec):
            _append_note_once(rec, DUE_DATE_UNCONFIRMED_NOTE)
        return False
    if reread == current:
        return False
    issued = str(rec.get("issue_date") or "")[:10]
    if reread != _swap_day_month(current) or (issued and reread < issued):
        _append_note_once(rec, f"{DUE_DATE_DIVERGES_NOTE_PREFIX} {reread} e o vencimento ficou "
                               f"{current}: confira o papel")
        return False
    rec["processing_notes"] = strip_due_date_notes(rec.get("processing_notes"))
    rec["due_date"] = reread
    _append_note(rec, f"{DUE_DATE_SWAP_NOTE_PREFIX}: {current} → {reread}")
    _settle_due_date_dependents(rec)
    return True


def _finish_vision_records(pdf_path, recs: list, doc_text=None) -> None:
    """Conferencias dedicadas de uma leitura visual, nesta ordem: codigos perdidos (arrecadacao e
    bancario, que trazem a data do proprio codigo) e so depois dia x mes no que sobrar.

    A releitura dos boletos e UMA chamada por documento, e so quando alguem precisa dela."""
    read_slips = cache(lambda: _try_bank_slips_vision(pdf_path))
    _recover_arrecadacao_barcode(pdf_path, recs)
    _recover_bank_barcodes(recs, read_slips)
    _verify_ambiguous_due_date(pdf_path, recs, doc_text, read_slips)


# --- Extrair os documentos de um PDF (1+ pagáveis) ---
_TIER2_AMOUNT = "valor"
_TIER2_DUE_DATE = "vencimento"

# Notas da coluna "Observações" de /consulta.
UNANCHORED_WARNING_NOTE = ("Valor não está impresso no texto do PDF e não foi confirmado pelo "
                           "código de barras nem pela leitura visual: confira o papel antes de pagar")
UNANCHORED_REPLACED_NOTE = ("Texto do PDF não trazia o valor lido; dados obtidos pela leitura "
                            "visual do documento: confira o papel")


def amount_printed_in_text(amount, text) -> bool:
    """O valor está IMPRESSO no texto, em alguma grafia usual?

    Aceita milhar com ponto, vírgula, espaço ou nada; decimal com vírgula ou ponto; valor cheio
    sem centavos só depois de "R$"; e o texto invertido (página espelhada)."""
    value = _to_decimal(amount)
    if value is None or not text:
        return False
    whole, dec = f"{abs(value):.2f}".split(".")
    body = r"[.,\s]*".join(whole)
    patterns = [rf"(?<![\d.,]){body}\s*[.,]\s*{dec[0]}\s*{dec[1]}"]
    if dec == "00":
        patterns.append(rf"R\$\s*{body}(?!\d)")
    both = f"{text}\n{str(text)[::-1]}"
    return any(re.search(p, both) for p in patterns)


def _barcode_confirms_amount(code, amount) -> bool:
    """O valor embutido num codigo de pagamento de DV integro e o `amount`?"""
    value = _to_decimal(amount)
    if not code or value is None:
        return False
    if arrecadacao_44(code) is not None:
        embedded = amount_from_arrecadacao(code)        # None se o DV geral refuta
    elif barcode_dv_refuted(code):
        return False
    else:
        embedded = amount_from_barcode(code)
    return embedded is not None and abs(embedded - value) <= 0.01


def _text_read_incomplete(rec: dict, doc_text=None) -> "str | None":
    """O que a leitura de TEXTO deixou de trazer, e que so o Vision pode ler? None = nada.

    - valor ausente depois de texto + codigo de barras (tier 2 original);
    - vencimento PRESUMIDO numa guia de ARRECADACAO: sem fator no codigo, a data nao tem
      outra fonte alem do papel. Boleto bancario fica de fora — o fator ja deu a data.

    🔴 A marca `DUE_DATE_ABSENT_NOTE` SOZINHA nao basta: ela sobrevive quando o proprio texto
    corrige a data depois (`apply_text_due_date` / `apply_arrecadacao_deadline` nao a retiram).
    Numa GNRE digital cujo modelo nao devolveu `due_date`, a data-limite sai do regex e esta
    certa — sem esta checagem, um Vision pago era chamado e o registro bom, trocado. Por isso
    exige-se tambem que o TEXTO nao tenha data deterministica nenhuma.

    Guia de TRIBUTO sem codigo nenhum entra na mesma regra (FGTS Digital, conta 2034): a guia e uma
    IMAGEM na pagina 1 e o texto das demais paginas e o relatorio de detalhe, sem vencimento nem
    favorecido. Sem barcode nao ha fator nem codigo de arrecadacao que de a data — so o papel.
"""
    if not rec.get("amount"):
        return _TIER2_AMOUNT
    barcode = rec.get("barcode")
    tax_guide_without_code = rec.get("document_type") == "tributo" and not barcode
    if ((arrecadacao_44(barcode) is not None or tax_guide_without_code)
            and DUE_DATE_ABSENT_NOTE in (rec.get("processing_notes") or "")
            and extract_due_date_from_text(doc_text) is None
            and extract_payment_deadline_from_text(doc_text) is None):
        return _TIER2_DUE_DATE
    return None


def _amount_unanchored(rec: dict, doc_text) -> bool:
    """O modelo devolveu um valor que nao esta impresso no texto e que o codigo nao confirma?

    Entao ele nao foi lido dali. E a rede do texto PARCIALMENTE cifrado (rotulos legiveis, campos
    em fonte sem ToUnicode), que o detector de pagina nao ve. Medido: 9 de 1.548 contas de texto."""
    amount = rec.get("amount")
    return bool(amount and doc_text
                and not amount_printed_in_text(amount, doc_text)
                and not _barcode_confirms_amount(rec.get("barcode"), amount))


def _vision_recovers(motivo: str, vrecs: list) -> bool:
    """A leitura Vision trouxe o que faltava? Criterio POR MOTIVO — o do valor e o de
    sempre (algum registro com valor); o do vencimento exige data LIDA, nao o mesmo
    default presumido, senao trocariamos um registro por outro igualmente sem data."""
    if motivo == _TIER2_AMOUNT:
        return any(v.get("amount") for v in vrecs)
    return any(v.get("due_date") and v.get("amount")
               and DUE_DATE_ABSENT_NOTE not in (v.get("processing_notes") or "")
               for v in vrecs)


def _adopt_arrecadacao_barcode(vrec: dict, candidate) -> bool:
    """Devolve ao registro Vision um codigo de arrecadacao lido por OUTRA via confiavel.

    A leitura Vision completa tende a CONVERTER a linha de 48 para 44 e embaralhar blocos
    (conta 1863: DV geral refutado, codigo descartado), enquanto `_try_barcode_vision`
    transcreve a linha de 48 como impressa. Perder o codigo tira a chave de dedup.

    So adota quando os tres fecham: o registro Vision ficou SEM codigo, o candidato e
    arrecadacao com DV geral nao refutado, e o VALOR embutido nele bate com o valor que o
    Vision leu (mesmo documento — 11 digitos conferidos contra uma leitura independente).
    Retira a marca de descarte, que deixou de descrever o registro."""
    if vrec.get("barcode") or arrecadacao_44(candidate) is None:
        return False
    if arrecadacao_dv_refuted(candidate):
        return False
    bc_amount = amount_from_arrecadacao(candidate)
    try:
        v_amount = float(vrec.get("amount"))
    except (TypeError, ValueError):
        return False
    if bc_amount is None or abs(v_amount - bc_amount) > 0.01:
        return False
    vrec["barcode"] = normalize_barcode_allow_misread(candidate)
    _drop_barcode_discard_note(vrec)
    apply_damsp_due_date(vrec)
    return True


def _drop_notes_starting(rec: dict, prefix: str) -> None:
    restantes = [s for s in (rec.get("processing_notes") or "").split(" | ")
                 if s and not s.startswith(prefix)]
    rec["processing_notes"] = " | ".join(restantes) or None


def _drop_barcode_discard_note(rec: dict) -> None:
    """Retira a marca de descarte quando o registro volta a ter um codigo confiavel."""
    _drop_notes_starting(rec, BARCODE_DISCARDED_NOTE_PREFIX)


def _is_trusted_payment_code(code) -> bool:
    """Codigo de pagamento que vale preservar: boleto, ou arrecadacao com DV geral nao refutado.

    🔴 `is_boleto_barcode` nao reconhece a arrecadacao de 44 digitos (so a de 48), que e a forma
    que o Vision costuma devolver."""
    return bool(is_boleto_barcode(code)) or (
        arrecadacao_44(code) is not None and not arrecadacao_dv_refuted(code))


def _adopt_text_barcode(vrec: dict, doc_text, model_item: "dict | None" = None) -> None:
    """Codigo IMPRESSO no texto no registro unico que o Vision leu do mesmo documento.

    No caminho de texto os digitos do texto sao deterministicos e vencem a leitura do modelo;
    quando o registro inteiro passa a vir do Vision (leitura de texto falha ou sem valor), essa
    evidencia se perdia — e o codigo e a 1a impressao da dedup e a fonte do vencimento.

    So adota com DUAS leituras independentes de acordo: DV do codigo nao refutado E valor do
    codigo igual ao que o Vision leu. Divergencia nao altera nada e vai para a observacao.

    Com o codigo do registro igual ao do texto (adotado agora ou ja lido pelo Vision), o
    vencimento passa por `_apply_text_due_to_vision`. `model_item` e o item cru do modelo."""
    text = doc_text or ""
    code = normalize_barcode(extract_linha_digitavel(text))   # estrito: DV refutado sai
    value = amount_from_barcode(code)
    if value is None:
        code = normalize_barcode_allow_misread(_text_arrecadacao_barcode(text))
        value = amount_from_arrecadacao(code)                 # None se o DV geral refuta
    if value is None:
        return
    read = _to_decimal(vrec.get("amount"))
    if read is None or abs(read - value) > 0.01:
        shown = "nenhum" if read is None else f"R$ {read:.2f}"
        _append_note_once(vrec, f"Valor lido pelo Vision ({shown}) DIVERGE do código de barras "
                                f"impresso no texto (R$ {value:.2f}): conferir")
        return
    own = vrec.get("barcode")
    if own != code and _is_trusted_payment_code(own) and (
            (arrecadacao_44(own) or own) != (arrecadacao_44(code) or code)):
        # Outro codigo, nao refutado, de mesmo valor: pode ser OUTRO boleto. Trocar juntaria o
        # codigo de um com o fornecedor e os numeros do outro.
        _append_note_once(vrec, "Código de barras lido pelo Vision difere do impresso no texto "
                                "(mesmo valor): conferir")
        return
    if own != code:
        _undo_discarded_barcode_due_date(vrec)
        if arrecadacao_44(code) is None:
            # So no boleto bancario: a arrecadacao nao tem fator, e nela a marca pode
            # acompanhar uma data-limite REAL.
            _clear_presumed_due_date(vrec)
        vrec["barcode"] = code
        _drop_barcode_discard_note(vrec)
        apply_boleto_barcode_override(vrec)
        apply_barcode_due_date(vrec)
    _apply_text_due_to_vision(vrec, text, model_item or {})
    _settle_due_date_dependents(vrec)


# Segmentos de arrecadacao (2a posicao do codigo) de CONCESSIONARIA: saneamento, energia/gas e
# telecom. Neles o "Vencimento" impresso e o vencimento da conta, nao o de um tributo.
_UTILITY_SEGMENTS = frozenset("234")
_AMBIGUOUS_PRINTED_DUE_NOTE = ("Vencimento impresso no texto não aplicado (mais de uma data ou "
                               "anterior ao fator confirmado): conferir")


def _is_guide_due(vrec: dict) -> bool:
    """O "Vencimento" impresso neste registro e o de um TRIBUTO (e nao o prazo de pagar)?"""
    if is_tax_guide(vrec.get("document_type")):
        return True
    code = arrecadacao_44(vrec.get("barcode"))
    return code is not None and code[1] not in _UTILITY_SEGMENTS


def _printed_due_is_safe(vrec: dict, text: str) -> bool:
    """A data sob "Vencimento" pode sobrepor a leitura visual?

    Nao quando ha datas DIFERENTES sob o rotulo ("Proximo Vencimento"), nem quando ela e
    anterior ao fator do codigo e o Vision leu exatamente o fator (duas fontes de acordo)."""
    if len(set(_TEXT_DUE_RE.findall(text))) > 1:
        return False
    printed = extract_due_date_from_text(text)
    factor = authoritative_barcode_due_date(
        vrec.get("barcode"), vrec.get("amount"),
        vrec.get("issue_date") or vrec.get("extracted_at"),
        issue_date=vrec.get("issue_date"))
    confirmed = factor is not None and str(vrec.get("due_date") or "")[:10] == factor
    return not (printed and confirmed and printed < factor)


def _apply_text_due_to_vision(vrec: dict, text: str, model_item: dict) -> None:
    """Datas impressas no registro do Vision cujo codigo E o impresso no texto.

    Boleto bancario e concessionaria: a data de "Vencimento" impressa vence, quando nao e
    ambigua (`_printed_due_is_safe`).

    🔴 GUIA DE TRIBUTO: "Vencimento" e o vencimento do tributo. So entra quando o registro
    nao tem data lida (presumida); senao faria a guia nascer vencida por cima da data-limite
    que o modelo leu. A data-limite do texto vence a do modelo."""
    guide = _is_guide_due(vrec)
    # Data ilegivel do modelo ("N/A") vale o mesmo que data presumida: nao ha data lida.
    unread = (DUE_DATE_ABSENT_NOTE in (vrec.get("processing_notes") or "")
              or _iso_date(vrec.get("due_date")) is None)
    deadline = extract_payment_deadline_from_text(text)
    wants_label = not guide or unread
    safe = _printed_due_is_safe(vrec, text)
    read = None if unread else str(vrec.get("due_date"))[:10]
    if wants_label and safe:
        apply_text_due_date(vrec, text)
    else:
        if wants_label and extract_due_date_from_text(text):
            _append_note_once(vrec, _AMBIGUOUS_PRINTED_DUE_NOTE)
        apply_arrecadacao_deadline(vrec, deadline)
    if deadline is None:
        _apply_model_deadline(vrec, text, model_item)
    # TROCA NUNCA SILENCIOSA: o rotulo tambem casa frase de instrucao ("apos o vencimento ...
    # ate 05/12") e, em guia sem data lida, traz o vencimento do tributo.
    printed = extract_due_date_from_text(text)
    if printed and vrec.get("due_date") == printed and printed != read:
        # Prefixo canonico: se a gravacao redecidir a data, esta nota sai junto.
        _append_note_once(vrec, f"Vencimento gravado {printed} pelo texto impresso, no lugar da "
                                f"leitura visual ({read or 'sem data'}): confira o papel")


def _apply_model_deadline(vrec: dict, text: str, model_item: dict) -> None:
    """Data-limite do modelo, que o builder nao aplica quando o registro chega sem codigo.

    🔴 So com CONTRAPROVA: o vencimento valido que o modelo leu ou, na falta, o impresso
    no texto. Sem referencia nenhuma a data nao entra."""
    model_deadline = _iso_date(model_item.get("payment_deadline"))
    if model_deadline is None or arrecadacao_44(vrec.get("barcode")) is None:
        return
    reference = (_iso_date(model_item.get("due_date"))
                 or extract_due_date_from_text(text))
    if reference is None:
        if vrec.get("due_date") != model_deadline:
            _append_note_once(vrec, f"Data-limite da guia não aplicada ({model_deadline}): sem "
                                    f"vencimento lido para conferir")
        return
    if (vrec.get("due_date") == model_deadline
            and arrecadacao_deadline_refuted(model_deadline, reference)):
        vrec["due_date"] = reference     # o builder a aceitou sem ter com o que comparar
    apply_arrecadacao_deadline(vrec, model_deadline, doc_due_date=reference)


def _first_payload_item(raw) -> dict:
    """Primeiro documento cru da resposta do modelo; {} quando nao ha."""
    try:
        items = _json_records(_parse_json_payload(raw))
    except json.JSONDecodeError:
        return {}
    return items[0] if items else {}


def _undo_discarded_barcode_due_date(rec: dict) -> None:
    """Desfaz o que o codigo DESCARTADO decidiu sobre o vencimento.

    O builder usa o codigo antes de descarta-lo (valor e fator costumam estar certos). Quando um
    codigo conferido toma o lugar dele, o fator ruim nao pode seguir valendo como "data lida no
    documento": volta o que o modelo leu (ou nada) e as notas que citavam o fator saem."""
    notes = rec.get("processing_notes")
    if not barcode_was_discarded(notes):
        return
    due = rec.get("due_date")
    if strip_due_date_notes(notes, keep_corrected_to=due) != strip_due_date_notes(notes):
        rec["due_date"] = due_date_corrected_from(notes, due)
    rec["processing_notes"] = strip_due_date_notes(notes)


def _clear_presumed_due_date(rec: dict) -> bool:
    """Data PRESUMIDA (hoje) nao e data lida: sai antes de o fator decidir.

    Mantida, ela passava por "lida no documento" e vencia o fator de um boleto atrasado como se
    fosse prorrogacao. Sem outra fonte, `_settle_due_date_dependents` a recoloca, marcada.
    True = havia data presumida e ela saiu."""
    if DUE_DATE_ABSENT_NOTE not in (rec.get("processing_notes") or ""):
        return False
    rec["due_date"] = None
    _drop_absent_due_date_note(rec)
    return True


def _settle_due_date_dependents(rec: dict) -> None:
    """Depois de o vencimento mudar: garante uma data e refaz o numero SINTETICO, que a embute."""
    extra = []
    ensure_due_date(rec, extra)
    for note in extra:
        _append_note_once(rec, note)
    if SYNTHETIC_INVOICE_NOTE in (rec.get("processing_notes") or ""):
        rec["invoice_number"] = fallback_invoice_number(
            rec.get("document_type"), rec.get("due_date"), rec.get("amount"),
            rec.get("payment_method"))


def _recover_arrecadacao_barcode(pdf_path, recs: list) -> bool:
    """Releitura DEDICADA da linha de arrecadacao quando o Vision descartou o codigo.

    Estreita de proposito: so com UM registro (com N, nao ha como saber de qual guia e a
    linha relida) e so quando o descarte foi de ARRECADACAO, por DV ou por tamanho.
    A linha de 48 traz DV por bloco + DV geral, e a adocao ainda exige o valor embutido ==
    valor lido. O boleto BANCARIO tem releitura propria (`_recover_bank_barcodes`), que so
    adota a linha de 47 impressa, nunca a forma de 44.
    Falha da releitura nunca derruba o registro: `_try_barcode_vision` devolve None."""
    notes = (recs[0].get("processing_notes") or "") if len(recs) == 1 else ""
    if not any(reason in notes for reason in
               (ARRECADACAO_DV_DISCARD_REASON, ARRECADACAO_LENGTH_DISCARD_REASON)):
        return False
    ld = _try_barcode_vision(pdf_path)
    if ld and _adopt_arrecadacao_barcode(recs[0], ld):
        log.info("  → código de arrecadação recuperado pela releitura dedicada")
        return True
    log.info("  → releitura da linha de arrecadação não confirmou o código — segue sem barcode")
    return False


def _adopt_bank_barcode(vrec: dict, candidate) -> None:
    """Codigo bancario ja lido por outra via, no registro Vision que ficou SEM codigo.

    So com DV integro e valor embutido == valor que o Vision leu. E a 1a impressao da dedup e a
    fonte do vencimento."""
    if (vrec.get("barcode") or not candidate or arrecadacao_44(candidate) is not None
            or not _barcode_confirms_amount(candidate, vrec.get("amount"))):
        return
    _undo_discarded_barcode_due_date(vrec)
    _clear_presumed_due_date(vrec)
    vrec["barcode"] = candidate
    _drop_barcode_discard_note(vrec)
    _drop_notes_starting(vrec, BANK_LENGTH_NOTE_PREFIX)
    apply_boleto_barcode_override(vrec)
    apply_barcode_due_date(vrec)
    _settle_due_date_dependents(vrec)


def _may_be_held_as_fake_guide(rec: dict) -> bool:
    """O leitor retem, ou pode reter pelo ASSUNTO, este registro como guia federal falsa?

    `tributo` conta como federal aqui: e o tipo que o assunto ainda pode reclassificar."""
    doc_type = str(rec.get("document_type") or "").strip().lower()
    probe = "darf" if doc_type == "tributo" else doc_type
    return is_bank_slip_on_federal_guide(probe, rec.get("barcode"))


def _vision_reading_anchored(vrecs: list, code, doc_text) -> bool:
    """A leitura visual pode substituir o registro de texto cujo codigo e `code`?

    🔴 Valor zero nunca ancora: "Desconto 0,00" esta impresso em quase todo boleto.
    🔴 Codigo bancario de DV integro manda no valor: sem nenhum registro que o confirme, um numero
    qualquer impresso no texto (uma deducao) substituiria a conta e levaria o codigo junto."""
    if not vrecs or any((_to_decimal(v.get("amount")) or 0) <= 0 for v in vrecs):
        return False
    code_is_sound = (arrecadacao_44(code) is None and not barcode_dv_refuted(code)
                     and amount_from_barcode(code) is not None)
    if code_is_sound and not any(_barcode_confirms_amount(code, v.get("amount")) for v in vrecs):
        return False
    return all(
        amount_printed_in_text(v.get("amount"), doc_text)
        or _barcode_confirms_amount(v.get("barcode"), v.get("amount"))
        or _barcode_confirms_amount(code, v.get("amount"))
        for v in vrecs)


def _restore_printed_due_date(vrec: dict, text_code, doc_text, model_item: dict) -> None:
    """Vencimento IMPRESSO no substituto visual que o modelo devolveu sem data.

    Sem isto entrava o fator (ou a data presumida) no lugar de um vencimento prorrogado que o
    texto imprime. So a data sob o rotulo "Vencimento": a do modelo de texto e suspeita aqui.
    Nao decide com data lida pelo Vision, codigo de outro titulo, guia (o rotulo e o vencimento
    do tributo) nem datas diferentes sob o rotulo. O fator continua arbitrando."""
    if _iso_date(model_item.get("due_date")) is not None:
        return
    if vrec.get("barcode") != text_code or _is_guide_due(vrec):
        return
    text = doc_text or ""
    printed = extract_due_date_from_text(text)
    if printed is None or len(set(_TEXT_DUE_RE.findall(text))) > 1:
        return
    _clear_presumed_due_date(vrec)
    vrec["processing_notes"] = strip_due_date_notes(vrec.get("processing_notes"))
    vrec["due_date"] = printed
    apply_barcode_due_date(vrec)
    if vrec["due_date"] == printed and (strip_due_date_notes(vrec.get("processing_notes"))
                                        == vrec.get("processing_notes")):
        _append_note_once(vrec, f"Vencimento gravado {printed} pelo texto impresso: a leitura "
                                f"visual não trouxe a data")
    _settle_due_date_dependents(vrec)


def _resolve_unanchored_amount(pdf_path, recs: list, doc_text) -> list:
    """2a leitura, visual, do registro de texto cujo valor nao esta no documento.

    A leitura visual so substitui o registro quando `_vision_reading_anchored` aceita. Duas
    leituras com o mesmo valor mantem o texto. Em qualquer outro desfecho o registro fica, com a
    ressalva visivel. Erro de API propaga: o e-mail e adiado em vez de gravar o registro suspeito.

    🔴 Guia federal com boleto de banco nem entra: o codigo e a prova que faz o leitor RETER o
    documento, e um registro visual sem codigo o faria nascer conta."""
    rec = recs[0]
    code = rec.get("barcode")
    if _may_be_held_as_fake_guide(rec):
        log.info("  → guia com boleto de banco — sem releitura do valor, a decisão é do leitor")
        _append_note_once(rec, UNANCHORED_WARNING_NOTE)
        return recs
    log.info(f"  → valor {rec.get('amount')} não está impresso no texto nem confere com o "
             f"código de barras — conferindo pelo Vision")
    try:
        vraw, vsrc = extract_with_vision(pdf_path)
        vrecs = build_records(pdf_path, vraw, vsrc)     # sem doc_text: o texto e o suspeito
    except Exception as ve:
        if _is_api_unavailable(ve):
            raise
        log.warning(f"  → Vision para conferir o valor falhou ({ve}) — mantendo o texto, com "
                    f"ressalva", exc_info=True)
        _append_note_once(rec, UNANCHORED_WARNING_NOTE)
        return recs
    if len(vrecs) == 1:
        read, seen = _to_decimal(rec.get("amount")), _to_decimal(vrecs[0].get("amount"))
        if read is not None and seen is not None and abs(read - seen) <= 0.01:
            log.info("  → leitura visual confirmou o valor do texto")
            return recs
        _adopt_bank_barcode(vrecs[0], code)
    if not _vision_reading_anchored(vrecs, code, doc_text):
        log.warning("  → leitura visual não ancorou o valor — mantendo o texto, com ressalva")
        _append_note_once(rec, UNANCHORED_WARNING_NOTE)
        return recs
    _finish_vision_records(pdf_path, vrecs)
    if len(vrecs) == 1:
        # O registro deixou de vir do texto, mas o que esta IMPRESSO nele continua vencendo.
        _restore_printed_due_date(vrecs[0], code, doc_text, _first_payload_item(vraw))
        apply_beneficiario_final(vrecs[0], doc_text)
        apply_boleto_document_number(vrecs[0], doc_text)
    for v in vrecs:
        _append_note_once(v, UNANCHORED_REPLACED_NOTE)
    return vrecs


def _tier2_vision(pdf_path, recs: list, doc_text) -> list:
    """Tier 2: o registro UNICO de texto ficou sem o que so o Vision le — devolve os registros
    a gravar (os do Vision se recuperaram o que faltava; senao os de texto, intactos).

    Erro de API propaga (circuit breaker); qualquer outra falha mantem a extracao de texto."""
    motivo = _text_read_incomplete(recs[0], doc_text)
    if not motivo:
        if _amount_unanchored(recs[0], doc_text):
            return _resolve_unanchored_amount(pdf_path, recs, doc_text)
        return recs
    log.info(f"  → {motivo} ausente após texto/barcode — fallback Vision")
    try:
        vraw, vsrc = extract_with_vision(pdf_path)
        # `doc_text` aqui é o texto que JÁ foi extraído com sucesso: a data-limite impressa
        # continua determinística, mesmo trocando o registro inteiro pelo do Vision.
        vrecs = build_records(pdf_path, vraw, vsrc, doc_text=doc_text)
    except Exception as ve:
        if _is_api_unavailable(ve):
            raise
        log.warning(f"  → Vision para {motivo} falhou ({ve}) — mantendo extração de texto")
        return recs
    if not _vision_recovers(motivo, vrecs):
        log.warning(f"  → Vision não recuperou o {motivo} — mantendo extração de texto")
        return recs
    log.info(f"  → {motivo} recuperado via Vision ({len(vrecs)} registro(s))")
    if len(vrecs) == 1:
        _adopt_arrecadacao_barcode(vrecs[0], recs[0].get("barcode"))
        _adopt_text_barcode(vrecs[0], doc_text, _first_payload_item(vraw))
        _finish_vision_records(pdf_path, vrecs, doc_text)
        # O registro deixou de vir do texto, mas a regra do credor real continua valendo.
        apply_beneficiario_final(vrecs[0], doc_text)
    else:
        _finish_vision_records(pdf_path, vrecs)
    return vrecs


def _extract_records(pdf_path, force_vision=False) -> list:
    """Registros de um PDF — 1 por pagável. Nunca levanta: falha vira registro."""
    log.info(f"Processando: {pdf_path.name}")
    # Texto do pdfplumber, preservado mesmo quando o caminho vira Vision: dele sai a
    # data-limite DETERMINISTICA da guia de arrecadacao, que o resultado do modelo nao
    # substitui. Fica None quando nunca houve texto (PDF escaneado / force_vision).
    doc_text = None
    try:
        if force_vision or is_scanned_pdf(pdf_path):
            log.info("  → Claude Vision")
            raw, src = extract_with_vision(pdf_path)
        else:
            log.info("  → pdfplumber")
            raw, src = extract_with_pdfplumber(pdf_path)
            doc_text = raw
            if content_text_len(raw) < MIN_CONTENT_TEXT_CHARS:
                log.warning(f"  → Texto curto ({content_text_len(raw)} chars de conteúdo, "
                            f"{len(raw)} no total) — fallback Vision")
                # Vision envia o PDF em base64 ao Claude (sem poppler/pdftoppm).
                raw, src = extract_with_vision(pdf_path)
            elif is_mirrored_text(raw):
                # Página espelhada (texto invertido): o volume de texto passa longe do
                # limiar acima, mas o conteúdo é ilegível e a LINHA DIGITÁVEL não sai por
                # regex. O Vision lê a página renderizada, que é visualmente correta.
                log.info("  → Texto espelhado (página invertida) — fallback Vision")
                raw, src = extract_with_vision(pdf_path)
        recs = build_records(pdf_path, raw, src, doc_text=doc_text)
        if src == "pdf_vision":
            _finish_vision_records(pdf_path, recs, doc_text)
        if len(recs) > 1:
            log.info(f"  → {len(recs)} pagáveis lidos do documento")
        # Tier 2: texto extraiu o documento mas sem valor, e o codigo de barras
        # nao resolveu (sem barcode bancario). Tenta Vision para ler o valor
        # visualmente. Erro de API propaga; outras falhas mantem o rec de texto.
        # So se aplica ao documento UNICO: com varios pagaveis, "o valor" nao e
        # um valor so e trocar a lista inteira pela leitura Vision perderia itens.
        #
        # Tier 2b (vencimento): guia de ARRECADACAO cujo texto nao trouxe data nenhuma. O
        # codigo de arrecadacao NAO tem fator de vencimento, entao o valor sai dele mas a
        # data so podia vir do papel — e o default "data da extracao" grava um vencimento
        # inventado (conta 1863). Rede para moldura de impressao que `content_text_len` nao
        # reconheca; o caso conhecido ja vai direto ao Vision.
        if len(recs) == 1 and src == "pdf_text":
            return _tier2_vision(pdf_path, recs, doc_text)
        return recs
    except Exception as e:
        # Erro de API (credito/auth/rate-limit) — falha dura, sem regex.
        if _is_api_unavailable(e):
            log.exception(f"  ✗ API Anthropic indisponível ({pdf_path.name}): {e}")
            return [_api_error_record(pdf_path, str(e))]
        log.exception(f"  ✗ {pdf_path.name}: {e}")
        return [_failure_record(pdf_path, str(e))]


# --- Extrair os documentos de uma IMAGEM (foto/scan de recibo) ---
def _extract_image(img_path) -> list:
    """Processa um anexo de imagem via Claude Vision → 1+ registros.

    Mesma classificação de falha do caminho de PDF: erro de API (crédito/auth/
    rate-limit) vira registro erro_api (circuit breaker); demais falhas viram
    registro de falha (o read_emails cai no fallback do corpo).
    """
    log.info(f"Processando imagem: {img_path.name}")
    try:
        raw, src = extract_with_vision(img_path)
        recs = build_records(img_path, raw, src)
        _finish_vision_records(img_path, recs)
        return recs
    except Exception as e:
        if _is_api_unavailable(e):
            log.exception(f"  ✗ API Anthropic indisponível ({img_path.name}): {e}")
            return [_api_error_record(img_path, str(e))]
        log.exception(f"  ✗ {img_path.name}: {e}")
        return [_failure_record(img_path, str(e))]


# --- Extrair os documentos de um .docx (Word) ---
def _extract_docx(docx_path) -> list:
    """Processa um anexo .docx → 1+ registros. NUNCA levanta (igual `_extract_image`).

    Camada 1 TEXTO  → só com pagável PROVADO; `extraction_source = 'docx_text'`
    Camada 2 IMAGEM → a MAIOR figura embutida vai ao Vision; `docx_vision`
    Camada 3 FALHA  → `_failure_record` com o motivo (o read_emails cai no corpo)

    🔴 POR QUE A CAMADA 1 EXIGE PAGÁVEL PROVADO — e o PDF não exige.
    Um .docx não é documento financeiro por natureza: é carta, contrato, proposta, currículo.
    Mandar o texto de qualquer Word ao Claude gastaria dinheiro em prosa e criaria conta espúria
    a partir dela. O PDF pode ser permissivo porque quase todo PDF que chega aqui É cobrança; o
    .docx não tem essa propriedade. A prova exigida é a mesma de `_payable_pages` —
    `_page_has_payable`: linha digitável de 47, arrecadação de 48 ou PIX Copia-e-Cola, todos com
    DV validado. Afrouxar depois, com evidência de demanda, é fácil; o inverso não tem volta.

    A camada 2, ao contrário, aceita o que `build_records` produzir: as regras de não-pagável já
    existem a jusante (Passo 2 de `extract_and_store_accounts`, `skipped_nonpayable`).
    """
    log.info(f"Processando .docx: {docx_path.name}")
    try:
        texto = docx_text(docx_path)
        if texto and _page_has_payable(texto):
            log.info("  → texto do .docx traz instrumento de pagamento")
            return build_records(docx_path, texto, "docx_text")

        # Camada 2: o documento é um print do boleto colado no Word.
        with tempfile.TemporaryDirectory() as td:
            imagem = docx_largest_image(docx_path, td)
            if imagem is None:
                motivo = ("DOCX sem instrumento de pagamento no texto e sem imagem embutida"
                          if texto else "DOCX sem texto legível e sem imagem embutida")
                log.warning(f"  ✗ {docx_path.name}: {motivo}")
                return [_failure_record(docx_path, motivo)]
            log.info("  → Claude Vision sobre a imagem embutida no .docx")
            raw, _src = extract_with_vision(imagem)
            # `build_records` recebe o DOCX (não o temporário): é o .docx que vira
            # `source_file`. `doc_text` é o texto do próprio Word — não provou pagável (por
            # isso a camada 2), mas pode trazer a data-limite impressa da guia, que é
            # determinística e vence o campo do modelo. Fica DENTRO do bloco porque a
            # releitura da linha de arrecadação precisa do temporário ainda existindo.
            recs = build_records(docx_path, raw, "docx_vision", doc_text=texto)
            _finish_vision_records(imagem, recs, texto)
            return recs
    except Exception as e:
        if _is_api_unavailable(e):
            log.exception(f"  ✗ API Anthropic indisponível ({docx_path.name}): {e}")
            return [_api_error_record(docx_path, str(e))]
        log.exception(f"  ✗ {docx_path.name}: {e}")
        return [_failure_record(docx_path, str(e))]


# --- Núcleo reutilizável (CLI + in-process) ---
def extract_to_csv(input_path, output_dir, *, batch=False, force_vision=False, pdf_passwords=None):
    """Extrai PDF(s) e grava o CSV de registros. Retorna o Path do CSV gerado
    (registros válidos / erro_api) ou None quando nada foi extraído (só falhas).

    É o núcleo reutilizável tanto por main() (CLI) quanto pelo pipeline in-process
    (read_emails.run_extraction). Chamar esta função diretamente — em vez de gerar
    `python extract_pdf.py` num subprocesso — torna a extração imune a falhas de
    criação de processo do Windows (0xC0000142 / STATUS_DLL_INIT_FAILED), que
    derrubavam 100% das extrações quando o spawn partia do processo do Flask.
    """
    inp = Path(input_path)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    if batch or inp.is_dir():
        # Lote/diretório: PDFs + imagens suportadas (jpg/png/...).
        files = sorted(p for p in inp.glob("*")
                       if p.suffix.lower() == ".pdf" or _is_image_file(p) or is_docx(p))
    else:
        files = [inp]
    if not files:
        raise FileNotFoundError(f"Nenhum arquivo (PDF/imagem) em {inp}")

    log.info(f"Total: {len(files)} arquivo(s)")
    records, errors = [], []

    api_down = False
    for src_file in files:
        # process_pdf devolve uma LISTA (carnê → 1 registro por boleto; imagem/demais → 1).
        for rec in process_pdf(src_file, force_vision=force_vision, pdf_passwords=pdf_passwords):
            (errors if rec.get("extraction_source") == "falha" else records).append(rec)
            # Circuit breaker: API indisponivel interrompe o lote com seguranca —
            # evita gastar chamadas e gravar registros incompletos para os demais PDFs.
            if rec.get("extraction_source") == "erro_api":
                log.error("API Anthropic indisponível — lote interrompido com segurança. "
                          "Recarregue os créditos e rode novamente.")
                api_down = True
                break
        if api_down:
            break

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = None
    if records:
        df = pd.DataFrame(records, columns=CSV_COLUMNS)
        csv_path = out / f"{ts}_extracted.csv"
        df.to_csv(csv_path, index=False, encoding="utf-8-sig", sep=";")
        log.info(f"✓ {csv_path} ({len(records)} registros)")
    if errors:
        epath = out / f"{ts}_errors.log"
        epath.write_text("\n".join(f"{e['source_file']} | {e['processing_notes']}"
                                   for e in errors), encoding="utf-8")
        log.warning(f"⚠ {epath} ({len(errors)} erros)")

    return csv_path


# --- CLI ---
def main():
    parser = argparse.ArgumentParser(description="Extrai PDFs financeiros → CSV")
    parser.add_argument("--input",  required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--batch",  action="store_true")
    parser.add_argument("--force-vision", action="store_true")
    args = parser.parse_args()

    try:
        extract_to_csv(args.input, args.output,
                       batch=args.batch, force_vision=args.force_vision)
    except FileNotFoundError as e:
        log.exception(str(e)); sys.exit(1)

if __name__ == "__main__":
    main()

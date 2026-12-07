"""
read_emails.py — Leitura de e-mails financeiros via IMAP + controle Supabase
Projeto: pagamentos | Skill: email-reader | v2.0.0

Deduplicação: tabela email_control no Supabase (message_id UNIQUE).
Nunca reprocessa um e-mail já registrado, independente de onde o script rodar.
"""

import os, sys, re, time, socket, imaplib, email, argparse, logging, csv, json, tempfile, faulthandler, unicodedata, ipaddress, hashlib
import urllib.request, urllib.error, urllib.parse, http.cookiejar, http.client
from difflib import SequenceMatcher
from html import unescape as html_unescape
from email.header import decode_header
from email.utils import parseaddr, parsedate_to_datetime
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parents[3] / ".env")

# ---------------------------------------------------------------------------
# Faulthandler — captura crashes nativos (segfault, stack overflow, etc.)
# Grava stack trace em arquivo antes do processo morrer.
#
# SÓ quando executado como script (o Agendador): segue no topo do módulo para cobrir
# crash nativo já nos imports pesados (pdfplumber, pypdf). Importado (Flask, pytest,
# scripts de manutenção), o arquivo era criado e NUNCA removido — a limpeza vive no
# main() — e a pasta acumulou 1.906 crash_*.log vazios que escondem o crash real.
# ---------------------------------------------------------------------------
_CRASH_LOG: Path | None = None
_crash_file = None
if __name__ == "__main__":
    _CRASH_LOG_DIR = Path(__file__).parents[3] / "logs" / "scheduler"
    _CRASH_LOG_DIR.mkdir(parents=True, exist_ok=True)
    _CRASH_LOG = _CRASH_LOG_DIR / f"crash_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    _crash_file = open(_CRASH_LOG, "w", encoding="utf-8")
    _crash_file.write(f"faulthandler ativado em {datetime.now().isoformat()}\n")
    _crash_file.flush()
    faulthandler.enable(file=_crash_file, all_threads=True)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger("email-reader")


# Falha de API na extracao (creditos/auth/rate-limit). Interrompe o run com
# seguranca: o e-mail NAO e marcado como processado, sendo reprocessado quando
# a API voltar. Evita gravar dados incompletos (fornecedor vazio, valor errado).
class ApiUnavailableError(RuntimeError):
    """API Anthropic indisponivel durante a extracao — para o pipeline."""


# error_type do log de falha de API (email_processing_errors). Fonte única: gravado uma
# vez por e-mail e LIMPO quando o e-mail conclui (ver has_error / delete_errors).
API_ERROR_TYPE = "erro_api"

# Exit code do CLI quando a API ficou indisponível no run. Distinto de 1 (falha de IMAP /
# crash) para o Agendador e o Event Log dizerem a causa: com exit 0, a falta de crédito de
# 2026-09-29 deixou 7 h de e-mails parados com a tarefa marcada como sucesso.
EXIT_API_UNAVAILABLE = 3

# ---------------------------------------------------------------------------
# Isolamento de e-mail "venenoso" (incidente de 18 a 21/11/2026)
# ---------------------------------------------------------------------------
# Um e-mail cuja extração falha SEMPRE com erro "de indisponibilidade" voltava a cada run,
# era o primeiro na ordem de UID e religava o circuit breaker: a fila de financeiros ficou
# parada por dois dias e 14 e-mails saíram da janela sem nunca serem registrados.
#
# Teto de e-mails ISOLADOS por run (API saudável, só aquele e-mail falhou). Acima disso o
# breaker abre: vários e-mails falhando no mesmo run, com a sonda passando, é mais provável
# API instável do que vários venenosos — e cada tentativa pode custar um timeout inteiro.
MAX_ISOLATED_PER_RUN = 3
# Falhas ISOLADAS (cada uma confirmada por sonda saudável) antes de o e-mail ser processado
# em modo tolerante. 6 runs de 5 min ≈ 30 min: longe de um soluço, perto o bastante para o
# boleto do mesmo e-mail não ficar esperando. Falha durante parada real NÃO conta.
POISON_ISOLATED_FAILURES = 6
# Chave do contador no raw_payload da linha erro_api do e-mail.
ISOLATED_FAILURES_KEY = "isolated_failures"
# Piso da janela de leitura quando ela é AMPLIADA por pendência (dias). Pendência mais antiga
# que isto é descartada do cálculo — uma linha irrecuperável não pode prender a janela.
MAX_LOOKBACK_DAYS = 15
# Margem (dias) ao converter um instante em data do critério SINCE: o IMAP compara só a DATA
# do INTERNALDATE, no fuso do servidor.
SINCE_MARGIN_DAYS = 1
# Paginação da consulta de pendências de API ("Max rows" do Supabase = 1000). O teto de páginas
# existe para o caso patológico de o servidor ignorar o offset — laço infinito é pior que erro.
_PENDING_API_PAGE_SIZE = 1000
_PENDING_API_MAX_PAGES = 20
# Meses do IMAP (RFC 3501) por extenso: `strftime("%b")` depende do locale do processo.
_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _isolated_failures(raw_payload) -> int:
    """Contador de falhas isoladas guardado no `raw_payload` de uma linha erro_api (>= 0).

    O payload vem do banco e é DADO, não contrato: pode ser None, a linha crua do CSV (valores
    em texto) ou algo que ninguém previu. Qualquer coisa que não seja um inteiro vale 0.
    """
    if not isinstance(raw_payload, dict):
        return 0
    try:
        return max(0, int(raw_payload.get(ISOLATED_FAILURES_KEY) or 0))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Alerta ativo do leitor (skills/email-reader/scripts/reader_alert.py)
# ---------------------------------------------------------------------------
# Marcador FIXO no assunto do alerta. Vive AQUI, e não no módulo do alerta, porque é o leitor
# que precisa reconhecê-lo — inclusive num deploy parcial em que `reader_alert.py` não chegou.
# 🔴 Não pode conter keyword financeira ("pagamento", "fatura", "boleto"...): o alerta e as
# respostas a ele chegam à MESMA caixa que o leitor lê (o Reply-To do envio é o mailbox).
READER_ALERT_SUBJECT_MARKER = "[ALERTA-LEITOR]"
# Chave do carimbo "alerta enviado em" no raw_payload da linha erro_api (instante ISO, UTC).
ALERTED_AT_KEY = "alerted_at"


def _alerted_at(raw_payload) -> str | None:
    """Carimbo do último alerta guardado no `raw_payload` de uma linha erro_api, ou None.

    Mesma cautela de `_isolated_failures`: o payload é dado. Só texto não-vazio conta; quem
    consome ainda precisa interpretar a data (e tratar a ilegível como "nunca alertado").
    """
    if not isinstance(raw_payload, dict):
        return None
    value = raw_payload.get(ALERTED_AT_KEY)
    return value if isinstance(value, str) and value.strip() else None


# Console do Windows (cp1252) nao encoda os simbolos de log (✓/→/✗).
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ---------------------------------------------------------------------------
# Configurações
# ---------------------------------------------------------------------------
BASE_DIR       = Path(__file__).parents[3]
PDF_INBOX      = BASE_DIR / "data" / "pdfs_inbox"
CSV_OUTPUT     = BASE_DIR / "data" / "csv_output"
EXTRACT_SCRIPT = BASE_DIR / "skills" / "pdf-contas-pagar" / "scripts" / "extract_pdf.py"
EMAILS_LOG     = CSV_OUTPUT / "emails_log.csv"

# Content-Type por extensão do anexo (PDF ou imagem) para o upload no Storage.
_UPLOAD_CONTENT_TYPES = {
    ".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

# Header PostgREST reutilizado (evita literal duplicado — S1192).
_PREFER_MINIMAL = "return=minimal"

# Regex de tag HTML compilado UMA vez (reuso em _html_to_text e na extracao de
# texto de ancora de links — S1192 + performance).
_HTML_TAG_RE = re.compile(r"<[^>]+>")


# Modulo canonico de codigos FEBRABAN, resolvido na 1a necessidade. `False` = ja tentou e
# falhou (nao re-tenta a cada e-mail nem re-emite o aviso).
_FEBRABAN = None
# Aviso unico por processo quando a canonica de barcode nao esta disponivel.
_CANONICAL_BARCODE_WARNED = False

# Idem para o parser de chave de acesso fiscal (Onda 3). Mesmo mecanismo, MESMO motivo:
# `fiscal_key` e um arquivo NOVO, entao um deploy que copie so o read_emails.py o deixa para
# tras — e a degradacao (nenhum documento fiscal registrado) seria silenciosa sem o aviso.
_FISCAL_KEY = None
_FISCAL_KEY_WARNED = False

# Idem para o conteudo do CT-e (Onda 5). Mesmo mecanismo, mesmo motivo: `cte_content` tambem e
# arquivo NOVO, e sem o aviso o deploy parcial deixaria de gravar peso/rota/frete em silencio.
_CTE_CONTENT = None
_CTE_CONTENT_WARNED = False

# Idem para a leitura de .docx. Mesmo mecanismo, mesmo motivo: `docx_content` e arquivo NOVO, e
# sem o aviso um deploy parcial deixaria a regra LEBIANCO e o gancho fiscal cegos ao Word — o
# mesmo tipo de silencio que fez o boleto do e-mail 1516 sumir.
_DOCX_CONTENT = None
_DOCX_CONTENT_WARNED = False

# Idem para a regra ALURA (NF de produto + NF de servico do e-mail mensal). Mesmo mecanismo, mesmo
# motivo: `alura_fiscal` e arquivo NOVO — num deploy parcial a regra some e o e-mail volta a ser
# 'ignorado', e sem o aviso ninguem saberia por que.
_ALURA_FISCAL = None
_ALURA_FISCAL_WARNED = False

# Idem para o alerta ativo do leitor. Mesmo mecanismo, mesmo motivo: `reader_alert` e arquivo
# NOVO — num deploy parcial o leitor continua lendo, mas volta a nao avisar ninguem quando ha
# e-mail parado. Sem o aviso no log, a ausencia do alerta pareceria "nao houve nada a alertar".
_READER_ALERT = None
_READER_ALERT_WARNED = False


def _febraban():
    """Modulo `febraban` (codigo de barras / linha digitavel) — fonte UNICA das regras.

    Vive na pasta da skill de PDF mas NAO tem dependencia pesada: importa-lo custa ~7 ms,
    contra ~580 ms de `extract_pdf` (pandas + pdfplumber + PIL + pypdf) — que era o preco
    que o caminho do CORPO pagava so para normalizar digitos."""
    global _FEBRABAN  # noqa: PLW0603 — cache por processo
    if _FEBRABAN is None:
        try:
            if str(EXTRACT_SCRIPT.parent) not in sys.path:
                sys.path.insert(0, str(EXTRACT_SCRIPT.parent))
            import febraban
            _FEBRABAN = febraban
        except Exception:
            _FEBRABAN = False
    return _FEBRABAN or None


def _fiscal_key():
    """Modulo `fiscal_key` (chave de acesso SEFAZ), ou None AVISANDO UMA VEZ.

    Sem fallback local de proposito, ao contrario do `_body_barcode`: validar chave de acesso
    exige o DV, e um fallback "so pelo comprimento" registraria lixo como documento fiscal —
    medido no banco, 7 de 8 codigos de 44 digitos que nao sao boleto NAO sao chave. Melhor
    nao registrar nada e dizer isso no log."""
    global _FISCAL_KEY, _FISCAL_KEY_WARNED  # noqa: PLW0603 — cache/aviso por processo
    if _FISCAL_KEY is None:
        try:
            if str(EXTRACT_SCRIPT.parent) not in sys.path:
                sys.path.insert(0, str(EXTRACT_SCRIPT.parent))
            import fiscal_key
            _FISCAL_KEY = fiscal_key
        except Exception:
            _FISCAL_KEY = False
    if not _FISCAL_KEY and not _FISCAL_KEY_WARNED:
        _FISCAL_KEY_WARNED = True
        log.warning("  [FISCAL] modulo 'fiscal_key' indisponivel — documento fiscal NAO sera "
                    "registrado. Deploy parcial (falta fiscal_key.py)?")
    return _FISCAL_KEY or None


def _cte_content():
    """Modulo `cte_content` (conteudo do CT-e, Onda 5), ou None AVISANDO UMA VEZ.

    Sem fallback local, pelo mesmo motivo do `_fiscal_key`: o parser so e confiavel porque
    confere a soma extraida contra o SUB-TOTAL impresso na fatura. Um fallback "casa a linha e
    grava" perderia justamente o oraculo e produziria rateio incompleto — pior que nao gravar.
    """
    global _CTE_CONTENT, _CTE_CONTENT_WARNED  # noqa: PLW0603 — cache/aviso por processo
    if _CTE_CONTENT is None:
        try:
            if str(EXTRACT_SCRIPT.parent) not in sys.path:
                sys.path.insert(0, str(EXTRACT_SCRIPT.parent))
            import cte_content
            _CTE_CONTENT = cte_content
        except Exception:
            _CTE_CONTENT = False
    if not _CTE_CONTENT and not _CTE_CONTENT_WARNED:
        _CTE_CONTENT_WARNED = True
        log.warning("  [FISCAL] modulo 'cte_content' indisponivel — peso/rota/frete do CT-e NAO "
                    "serao gravados. Deploy parcial (falta cte_content.py)?")
    return _CTE_CONTENT or None


def _docx_content():
    """Modulo `docx_content` (leitura de .docx), ou None AVISANDO UMA VEZ.

    Sem fallback local: ler um ZIP+XML a mao aqui duplicaria as defesas contra zip bomb e path
    traversal que o modulo concentra — e uma segunda copia dessas guardas e exatamente o tipo de
    coisa que diverge e vira furo. Melhor nao ler o .docx e dizer isso no log."""
    global _DOCX_CONTENT, _DOCX_CONTENT_WARNED  # noqa: PLW0603 — cache/aviso por processo
    if _DOCX_CONTENT is None:
        try:
            if str(EXTRACT_SCRIPT.parent) not in sys.path:
                sys.path.insert(0, str(EXTRACT_SCRIPT.parent))
            import docx_content
            _DOCX_CONTENT = docx_content
        except Exception:
            _DOCX_CONTENT = False
    if not _DOCX_CONTENT and not _DOCX_CONTENT_WARNED:
        _DOCX_CONTENT_WARNED = True
        log.warning("  [DOCX] modulo 'docx_content' indisponivel — texto de anexo .docx NAO sera "
                    "lido (regra LEBIANCO e chave fiscal ficam cegas). Deploy parcial?")
    return _DOCX_CONTENT or None


def _alura_fiscal():
    """Modulo `alura_fiscal` (regra ALURA), ou None AVISANDO UMA VEZ.

    Sem fallback local: a regra so e segura porque cada valor e conferido contra uma 2a fonte do
    proprio documento (chave de acesso, CNPJ do prestador, numero da nota do e-mail). Uma copia
    "so casa e grava" criaria conta PAGA sem essas conferencias."""
    global _ALURA_FISCAL, _ALURA_FISCAL_WARNED  # noqa: PLW0603 — cache/aviso por processo
    if _ALURA_FISCAL is None:
        try:
            if str(EXTRACT_SCRIPT.parent) not in sys.path:
                sys.path.insert(0, str(EXTRACT_SCRIPT.parent))
            import alura_fiscal
            _ALURA_FISCAL = alura_fiscal
        except Exception:
            _ALURA_FISCAL = False
    if not _ALURA_FISCAL and not _ALURA_FISCAL_WARNED:
        _ALURA_FISCAL_WARNED = True
        log.warning("  [ALURA] modulo 'alura_fiscal' indisponivel — o e-mail mensal da Alura NAO "
                    "gerara contas. Deploy parcial (falta alura_fiscal.py ou fiscal_key.py)?")
    return _ALURA_FISCAL or None


def _reader_alert():
    """Modulo `reader_alert` (alerta ativo por e-mail), ou None AVISANDO UMA VEZ.

    Sem fallback local: o envio reusa a sessao SMTP da cobranca (TLS 1.2, CRLF, From no dominio
    de Return Path), e uma segunda copia dessas regras aqui e o que diverge e vira furo. Sem o
    modulo o leitor segue lendo — so nao avisa, e diz isso no log."""
    global _READER_ALERT, _READER_ALERT_WARNED  # noqa: PLW0603 — cache/aviso por processo
    if _READER_ALERT is None:
        try:
            own_dir = str(Path(__file__).resolve().parent)
            if own_dir not in sys.path:
                sys.path.insert(0, own_dir)
            import reader_alert
            _READER_ALERT = reader_alert
        except Exception:
            _READER_ALERT = False
    if not _READER_ALERT and not _READER_ALERT_WARNED:
        _READER_ALERT_WARNED = True
        log.warning("  [ALERTA] modulo 'reader_alert' indisponivel — e-mail parado NAO gera aviso "
                    "por e-mail. Deploy parcial (falta reader_alert.py)?")
    return _READER_ALERT or None


def _febraban_fn(name: str):
    """Funcao canonica `name`, ou None AVISANDO UMA VEZ — ponto unico de degradacao.

    Cobre os DOIS modos de indisponibilidade com o mesmo aviso: modulo ausente (deploy
    PARCIAL — copiar read_emails.py sem febraban.py) e modulo presente SEM a funcao (a
    canonica foi renomeada). Este segundo caso e o traicoeiro: o despacho e por NOME, e
    sem o aviso a validacao cairia em silencio, devolvendo um resultado plausivel."""
    fn = getattr(_febraban() or None, name, None)
    if fn is None:
        global _CANONICAL_BARCODE_WARNED  # noqa: PLW0603 — aviso unico por processo
        if not _CANONICAL_BARCODE_WARNED:
            _CANONICAL_BARCODE_WARNED = True
            log.warning(f"  [BARCODE] 'febraban.{name}' indisponivel — validacao degradada. "
                        "Deploy parcial (falta febraban.py) ou funcao renomeada?")
    return fn


def _normalize_body_barcode(raw: str | None) -> str | None:
    """Normaliza E VALIDA o barcode do corpo — a escolha SEGURA (ver
    `febraban.normalize_barcode`). Use quando os digitos vierem de captura FROUXA."""
    return _body_barcode(raw, "normalize_barcode")


def _normalize_body_barcode_allow_misread(raw: str | None) -> str | None:
    """Normaliza SEM julgar o DV — para digitos de captura ESTRUTURADA, em que um DV que
    nao fecha e leitura corrompida de um codigo REAL (ver
    `febraban.normalize_barcode_allow_misread`)."""
    return _body_barcode(raw, "normalize_barcode_allow_misread")


def _body_barcode(raw: str | None, canonical_fn: str) -> str | None:
    """Normaliza o barcode do CORPO pela funcao canonica (44/48 mantidos, 47 -> 44,
    outros comprimentos -> None). Antes o corpo usava um re.sub solto que aceitava
    qualquer sequencia de 44-48 digitos (ex.: 45/46), podendo gravar barcode invalido.

    O try cobre SO a OBTENCAO da funcao — a CHAMADA fica fora dele, para que um erro
    DENTRO da canonica suba como erro, em vez de virar 'barcode nao validado'. Sem a
    canonica, o fallback aplica so o comprimento + o invariante do '8': nao ha como
    validar o DV, e rejeitar por nao-saber perderia barcode legitimo (na duvida,
    preservar)."""
    if not raw:
        return None
    fn = _febraban_fn(canonical_fn)
    if fn is None:
        digits = re.sub(r"\D", "", raw)
        if not 44 <= len(digits) <= 48:
            return None
        return None if len(digits) == 48 and not digits.startswith("8") else digits
    return fn(raw)


def _extract_body_linha_digitavel(text: str | None) -> str | None:
    """Linha digitavel (47 digitos) achada no TEXTO do corpo SEM depender de rotulo.

    Fallback de _BODY_BARCODE_RE, que exige o rotulo ('linha digitavel'/'codigo de
    barras') a <=10 caracteres do numero. Em e-mail cujo corpo e uma TABELA HTML
    achatada, os rotulos vem TODOS no cabecalho e os valores depois, entao o rotulo
    fica longe do numero e nada era capturado (conta 693, MOVVI). Reusa o extrator
    DETERMINISTICO canonico do extract_pdf — fonte unica, mesma validacao dos 5
    campos FEBRABAN (5-5 / 5-6 / 5-6 / 1 / 14), o que torna o falso positivo
    improvavel mesmo sem rotulo. Import lazy + fallback defensivo, como
    _normalize_body_barcode."""
    if not text:
        return None
    fn = _febraban_fn("extract_linha_digitavel")
    # Chamada FORA de try: erro dentro da canonica deve subir, nao virar "nao achou".
    return fn(text) if fn else None


def _strip_due_date_notes(processing_notes: str | None,
                          keep_corrected_to: str | None = None) -> str | None:
    """Remove as notas de DECISAO de vencimento (canonica do febraban), preservando as demais.

    Sem a canonica, devolve o texto INTACTO: apagar nota por uma copia local do prefixo — que
    divergiria no primeiro ajuste de redacao — e pior que deixar uma nota a mais. A duplicidade
    e visivel; um apagamento errado, nao."""
    fn = _febraban_fn("strip_due_date_notes")
    return fn(processing_notes, keep_corrected_to=keep_corrected_to) if fn else processing_notes


def _barcode_was_discarded(processing_notes: str | None) -> bool:
    """O extrator descartou o codigo de barras deste registro? (Marca canonica do febraban.)

    Import lazy com fallback DEFENSIVO, como as demais pontes para a canonica: sem o modulo,
    espelha o prefixo — aqui a copia e aceitavel porque o custo de errar e assimetrico, e
    responder "nao descartou" quando descartou reabre a fusao de boletos irmaos na dedup."""
    fn = _febraban_fn("barcode_was_discarded")
    if fn:
        return fn(processing_notes)
    return "Código de barras descartado" in (processing_notes or "")


def _is_factor_echo(dup: dict, payload: dict) -> bool:
    """A 2a leitura do MESMO boleto so repete o fator 1 dia a frente da data impressa gravada?

    Barcode identico + data nova == fator + a frente da gravada por no maximo o desvio do emissor
    (`febraban.reissue_echoes_emitter_skew`). Sem a guarda a dedup regravava o vencimento como
    "reemissao", ate de conta paga. Politica na canonica; sem ela, cai no comportamento anterior.
    Falha ao derivar o fator => False (nunca derruba a gravacao)."""
    barcode = (payload.get("barcode") or "").strip()
    if not barcode or barcode != (dup.get("barcode") or "").strip():
        return False
    derive = _febraban_fn("authoritative_barcode_due_date")
    echoes = _febraban_fn("reissue_echoes_emitter_skew")
    if derive is None or echoes is None:
        return False
    try:
        factor = derive(barcode, payload.get("amount"),
                        payload.get("issue_date") or payload.get("extracted_at"),
                        issue_date=payload.get("issue_date"))
        return bool(echoes(dup.get("due_date"), payload.get("due_date"), factor))
    except Exception:
        log.exception("  [DEDUP] falha ao conferir eco do fator — tratado como reemissao")
        return False


def _apply_barcode_due_date(payload: dict) -> None:
    """Rede de seguranca UNIVERSAL do vencimento pelo FATOR do codigo de barras, no choke point
    de gravacao (register_financial): cobre os caminhos que NAO passam pelo extract_pdf — o
    CORPO do e-mail e os scripts de reprocessamento.

    🔴 A DECISAO NAO E DAQUI. Quem arbitra fator x data lida e `barcode_due_date_supersedes`,
    a MESMA funcao que o extrator consulta. Enquanto esta "rede" decidia sozinha, ela era a
    ULTIMA a falar e REVERTIA a precedencia da data IMPRESSA que o `apply_text_due_date` tinha
    acabado de aplicar: o boleto PRORROGADO era gravado com a data velha e nascia vencido. A
    assinatura era a nota DUPLICADA, uma de cada camada (conta 1613, impresso 05/10 x fator
    21/09). Corrigir so o extrator nao mudaria nada — a ultima palavra e aqui.

    So confia no fator quando o barcode e CONSISTENTE (valor embutido == amount —
    `authoritative_barcode_due_date`): barcode mal lido pelo OCR tem valor divergente e NAO
    dita a data (id 463). Best-effort: import lazy; qualquer falha e ignorada (nao derruba a
    gravacao), mas LOGA com traceback."""
    if not payload.get("barcode"):
        return
    fn = _febraban_fn("authoritative_barcode_due_date")
    supersedes = _febraban_fn("barcode_due_date_supersedes")
    note_fn = _febraban_fn("due_date_extension_note")
    corrected_fn = _febraban_fn("due_date_corrected_note")
    tax_guide_fn = _febraban_fn("is_tax_guide")
    if (fn is None or supersedes is None or note_fn is None or corrected_fn is None
            or tax_guide_fn is None):
        # Sem a politica canonica, NAO se decide por conta propria: aplicar o fator as cegas
        # aqui e exatamente o defeito que esta funcao deixou de ter. Preserva o que veio.
        return
    try:
        # GATES: so sobrescreve pelo fator quando o barcode e CONSISTENTE com o valor E o
        # vencimento derivado nao e anterior a emissao (fator stale de boleto securitizado).
        bc_due = fn(
            payload.get("barcode"), payload.get("amount"),
            payload.get("issue_date") or payload.get("extracted_at"),
            issue_date=payload.get("issue_date"))
    except Exception:
        # Best-effort DELIBERADO: isto roda no choke point de TODA gravacao, e uma
        # correcao opcional de vencimento nao pode derrubar a conta. Mas LOGA com
        # traceback — engolir calado esconderia o bug de vez.
        log.exception("  [BARCODE] falha ao derivar vencimento pelo fator — mantido o extraido")
        return
    cur = str(payload.get("due_date") or "")[:10]
    if not bc_due:
        return
    # O boleto e AUTORITATIVO: o vencimento deixa de ser presumido — mesmo quando a data lida
    # PREVALECE sobre o fator (prorrogacao) ou coincide com ele. Sem isto um lembrete posterior
    # poderia sobrescrever a data do documento. A marca sai nos DOIS desfechos: quem a grava e o
    # caminho do CORPO, que nao viu boleto nenhum; havendo linha digitavel, a data e do papel.
    # 🔴 VENCIMENTO PRESUMIDO NAO E DATA IMPRESSA. A conta do CORPO nasce com `due_date` = data
    # do e-mail e a marca `DUE_DATE_PRESUMED_NOTE`; submete-la a politica faria o codigo ler um
    # PALPITE como "o papel diz" e, sendo a data do e-mail quase sempre posterior ao fator,
    # devolver "prorrogacao": a conta ficaria com vencimento FUTURO, fora do aging e da
    # cobranca, e — pior — sem a marca, que o `_without_due_date_markers` remove logo abaixo,
    # de modo que `apply_due_date_reminder` nunca mais poderia corrigi-la. Aqui o fator vence
    # SEMPRE: e a unica data que alguem realmente leu de um documento.
    presumido = _has_presumed_due_marker(payload.get("processing_notes"))
    # Marca de presumido/lembrete sai sempre (o boleto e autoritativo); a nota de DECISAO de
    # vencimento tambem, porque ela e ESTADO: esta camada e a ULTIMA a falar e reescreve o
    # veredito contra a data FINAL. Sem o strip, a nota decidida no extrator (contra a data do
    # MODELO, antes de o regex do texto trocá-la) sobrevivia ao lado da nova, citando uma data
    # que o registro nao tem.
    # 🔴 Com a data JA igual ao fator, a nota "corrigido ... -> <esta data>" do extrator ainda
    # descreve o registro e FICA: esta camada nao tem mais a data lida original para
    # reescreve-la, e apaga-la levava a troca de vencimento ao banco sem rastro.
    notes = _strip_due_date_notes(_without_due_date_markers(payload.get("processing_notes")),
                                  keep_corrected_to=bc_due if cur == bc_due else None)
    payload["processing_notes"] = notes
    tax_guide = tax_guide_fn(payload.get("document_type"))
    if cur == bc_due:
        if tax_guide and not presumido:
            _restore_tax_guide_deadline(payload, bc_due, supersedes, note_fn)
        return
    # Guia de tributo: esta camada e a ULTIMA a falar — sem o mesmo `tax_guide` do extrator,
    # ela desfaria aqui a data-limite legal que ele acabou de preservar (conta 1757).
    if not presumido and not supersedes(cur, bc_due, payload.get("issue_date"),
                                        tax_guide=tax_guide):
        # Data lida POSTERIOR e plausivel: o documento vence o fator, com ressalva.
        note = note_fn(cur, bc_due)
        payload["processing_notes"] = f"{notes} | {note}" if notes else note
        return
    payload["due_date"] = bc_due
    note = corrected_fn(cur, bc_due)
    payload["processing_notes"] = f"{notes} | {note}" if notes else note


def _apply_damsp_due_date(payload: dict) -> None:
    """Vencimento pelo codigo de barras da guia de Sao Paulo no choke point de gravacao.

    Cobre o que nao passa pelo extrator (corpo do e-mail, reprocessos). Politica e redacao sao
    do `febraban.damsp_due_date`; sem ele, nada muda. Falha nunca derruba a gravacao, mas loga."""
    derive = _febraban_fn("damsp_due_date") if payload.get("barcode") else None
    note_fn = _febraban_fn("damsp_due_date_note") if derive else None
    if derive is None or note_fn is None:
        return
    try:
        code_due = derive(payload.get("barcode"), payload.get("amount"),
                          payload.get("issue_date") or payload.get("extracted_at"))
    except Exception:
        log.exception("  [BARCODE] falha ao ler o vencimento da guia de SP — mantido o extraido")
        return
    if not code_due:
        return
    current = str(payload.get("due_date") or "")[:10]
    notes = _without_due_date_markers(payload.get("processing_notes"))
    if current != code_due:
        notes = _strip_due_date_notes(notes)
        note = note_fn(current, code_due)
        notes = f"{notes} | {note}" if notes else note
        payload["due_date"] = code_due
    payload["processing_notes"] = notes


def _restore_tax_guide_deadline(payload: dict, bc_due: str, supersedes, note_fn) -> None:
    """Devolve a data-limite IMPRESSA a uma guia que o EXTRATOR tratou como boleto.

    O extrator decide com o tipo lido do PDF; o acronimo do ASSUNTO (DAS/DARF...) so
    reclassifica depois, em `build_financial_payload`. Um DAS lido como 'boleto' chega aqui
    com o fator ja aplicado (`due_date == bc_due`), e sem isto a guia seria gravada com o
    prazo POSTERIOR ao legal — o defeito da conta 1757 pela outra porta. A data lida so
    sobrevive na nota "corrigido X -> fator"; sem ela, nada muda (nunca se inventa data).
    A MESMA politica decide (`supersedes` com tax_guide=True): inversao dia/mes e data
    implausivelmente distante continuam dando o fator."""
    corrected_from = _febraban_fn("due_date_corrected_from")
    if corrected_from is None:
        return
    read_due = corrected_from(payload.get("processing_notes"), bc_due)
    if not read_due or supersedes(read_due, bc_due, payload.get("issue_date"), tax_guide=True):
        return
    notes = _strip_due_date_notes(payload.get("processing_notes"))
    note = note_fn(read_due, bc_due)
    payload["due_date"] = read_due
    payload["processing_notes"] = f"{notes} | {note}" if notes else note
    log.info(f"  [BARCODE] guia de tributo: prazo impresso {read_due} restaurado "
             f"(extrator havia aplicado o fator {bc_due})")


def _is_boleto_barcode(barcode: str | None) -> bool:
    """True quando o barcode e um BOLETO pagavel (nao chave NF-e/CT-e). Reusa a
    funcao canonica do extract_pdf (44 FEBRABAN moeda '9' banco != '000', ou 48
    de arrecadacao); import lazy com fallback defensivo, como _normalize_body_barcode."""
    if not barcode:
        return False
    fn = _febraban_fn("is_boleto_barcode")
    if fn:
        return fn(barcode)                      # chamada FORA de try (ver _body_barcode)
    # Sem a canonica: espelha a regra, INCLUSIVE o invariante do '8' na arrecadacao de 48.
    # Uma copia defensiva que diverge da regra real e pior que nao ter copia: ela mente em
    # silencio justamente quando a fonte unica esta indisponivel.
    d = re.sub(r"\D", "", barcode)
    return ((len(d) == 48 and d.startswith("8"))
            or (len(d) == 44 and d[3:4] == "9" and d[:3] != "000"))

PDF_INBOX.mkdir(parents=True, exist_ok=True)
CSV_OUTPUT.mkdir(parents=True, exist_ok=True)

# Bucket de Storage onde os PDFs anexados sao publicados (migration 021).
# O frontend gera URL assinada a partir do source_file = nome do arquivo.
STORAGE_BUCKET = os.getenv("SUPABASE_STORAGE_BUCKET", "attachments")
# Trecho do SHA-256 acrescentado ao nome quando ele ja esta ocupado no bucket.
_ATTACHMENT_HASH_CHARS = 12

KEYWORDS_DEFAULT = [
    "boleto", "nota fiscal", "nf-e", "nfe", "fatura",
    "cobrança", "vencimento", "pagamento", "pagamentos",
    "pagamento fornecedor", "pagamentos fornecedores", "duplicata",
    "recibo", "nfs-e", "nfse", "notas fiscais", "danfe",
    # Guias de tributos federais/estaduais/municipais. Os acronimos curtos
    # (darf, das, dae, dam, duam, gru, gnre, gare, ipva, iptu, iss, itbi) casam
    # por PALAVRA INTEIRA — ver WORD_KEYWORDS/match_keyword — para nao casarem
    # dentro de palavras comuns ('das' em 'cadastro', 'iss' em 'emissao').
    "simples nacional", "simei", "darf", "das", "dae", "dam", "duam",
    "gps", "gru", "gnre", "gare", "ipva", "iptu", "iss", "itbi",
    "guia", "guia de pagamento", "guia de recolhimento",
    # Conhecimento de Transporte Eletronico
    "ct-e", "cte", "dacte", "transporte", "transportadora", "conhecimento de transporte",
    # Fechamento de conta / extrato mensal
    "fechamento",
    # Seguro
    "seguro",
    # Operacoes de cambio (le 'cambio' ou 'câmbio'; gravado como 'câmbio')
    "câmbio",
    # Honorários (serviços profissionais — geralmente pagos via PIX)
    "honorário", "honorários", "honorario", "honorarios",
    # Container (frete/demurrage/movimentação de contêineres)
    "container", "conteiner", "contêiner",
    # Cartório (custas de tabelionato/registro/protesto) — casa por substring (termo
    # distintivo, não colide com palavras comuns).
    "cartório", "cartorio", "tabelionato",
]

LOG_COLUMNS = [
    "message_id", "received_at", "sender_name", "sender_email",
    "subject", "body_preview", "has_attachment", "attachment_names",
    "attachment_saved", "pdf_extracted", "extraction_csv",
    "keyword_matched", "processed_at", "notes"
]
# body_full NAO entra em LOG_COLUMNS de proposito: esse CSV e o fallback de emergencia para quando
# o Supabase esta fora, e inflar cada linha com o corpo inteiro o tornaria pesado sem ganho — se o
# Supabase caiu, o e-mail nao foi registrado e sera reprocessado depois (a dedup consulta o banco),
# recapturando o corpo.

# Teto de sanidade do corpo completo (migration 105 / Onda 2).
#
# ALTO de proposito: o maior corpo ja gravado tem ~11 KB, entao 100 KB nao corta e-mail real —
# serve so para um e-mail patologico (HTML de megabytes) nao inflar a tabela.
#
# E o corte e DECLARADO no proprio texto, nunca silencioso: corte silencioso e EXATAMENTE o defeito
# que esta onda corrige (o `[:500]` cortava 53% dos corpos sem deixar sinal, e so se descobriu
# contando quantos batiam no teto). Com a marca, quem le sabe que ha mais texto e onde faltou.
BODY_FULL_MAX_CHARS = 100_000
_BODY_TRUNCATED_MARK = "\n\n[CORPO TRUNCADO — excedeu {limite} caracteres]"


def _body_full_for_storage(body_text: str | None) -> str | None:
    """Corpo completo para gravar, com teto declarado. None/vazio -> None (a coluna aceita NULL,
    e NULL significa 'ainda nao temos o corpo' — distinto de 'o corpo e vazio')."""
    if not body_text:
        return None
    if len(body_text) <= BODY_FULL_MAX_CHARS:
        return body_text
    return body_text[:BODY_FULL_MAX_CHARS] + _BODY_TRUNCATED_MARK.format(limite=BODY_FULL_MAX_CHARS)

# Situacao (financial_account_control) — a FONTE UNICA e status_id (FK -> dimensao
# `status`). O pipeline ainda rotula internamente por TEXTO ('pendente'/'falha'); a
# traducao para status_id acontece num UNICO ponto (register_financial), antes do UPSERT.
# A trigger id-primaria (migration 068) recalcula 'a vencer'(3)/'vencido'(2) por vencimento
# e deriva o texto a partir do id. Mapa = tabela `status` (nomes exatos, com acento).
STATUS_ID_A_VENCER = 3   # default do banco (migration 067) — conta normal sem vencimento
_STATUS_NAME_TO_ID = {   # 'falha' -> 10 (estado fechado, a trigger preserva)
    "pendente": 1, "vencido": 2, "a vencer": 3, "prorrogado": 4, "baixado": 5,
    "protestado": 6, "cartório": 7, "pago": 8, "cancelado": 9, "falha": 10,
}

# Situacoes QUITADAS — a divida ja saiu do caixa. Derivadas do mapa acima (fonte unica dos ids).
# `cancelado` fica FORA de proposito: conta cancelada que recebe reemissao e o padrao medido de
# lembrete repetido de seguradora (contas 69/100/483/547/1050 no audit_log), e mudar isso
# criaria conta nova a cada lembrete.
SETTLED_STATUS_IDS = frozenset({_STATUS_NAME_TO_ID["pago"], _STATUS_NAME_TO_ID["baixado"]})

# Nota de auditoria da conta NOVA que a dedup casou com uma conta QUITADA (ver
# `_dup_is_settled_earlier_debt`). Vai para "Observações" para o operador conferir o papel.
SETTLED_DUP_NOTE = ("Nº do documento e valor iguais aos da conta {dup_id} (quitada, venc. "
                    "{old_due}) — vencimento posterior tratado como dívida NOVA, não reemissão")


def _dup_is_settled_earlier_debt(dup: dict, payload: dict) -> bool:
    """True quando a conta que a dedup casou esta QUITADA e o documento novo vence DEPOIS dela
    sem ser o MESMO codigo de barras — entao e a divida SEGUINTE, nao uma reemissao.

    🔴 Caso de origem (conta 417, AMIL, 23/09/2026): o "Nº do Documento" do boleto Amil e o
    NUMERO DO CONTRATO (003071000), igual todo mes, e o valor do plano e fixo. A impressao 2
    (Nº + valor) casou o boleto de OUTUBRO com a conta de JULHO, ja paga e lancada a mao sem
    nosso numero (o veto `_distinct_nosso_numero` exige os dois lados) — e a "reemissao"
    reescreveu vencimento e barcode dela. Resultado: o boleto de outubro nasceu PAGO, o
    pagamento de julho sumiu do historico, e-mail `duplicidade`, nada em /erros.

    Uma conta quitada nao e reemitida: vencimento posterior e divida nova. O bias e o do resto
    do pipeline — conta a revisar (visivel, com nota) e melhor que pagavel perdido em silencio.

    Nao dispara quando:
      * o barcode e IDENTICO — impressao 1, mesmo titulo por definicao (uma prorrogacao
        impressa mantem o fator original e pode ler data posterior);
      * o vencimento novo e igual/anterior — reenvio do boleto ja pago segue deduplicado;
      * falta `status_id` ou alguma das datas — sem prova, mantem o comportamento anterior."""
    try:
        status_id = int(dup.get("status_id"))
    except (TypeError, ValueError):
        return False
    if status_id not in SETTLED_STATUS_IDS:
        return False
    new_due, old_due = payload.get("due_date"), dup.get("due_date")
    if not new_due or not old_due or str(new_due) <= str(old_due):  # ISO compara como string
        return False
    new_barcode = (payload.get("barcode") or "").strip()
    return not (new_barcode and new_barcode == (dup.get("barcode") or "").strip())


def _apply_status_id(payload: dict) -> None:
    """Traduz o `status` TEXTO do payload para `status_id` (fonte unica) e remove o texto.
    'pendente' (ou vazio) NAO seta status_id -> o banco aplica o DEFAULT 3 ('a vencer') e a
    trigger recalcula por vencimento. Demais estados (ex.: 'falha') viram o id correspondente.
    Chamado so na gravacao; o extractor/build seguem rotulando por texto internamente."""
    txt = (payload.pop("status", None) or "").strip().lower()
    if txt and txt != "pendente":
        payload["status_id"] = _STATUS_NAME_TO_ID.get(txt, STATUS_ID_A_VENCER)


# ---------------------------------------------------------------------------
# Supabase — controle de deduplicação
# ---------------------------------------------------------------------------
# Retry da checagem de duplicidade: um hiccup de rede na consulta faria _find
# retornar None ("sem duplicata") e o pipeline GRAVARIA uma conta duplicada. Por
# isso a consulta de dedup e re-tentada em falha transitoria antes de desistir.
DUP_QUERY_ATTEMPTS = int(os.getenv("DUP_QUERY_ATTEMPTS", "3"))
DUP_QUERY_BACKOFF  = float(os.getenv("DUP_QUERY_BACKOFF", "1.5"))  # segundos * tentativa

# Resolucao de fornecedor (RPC resolve_supplier_for_account). Re-tenta so falha TRANSITORIA
# (rede, timeout, 5xx); erro DEFINITIVO do banco (4xx — ex.: 22001 value too long) nao repete.
SUPPLIER_RPC_ATTEMPTS = int(os.getenv("SUPPLIER_RPC_ATTEMPTS", "3"))
SUPPLIER_RPC_BACKOFF  = float(os.getenv("SUPPLIER_RPC_BACKOFF", "1.5"))  # segundos * tentativa
HTTP_SERVER_ERROR_MIN = 500
# Trecho da mensagem do RAISE de resolve_supplier_id quando NAO ha identificador nenhum — a
# UNICA recusa da RPC que e resposta de NEGOCIO (o chamador segue para o fallback do pagador).
# Espelho do texto da migration mais recente que define a funcao; o teste
# tests/test_supplier_rpc_failure.py le a migration e trava a paridade.
SUPPLIER_RPC_NO_IDENTIFIER_MARKER = "nenhum identificador valido"


class SupplierResolutionError(RuntimeError):
    """A RPC de fornecedor FALHOU — rede esgotada, erro do banco ou resposta ilegivel.

    Distinta de "nao ha identificador" (que devolve None). 🔴 NAO pode desembocar no fallback
    do PAGADOR: foi assim que as contas 895 e 1396 (SINDMESTRES) viraram OTIMOTEX com o plano
    dela, sem erro — o auto-insert estourava o VARCHAR(60) com um nome de beneficiario longo e
    a falha era lida como "fornecedor nao encontrado"."""


def _http_error_detail(err: "urllib.error.HTTPError") -> str:
    """Mensagem legivel de um HTTPError do PostgREST: o `message` do JSON; senao o corpo cru."""
    try:
        body = err.read().decode("utf-8", "replace").strip()
    except (OSError, http.client.HTTPException):
        return f"HTTP {err.code}"
    try:
        data = json.loads(body)
    except ValueError:
        return body[:300] or f"HTTP {err.code}"
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    return body[:300]


class SupabaseControl:
    """Gerencia a tabela email_control no Supabase."""

    def __init__(self):
        self.base = os.getenv("SUPABASE_URL", "").rstrip("/")
        self.key  = os.getenv("SUPABASE_SERVICE_KEY", "")
        self.headers = {
            "apikey":        self.key,
            "Authorization": f"Bearer {self.key}",
            "Content-Type":  "application/json",
        }
        self._available = self._check_connection()

    def _check_connection(self) -> bool:
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/email_control?limit=1",
                headers=self.headers
            )
            urllib.request.urlopen(req, timeout=5)
            return True
        except Exception as e:
            log.warning(f"Supabase indisponível — usando deduplicação local: {e}")
            return False

    def _company_cnpj_map(self) -> "dict[int, str]":
        """{sk_company: CNPJ só dígitos} de TODAS as empresas pagadoras, cacheado por
        instância. Dicionário vazio quando indisponível — nunca levanta, porque nenhum
        dos consumidores (exclusão de fornecedor, senha de boleto) é essencial ao fluxo."""
        cached = getattr(self, "_company_cnpj_cache", None)
        if cached is not None:
            return cached
        self._company_cnpj_cache = {}
        self._company_legal_names_cache = set()
        self._company_brand_tokens_cache = set()
        if self._available:
            try:
                req = urllib.request.Request(
                    f"{self.base}/rest/v1/company"
                    "?select=sk_company,cnpj,legal_name,trade_name&order=sk_company.asc",
                    headers=self.headers,
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    rows = json.loads(r.read())
                # Razao social e marca de TODAS as linhas, ANTES do filtro de CNPJ abaixo: empresa
                # sem CNPJ cadastrado continua sendo pagadora e nunca pode virar fornecedora.
                self._company_legal_names_cache = _company_legal_names_from_rows(rows)
                self._company_brand_tokens_cache = _company_brand_tokens_from_rows(rows)
                for row in rows or []:
                    digits = re.sub(r"\D", "", str(row.get("cnpj") or ""))
                    if not digits:
                        continue
                    # `sk_company` é coagido (e não checado por isinstance): se o PostgREST
                    # devolvesse "1" em vez de 1, descartar a linha faria `company_cnpj()`
                    # virar None e a exclusão "a pagadora nunca é fornecedor" cair calada.
                    try:
                        sk = int(row["sk_company"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    self._company_cnpj_cache[sk] = digits
            except Exception as e:
                log.warning(f"Falha ao ler CNPJ das empresas pagadoras: {e}")
        return self._company_cnpj_cache

    def company_cnpj(self) -> "str | None":
        """CNPJ (só dígitos) da empresa pagadora PRINCIPAL (sk_company=1) — base da
        exclusão "a própria pagadora nunca é fornecedor" (raiz de 8 dígitos, comum às
        filiais). None quando indisponível."""
        return self._company_cnpj_map().get(SK_COMPANY_DEFAULT)

    def company_legal_names(self) -> "frozenset[str]":
        """Razoes sociais NORMALIZADAS (`_normalize_company_name`) de TODAS as empresas
        pagadoras — base da exclusao "a pagadora nunca e fornecedora" por NOME, complemento
        da exclusao por raiz de CNPJ. Vazio quando indisponivel.

        🔴 So a RAZAO SOCIAL, nunca o nome fantasia: "LEBIANCO" e fantasia da empresa 2 e
        tambem nome de fornecedor legitimo — exclui-lo apagaria fornecedor real."""
        self._company_cnpj_map()  # popula os dois caches numa unica leitura
        return frozenset(getattr(self, "_company_legal_names_cache", None) or ())

    def company_brand_tokens(self) -> "frozenset[str]":
        """Tokens de MARCA das pagadoras (`_company_brand_tokens_from_rows`), da MESMA leitura
        de `company`. Base do reconhecimento do CONTRIBUINTE numa guia de tributo quando a grafia
        impressa diverge da razao social. Vazio quando indisponivel."""
        self._company_cnpj_map()  # popula os caches numa unica leitura
        return frozenset(getattr(self, "_company_brand_tokens_cache", None) or ())

    def company_cnpjs(self) -> list[str]:
        """CNPJ (só dígitos) de TODAS as empresas pagadoras, ordenado por sk_company —
        base das senhas candidatas de boletos protegidos.

        REGRA: a senha do boleto é derivada do CNPJ do PAGADOR, e o pagador do e-mail só
        é resolvido DEPOIS da extração (Passo 2). Como as filiais compartilham a raiz mas
        têm CNPJ COMPLETO distinto, a lista traz todas — tentar uma senha errada custa uma
        chamada local ao pypdf, enquanto omitir a filial certa perde o boleto em silêncio."""
        return list(self._company_cnpj_map().values())

    def is_processed(self, message_id: str) -> bool:
        """True se o message_id já existe na tabela."""
        if not self._available:
            return False
        try:
            mid_enc = urllib.parse.quote(message_id, safe="")
            req = urllib.request.Request(
                f"{self.base}/rest/v1/email_control"
                f"?message_id=eq.{mid_enc}&select=id&limit=1",
                headers=self.headers
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                data = json.loads(r.read())
                return len(data) > 0
        except Exception as e:
            log.warning(f"Erro ao verificar duplicidade: {e}")
            return False

    def register(self, rec: dict) -> bool:
        """Insere registro na tabela. Ignora conflito de message_id."""
        if not self._available:
            return False
        payload = {
            "message_id":       rec.get("message_id"),
            "received_at":      rec.get("received_at"),
            "sender_name":      rec.get("sender_name"),
            "sender_email":     rec.get("sender_email"),
            "subject":          rec.get("subject"),
            "body_preview":     (rec.get("body_preview") or "")[:500],
            # Corpo completo (migration 105). Enviado como None quando ausente — a coluna aceita
            # NULL, e NULL diz "ainda nao temos o corpo", diferente de string vazia.
            "body_full":        rec.get("body_full") or None,
            "keyword_matched":  rec.get("keyword_matched"),
            # has_attachment fica NULL quando desconhecido (e-mails 'ignorado', que
            # não são baixados) — assim não poluem o KPI "Sem anexo PDF" (eq.false).
            "has_attachment":   None if rec.get("has_attachment") is None else bool(rec.get("has_attachment")),
            "attachment_names": rec.get("attachment_names"),
            "attachment_saved": bool(rec.get("attachment_saved")),
            "pdf_extracted":    bool(rec.get("pdf_extracted")),
            "extraction_csv":   rec.get("extraction_csv"),
            "notes":            rec.get("notes"),
            # Status explícito (ex.: 'ignorado' p/ fora do filtro) tem prioridade;
            # caso contrário, deriva de pdf_extracted/attachment_saved/notes.
            "status":           rec.get("status") or self._derive_status(rec),
            "processed_at":     rec.get("processed_at"),
        }
        try:
            data = json.dumps(payload).encode()
            req = urllib.request.Request(
                f"{self.base}/rest/v1/email_control",
                data=data,
                headers={**self.headers, "Prefer": "resolution=ignore-duplicates"},
                method="POST"
            )
            urllib.request.urlopen(req, timeout=10)
            return True
        except urllib.error.HTTPError as e:
            body = _http_error_detail(e)
            if "duplicate" in body.lower() or e.code == 409:
                return False   # já existe — normal
            log.exception(f"Erro ao registrar no Supabase: {e.code} {body[:150]}")
            return False
        except Exception as e:
            log.exception(f"Erro ao registrar no Supabase: {e}")
            return False

    def register_error(self, email_rec: dict, error_type: str,
                       error_message: str, raw_payload: dict = None) -> bool:
        """Grava falha de processamento em email_processing_errors."""
        if not self._available:
            log.warning(f"[ERRO-LOG] {error_type}: {error_message[:120]}")
            return False
        payload = {
            "gmail_message_id": email_rec.get("message_id"),
            "sender_name":      email_rec.get("sender_name"),
            "sender_email":     email_rec.get("sender_email"),
            "subject":          email_rec.get("subject"),
            "received_at":      email_rec.get("received_at"),
            "source_file":      email_rec.get("source_file"),
            "error_type":       error_type,
            "error_message":    str(error_message)[:500],
            "raw_payload":      raw_payload,
        }
        try:
            data = json.dumps(payload, default=str).encode()
            req = urllib.request.Request(
                f"{self.base}/rest/v1/email_processing_errors",
                data=data,
                headers=self.headers,
                method="POST"
            )
            urllib.request.urlopen(req, timeout=10)
            log.warning(f"  [ERRO-LOG] {error_type}: {error_message[:120]}")
            return True
        except Exception as e:
            log.exception(f"Falha ao gravar erro no Supabase: {e}")
            return False

    def has_error(self, message_id: str | None, error_type: str) -> bool:
        """True se JÁ existe linha `error_type` para o e-mail em email_processing_errors.

        Base da gravação ÚNICA de erro que se repete a cada run (erro_api): com a API
        fora, o mesmo e-mail falhava a cada 5 min e gerou 83 linhas idênticas em /erros
        num só dia (2026-09-29). Falha de consulta devolve False — FAIL-OPEN de propósito:
        uma linha a mais em /erros é ruído; um erro que some é o defeito que isto combate.
        """
        if not self._available or not message_id:
            return False
        try:
            mid_enc = urllib.parse.quote(message_id, safe="")
            req = urllib.request.Request(
                f"{self.base}/rest/v1/email_processing_errors"
                f"?gmail_message_id=eq.{mid_enc}&error_type=eq.{urllib.parse.quote(error_type)}"
                f"&select=id&limit=1",
                headers=self.headers,
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return len(json.loads(r.read())) > 0
        except Exception as e:  # noqa: BLE001 — fail-open, ver docstring
            log.warning(f"Não foi possível consultar erros existentes ({error_type}): {e}")
            return False

    def delete_errors(self, message_id: str | None, error_type: str) -> None:
        """Remove as linhas `error_type` de um e-mail que acabou de ser processado.

        Só para erro TRANSITÓRIO de infraestrutura (erro_api): ele descreve a API, não o
        e-mail, e deixa de ser verdade quando a leitura conclui — mantê-lo deixaria em
        /erros um e-mail que já virou conta. Best-effort: falha aqui não desfaz a leitura.
        """
        if not self._available or not message_id:
            return
        try:
            mid_enc = urllib.parse.quote(message_id, safe="")
            req = urllib.request.Request(
                f"{self.base}/rest/v1/email_processing_errors"
                f"?gmail_message_id=eq.{mid_enc}&error_type=eq.{urllib.parse.quote(error_type)}",
                headers=self.headers,
                method="DELETE",
            )
            with urllib.request.urlopen(req, timeout=10):
                pass  # só o status importa; o `with` devolve a conexão
        except Exception as e:  # noqa: BLE001 — limpeza best-effort, ver docstring
            log.warning(f"Não foi possível limpar erros resolvidos ({error_type}): {e}")

    def pending_api_errors(self) -> dict:
        """E-mails com linha `erro_api` EM ABERTO:
        `{message_id: {id, received_at, logged_at, isolated_failures, alerted_at}}`.

        UMA consulta por run, que serve a quatro decisões do `run_reader`: a janela de leitura
        (um e-mail pendente não pode sair do `SINCE`), o marcador de adiado (uma linha por
        e-mail, não por run), a quarentena (contador de falhas isoladas) e o alerta ativo
        (`logged_at` diz há quanto tempo o e-mail está parado; `alerted_at`, quando já se avisou).

        A linha é apagada quando o e-mail conclui (`delete_errors`), então estar aqui significa
        "ainda não lido" — salvo linha ÓRFÃ de antes de a limpeza existir (2026-09-29), que o
        chamador neutraliza cruzando com os e-mails já registrados.

        PAGINADA e ordenada (`order=id.asc`): o Supabase corta em 1000 linhas com HTTP 200, e
        um mapa truncado faria os adiados que ficaram de fora ganharem marcador NOVO a cada run.

        FAIL-OPEN (`{}`): sem a consulta o run segue com a janela padrão e sem quarentena — o
        comportamento de antes desta função. Nunca levanta.
        """
        if not self._available:
            return {}
        rows: list = []
        try:
            for page in range(_PENDING_API_MAX_PAGES):
                req = urllib.request.Request(
                    f"{self.base}/rest/v1/email_processing_errors"
                    f"?error_type=eq.{urllib.parse.quote(API_ERROR_TYPE)}"
                    f"&select=id,gmail_message_id,received_at,logged_at,raw_payload&order=id.asc"
                    f"&limit={_PENDING_API_PAGE_SIZE}&offset={page * _PENDING_API_PAGE_SIZE}",
                    headers=self.headers,
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    chunk = json.loads(r.read())
                if not isinstance(chunk, list):
                    break
                rows.extend(chunk)
                if len(chunk) < _PENDING_API_PAGE_SIZE:
                    break
        except Exception as e:  # noqa: BLE001
            # Fail-open (ver docstring): janela padrão e nenhuma quarentena neste run.
            log.warning(f"Não foi possível consultar as pendências de API: {e}")
            return {}

        pending: dict = {}
        for row in rows:
            message_id = row.get("gmail_message_id")
            if not message_id:
                continue
            failures = _isolated_failures(row.get("raw_payload"))
            alerted_at = _alerted_at(row.get("raw_payload"))
            entry = pending.get(message_id)
            if entry is None:      # ordenado por id: a linha mais ANTIGA dá id e datas
                pending[message_id] = {"id": row.get("id"),
                                       "received_at": row.get("received_at"),
                                       "logged_at": row.get("logged_at"),
                                       ISOLATED_FAILURES_KEY: failures,
                                       ALERTED_AT_KEY: alerted_at}
            else:
                entry[ISOLATED_FAILURES_KEY] = max(entry[ISOLATED_FAILURES_KEY], failures)
                # O carimbo é gravado por nós, sempre em UTC e no mesmo formato ISO: a ordem
                # textual é a cronológica. Vale o MAIS RECENTE entre as linhas do e-mail.
                entry[ALERTED_AT_KEY] = max(filter(None, (entry[ALERTED_AT_KEY], alerted_at)),
                                            default=None)
        return pending

    def latest_received_at(self) -> str | None:
        """`received_at` mais recente de `email_control` — a marca-d'água da leitura.

        O reader processa em ordem de chegada, então tudo o que chegou ANTES desta data já foi
        visto. Se ela está a dias de hoje (máquina parada, tarefa desabilitada), a janela
        `--days 1` deixaria de fora o que chegou no intervalo. None em falha (fail-open).
        """
        if not self._available:
            return None
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/email_control"
                f"?select=received_at&received_at=not.is.null&order=received_at.desc&limit=1",
                headers=self.headers,
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.loads(r.read())
            return rows[0].get("received_at") if rows else None
        except Exception as e:  # noqa: BLE001
            # Fail-open (ver docstring): sem a marca-d'água vale a janela pedida.
            log.warning(f"Não foi possível consultar a última leitura: {e}")
            return None

    def bump_isolated_failures(self, message_id: str | None) -> int | None:
        """Soma 1 ao contador de falhas ISOLADAS do e-mail e devolve o novo valor.

        O contador vive no `raw_payload` da linha `erro_api` do próprio e-mail: nasce com ela e
        some com ela quando o e-mail conclui — sem tabela, sem arquivo de estado local. Só é
        chamado quando a falha foi confirmada por sonda SAUDÁVEL; falha durante uma parada real
        não passa por aqui, e é isso que impede uma parada longa de mandar e-mails legítimos
        para a quarentena. None quando não gravou (best-effort: sem contador não há quarentena,
        e o e-mail segue sendo tentado).
        """
        if not self._available or not message_id:
            return None

        def _bump(payload: dict) -> None:
            payload[ISOLATED_FAILURES_KEY] = _isolated_failures(payload) + 1

        try:
            payload = self._update_error_payload(message_id, _bump)
            return payload[ISOLATED_FAILURES_KEY] if payload is not None else None
        except Exception as e:  # noqa: BLE001
            # Best-effort (ver docstring): sem contador não há quarentena; o e-mail segue tentado.
            log.warning(f"Não foi possível contar a falha isolada do e-mail: {e}")
            return None

    def stamp_alerted(self, message_id: str | None, when_iso: str) -> bool:
        """Carimba "alerta enviado em `when_iso`" na linha `erro_api` do e-mail. True se gravou.

        É o que impede o alerta de repetir a cada run de 5 min: o próximo run lê o carimbo na
        consulta de pendências e respeita a carência. Vive na linha do PRÓPRIO e-mail pelo mesmo
        motivo do contador de falhas — nasce e some com ela, sem tabela nem arquivo de estado.
        Best-effort: carimbo que falha faz o alerta repetir no próximo run (ruidoso), nunca
        calar (o defeito que o alerta existe para combater).
        """
        if not self._available or not message_id:
            return False

        def _stamp(payload: dict) -> None:
            payload[ALERTED_AT_KEY] = when_iso

        try:
            return self._update_error_payload(message_id, _stamp) is not None
        except Exception as e:  # noqa: BLE001
            # Best-effort (ver docstring): sem carimbo o alerta repete, não some.
            log.warning(f"Não foi possível carimbar o alerta enviado: {e}")
            return False

    def _update_error_payload(self, message_id: str, mutate) -> dict | None:
        """Lê o `raw_payload` da linha `erro_api` MAIS ANTIGA do e-mail, aplica `mutate(payload)`
        e grava. Devolve o payload gravado, ou None quando o e-mail não tem linha.

        🔴 FONTE ÚNICA de escrita nesse payload: o contador de falhas isoladas e o carimbo do
        alerta moram no MESMO objeto JSON, e o PATCH do PostgREST substitui a coluna inteira.
        Duas cópias deste ler-modificar-gravar que divergissem fariam uma apagar a chave da outra
        — o contador zerado desliga a quarentena, o carimbo perdido repete o alerta. Payload que
        não é objeto (None, a linha crua em outro formato) vira `{}` antes do `mutate`.

        LEVANTA em falha de rede/HTTP: quem chama decide o que a falha significa.
        """
        mid_enc = urllib.parse.quote(message_id, safe="")
        req = urllib.request.Request(
            f"{self.base}/rest/v1/email_processing_errors"
            f"?gmail_message_id=eq.{mid_enc}&error_type=eq.{urllib.parse.quote(API_ERROR_TYPE)}"
            f"&select=id,raw_payload&order=id.asc&limit=1",
            headers=self.headers,
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.loads(r.read())
        if not rows:
            return None
        raw_payload = rows[0].get("raw_payload")
        payload = dict(raw_payload) if isinstance(raw_payload, dict) else {}
        mutate(payload)
        patch = urllib.request.Request(
            f"{self.base}/rest/v1/email_processing_errors?id=eq.{int(rows[0]['id'])}",
            data=json.dumps({"raw_payload": payload}, default=str).encode(),
            headers={**self.headers, "Prefer": _PREFER_MINIMAL},
            method="PATCH",
        )
        with urllib.request.urlopen(patch, timeout=10):
            pass  # só o status importa
        return payload

    def register_financial(self, payload: dict):
        """UPSERT de uma conta extraida em financial_account_control (service_role).

        Deduplica/atualiza por gmail_message_id. A situacao e gravada por status_id (FONTE
        UNICA): _apply_status_id traduz o `status` texto do payload -> status_id e remove o
        texto. 'pendente' cai no DEFAULT 3 do banco; a trigger id-primaria (068) recalcula
        'a vencer'/'vencido' por due_date x extracted_at quando em aberto (preserva 'falha').

        Retorna o ID da conta gravada (int) ou None em falha. O id e necessario para
        registrar o anexo em financial_account_attachment (migration 079), que so pode ser
        feito DEPOIS da conta existir. Como o id (IDENTITY, comeca em 1) e sempre truthy e
        None e falsy, os call sites no formato `if ctrl.register_financial(payload):`
        continuam valendo sem alteracao.
        """
        if not self._available:
            return None
        try:
            # Copia — nao muta o dict do chamador ao traduzir status. 🔴 O
            # strip_transient_fields e' a FRONTEIRA: o payload e' serializado INTEIRO logo
            # abaixo, entao qualquer chave efemera ('_'-prefixada) que sobrasse viraria
            # coluna inexistente e o PostgREST recusaria o INSERT com PGRST204 — a conta
            # deixaria de ser gravada. Aqui, em ponto unico, e nao em cada call site.
            # 🔴 A flag e lida ANTES do strip, que a remove: depois dele a rede do barcode
            # reverteria em silencio o vencimento fixado por _apply_fixed_chain_override.
            due_date_fixed = bool(payload.get(DUE_DATE_FIXED_KEY))
            payload = strip_transient_fields(payload)
            if not due_date_fixed:
                _apply_barcode_due_date(payload)  # rede de seguranca: vencimento pelo fator do barcode
                _apply_damsp_due_date(payload)    # guia de SP: nao tem fator, a data esta no codigo
            _apply_status_id(payload)
            # Empresa pagadora (regra LEBIANCO) — rede de seguranca UNIVERSAL: os caminhos que
            # veem o corpo/anexo ja gravaram sk_company (e este no-op respeita), mas qualquer
            # outro caller (scripts de reprocessamento) cai aqui e resolve pelos campos do
            # payload. Sem isso, sk_company iria NULL e o trigger resolveria pelo CNPJ — o
            # oposto da regra (a referencia vence o CNPJ).
            apply_sk_company(payload)
            # Autoria (Etapa 1 — visibilidade por dono): dono = usuario do remetente
            # (sender_email -> UUID via RPC), padrao sentinela quando nao casa. So no INSERT;
            # se ja veio created_by, respeita. Falha/None -> DEFAULT da coluna (sentinela).
            if not payload.get("created_by"):
                owner = self.resolve_user(payload.get("sender_email"))
                if owner:
                    payload["created_by"] = owner
            data = json.dumps(payload).encode()
            # return=representation + select=id: devolve a linha GRAVADA (no upsert, a linha
            # MESCLADA), entao o id sai correto tambem no reprocessamento de um e-mail ja visto.
            req = urllib.request.Request(
                f"{self.base}/rest/v1/financial_account_control"
                f"?on_conflict=gmail_message_id&select=id",
                data=data,
                headers={
                    **self.headers,
                    "Prefer": "resolution=merge-duplicates,return=representation",
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.loads(r.read() or "[]")
            return rows[0]["id"] if rows else None
        except urllib.error.HTTPError as e:
            body = e.read().decode()
            log.exception(f"Erro ao gravar conta no Supabase: {e.code} {body[:200]}")
            return None
        except Exception as e:
            log.exception(f"Erro ao gravar conta no Supabase: {e}")
            return None

    def unique_invoice_number(self, base: str) -> str:
        """Retorna o proximo invoice_number unico baseado em base.

        Se base nao existe na tabela, retorna base.
        Se existe, retorna base(2), base(3), etc., ate encontrar um livre.
        Em caso de falha na consulta, retorna base (nao bloqueia a insercao).
        """
        if not self._available:
            return base
        try:
            # 🔴 Consulta a FAMILIA exata (`base` e `base(N)`), nunca o PREFIXO `base%`: com o
            # prefixo + limit, uma base curta ("11") devolvia 50 notas quaisquer iniciadas por
            # "11" sem o "11" exato, e o numero ocupado voltava como livre — sem erro.
            family = urllib.parse.quote(_invoice_family_filter(base), safe='')
            req = urllib.request.Request(
                f"{self.base}/rest/v1/financial_account_control"
                f"?select=invoice_number&or={family}&limit={_INVOICE_FAMILY_LIMIT}",
                headers=self.headers
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                existing = {row["invoice_number"] for row in json.loads(r.read())}
        except Exception as e:
            log.warning(f"Nao foi possivel verificar invoice_number no banco: {e}")
            return base
        return _next_free_invoice_number(base, existing)

    def upload_attachment(self, pdf_path) -> "Path":
        """Publica o anexo no Storage SEM NUNCA SOBRESCREVER e devolve o caminho publicado.

        A chave do objeto e o nome do arquivo (= `source_file`), para o frontend gerar a URL
        assinada direto. 🔴 O NOME NAO IDENTIFICA O DOCUMENTO: ele vem do remetente,
        assunto, data e do que ja ha no disco LOCAL, entao uma maquina sem o cache (a base e
        compartilhada dev+prod) repete o nome de outro documento — e o upsert fazia a conta
        antiga passar a exibir o anexo errado.

        Nome ocupado por conteudo DIFERENTE (ou que nao deu para conferir) => o arquivo ganha
        uma copia com o hash do conteudo no nome, e e esse o caminho devolvido; quem chama
        PRECISA usar o retorno. Conteudo IGUAL => mesmo nome (reprocessar e idempotente).

        Falha de upload e NAO-fatal: a conta e gravada e o anexo pode ser re-publicado.
        Falha de LEITURA ou de copia local LEVANTA `OSError`: seguir com o nome sem conferir
        poderia vincular o documento errado.
        """
        pdf_path = Path(pdf_path)
        if not self._available:
            return pdf_path
        data = pdf_path.read_bytes()
        if self._publish_object(pdf_path.name, data):
            return pdf_path
        digest = hashlib.sha256(data).hexdigest()[:_ATTACHMENT_HASH_CHARS]
        alternative = pdf_path.with_name(f"{pdf_path.stem}_{digest}{pdf_path.suffix}")
        alternative.write_bytes(data)
        log.warning(f"  Anexo {pdf_path.name} não publicado com este nome (ocupado por outro "
                    f"conteúdo ou não conferido) — usando {alternative.name}")
        if not self._publish_object(alternative.name, data):
            log.warning(f"Falha ao subir anexo {alternative.name}")
        return alternative

    def _publish_object(self, name: str, data: bytes) -> bool:
        """True quando o objeto `name` esta no bucket com EXATAMENTE estes bytes."""
        key = urllib.parse.quote(name, safe="")
        url = f"{self.base}/storage/v1/object/{STORAGE_BUCKET}/{key}"
        auth = {"apikey": self.key, "Authorization": f"Bearer {self.key}"}
        # Content-Type por extensão (PDF ou imagem) — para o frontend exibir o anexo.
        content_type = _UPLOAD_CONTENT_TYPES.get(
            Path(name).suffix.lower(), "application/octet-stream")
        try:
            req = urllib.request.Request(
                url, data=data, method="POST",
                headers={**auth, "Content-Type": content_type, "x-upsert": "false"})
            with urllib.request.urlopen(req, timeout=30):
                return True
        except urllib.error.HTTPError as e:
            # `_http_error_detail`: ler o corpo tambem pode falhar, e isso nao pode escapar daqui.
            log.info(f"  Upload de {name} recusado: {e.code} {_http_error_detail(e)[:150]}")
        except Exception as e:  # noqa: BLE001 — rede; a conferencia abaixo decide
            log.warning(f"Falha ao subir anexo {name}: {e}")
        # Recusado (em geral porque ja existe) ou resposta perdida: so vale se o conteudo bate.
        try:
            req = urllib.request.Request(url, headers=auth)
            with urllib.request.urlopen(req, timeout=60) as r:
                same = r.read() == data
        except Exception as e:  # noqa: BLE001 — sem conferir, o nome nao e usado
            log.info(f"  Não foi possível conferir o objeto {name}: {e}")
            return False
        if same:
            # Reaproveitado: a data de escrita NAO e renovada (ver `_ensure_reused_object`).
            self.__dict__.setdefault("_reused_objects", {})[name] = data
        return same

    def _ensure_reused_object(self, name: str) -> None:
        """Chamado com a conta JA gravada: garante que o objeto reaproveitado continua la.

        Um objeto reaproveitado guarda a data antiga, entao a purga de orfaos (carencia de 24 h)
        pode te-lo apagado antes de existir a linha que o referencia. Reenviar sem upsert o
        recria quando falta e nao altera nada quando existe."""
        data = getattr(self, "_reused_objects", {}).get(name)
        if data is not None and not self._publish_object(name, data):
            log.warning(f"Anexo reaproveitado não confirmado no Storage: {name}")

    def register_attachment(self, account_id: int, file_name: str,
                            size_bytes: int = 0, uploaded_by: str | None = None) -> bool:
        """Vincula o anexo ja publicado no Storage a uma conta (migration 079).

        Chamado DEPOIS da conta existir (o upload roda antes, quando ainda nao ha id) — e
        SEMPRE que a conta e criada, mesmo se o upload falhou: a tabela espelha a semantica
        do source_file (padrao unico com os anexos manuais). Objeto ausente cai no estado
        'notfound' do visualizador, que ja existe.

        storage_key == file_name: a chave do objeto do pipeline e o nome flat (sem pasta) —
        diferente do anexo manual, que usa `manual/{conta}/...`.

        Idempotente (on_conflict=account_id,storage_key + ignore-duplicates), para o
        reprocessamento do mesmo e-mail nao duplicar. NAO-FATAL, igual ao upload: a conta ja
        esta gravada e e o artefato primario.
        """
        if not self._available:
            return False
        self._ensure_reused_object(file_name)
        payload = {
            "account_id":  account_id,
            "storage_key": file_name,
            "file_name":   file_name,
            "mime_type":   _UPLOAD_CONTENT_TYPES.get(
                Path(file_name).suffix.lower(), "application/octet-stream"),
            "size_bytes":  max(0, int(size_bytes or 0)),
            "origin":      "pipeline",
        }
        if uploaded_by:
            payload["uploaded_by"] = uploaded_by
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/financial_account_attachment"
                f"?on_conflict=account_id,storage_key",
                data=json.dumps(payload).encode(),
                headers={**self.headers, "Prefer": "resolution=ignore-duplicates"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
            return True
        except urllib.error.HTTPError as e:
            log.warning(f"Falha ao registrar anexo {file_name}: {e.code} "
                        f"{_http_error_detail(e)[:150]}")
            return False
        except Exception as e:
            log.warning(f"Falha ao registrar anexo {file_name}: {e}")
            return False

    def register_fiscal_document(self, doc: dict, storage_key: str | None = None,
                                 ctx: dict | None = None) -> bool:
        """Registra um documento fiscal identificado pela chave de acesso (migration 107).

        `doc` e o dict devolvido por `fiscal_key.parse_access_key` — ja validado (UF, mes,
        modelo e DV). Aqui nao se valida de novo: duplicar a regra criaria duas fontes de
        verdade que divergem no primeiro modelo novo.

        Idempotente por `on_conflict=access_key` + `ignore-duplicates`: a mesma chave chegando
        de novo (reenvio, encaminhamento, reprocessamento) e o MESMO documento.

        Devolve True SO quando a linha foi de fato INSERIDA — por isso o
        `return=representation`, que faz a duplicata voltar como lista vazia. Sem ele o
        metodo diria "registrado" tambem para o que ja existia, e o log em producao (a via
        pela qual se confere se a onda esta funcionando) mentiria no reprocessamento.

        NAO-FATAL, igual ao `register_attachment`: nao altera o status do e-mail, nao cria
        conta e engole a propria falha. Documento fiscal e PROVENIENCIA — perde-lo e ruim,
        mas derrubar a extracao financeira por causa dele seria pior.
        """
        if not self._available:
            return False
        ctx = ctx or {}
        payload = {
            "access_key":      doc["access_key"],
            "model":           doc["model"],
            "uf_code":         doc["uf_code"],
            "issue_yearmonth": doc["issue_yearmonth"],
            "emitter_cnpj":    doc["emitter_cnpj"],
            "series":          doc["series"],
            "doc_number":      doc["doc_number"],
            "storage_key":     storage_key,
            # Proveniencia: de qual e-mail veio. Sem FK de proposito (o registro e append-only
            # e nao-fatal; uma FK faria limpeza de e-mail abortar por causa dele).
            "gmail_message_id": ctx.get("message_id"),
            "sender_email":     ctx.get("sender_email"),
            "subject":          ctx.get("subject"),
            "received_at":      ctx.get("received_at"),
        }
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/fiscal_document?on_conflict=access_key&select=id",
                data=json.dumps(payload).encode(),
                headers={**self.headers,
                         "Prefer": "resolution=ignore-duplicates,return=representation"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                # Lista vazia = a chave ja existia (o INSERT virou no-op). Nao e erro.
                return bool(json.loads(r.read() or b"[]"))
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            log.warning(f"Falha ao registrar documento fiscal {doc.get('access_key')}: "
                        f"{e.code} {body[:150]}")
            return False
        except Exception as e:
            log.warning(f"Falha ao registrar documento fiscal {doc.get('access_key')}: {e}")
            return False

    def update_fiscal_content(self, item: dict) -> bool:
        """Grava o conteudo do CT-e (peso, rota, NF, frete) na linha ja registrada — Onda 5.

        ATUALIZA, nunca insere: o documento so ganha conteudo depois de existir, e quem o cria
        e o `register_fiscal_document`. Chave que ainda nao esta na tabela simplesmente nao
        recebe nada — inserir aqui criaria um documento sem passar pela validacao de 5 camadas
        da chave de acesso.

        Nao sobrescreve conteudo de OUTRA fonte (`dacte_llm`), para o dia em que o DACTE for
        lido por LLM: um dado mais rico nao pode ser rebaixado por uma passada deterministica
        que rodou depois. 🔴 O filtro precisa aceitar NULL de forma explicita: todo CT-e novo
        nasce sem `content_source`, e `neq`/`not.eq` sozinhos o excluem (NULL = 'x' e NULL).

        Devolve True so quando uma linha foi de fato atualizada: o PostgREST responde sucesso
        mesmo casando zero linhas, e foi assim que a captura ficou meses sem gravar nada.

        NAO-FATAL, como todo o gancho fiscal: engole a propria falha e devolve False.
        """
        if not self._available or not item.get("access_key"):
            return False
        payload = {
            "awb":                  item.get("awb"),
            "origin":               item.get("origin"),
            "destination":          item.get("destination"),
            "service_date":         item["service_date"].isoformat() if item.get("service_date") else None,
            # Decimal nao e serializavel em JSON — str preserva a precisao (float nao).
            "cargo_weight_kg":      str(item["cargo_weight_kg"]) if item.get("cargo_weight_kg") is not None else None,
            "cargo_amount":         str(item["cargo_amount"]) if item.get("cargo_amount") is not None else None,
            "freight_amount":       str(item["freight_amount"]) if item.get("freight_amount") is not None else None,
            "linked_invoice":       item.get("linked_invoice"),
            "receiver_name":        item.get("receiver_name"),
            "content_source":       "braspress_invoice",
            "content_extracted_at": "now()",
        }
        url = (f"{self.base}/rest/v1/fiscal_document"
               f"?access_key=eq.{item['access_key']}"
               f"&or=(content_source.is.null,content_source.neq.dacte_llm)&select=id")
        try:
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode(),
                headers={**self.headers, "Prefer": "return=representation"}, method="PATCH")
            with urllib.request.urlopen(req, timeout=10) as r:
                return bool(json.loads(r.read() or b"[]"))
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            log.warning(f"    [FISCAL] falha ao gravar conteudo de {item['access_key'][-8:]}: "
                        f"{e.code} {body[:150]}")
            return False
        except Exception as e:  # noqa: BLE001 — best-effort por design
            log.warning(f"    [FISCAL] falha ao gravar conteudo de {item['access_key'][-8:]}: {e}")
            return False

    def find_financial_duplicate(self, payload: dict, skip_settled: bool = False) -> dict | None:
        """Retorna a conta existente que representa o MESMO documento, ou None.

        Cobre a duplicidade real que a dedup por message_id NAO pega: o mesmo
        remetente envia o MESMO documento em dois e-mails diferentes (Message-ID
        distintos). Considera duplicata se QUALQUER impressao digital casar:
          1. barcode (linha digitavel / codigo de barras / chave) — definitivo;
          1b. fornecedor + NOSSO NUMERO — identificador estavel do titulo no banco: a
             2a via / aviso de vencimento mantem o mesmo nosso numero mesmo mudando
             VALOR (juros) e VENCIMENTO, combinacao que 1/2/3 deixam passar (ids 323/560);
          2. fornecedor + numero do documento + valor — pega DAS reenviado com
             vencimento diferente (numero da guia identico); nossos numeros reais e
             diferentes vetam (parcelas de carne com o mesmo Nº do Documento);
          3. fornecedor + valor + vencimento (+ tipo) — pega o mesmo encargo
             emitido em documentos com numero proprio distinto (ex.: boleto x
             RPS da mesma fatura, ambos R$ X no mesmo vencimento). Quando o NOVO
             documento tem barcode (boleto autoritativo), casa a conta do CORPO/
             notificacao da mesma divida IGNORANDO o document_type — fecha o gap
             cross-e-mail em que o corpo gravou tipo generico ('outro') e o boleto
             chega depois como 'boleto' (ids 7/176, 217/218), que a exigencia de
             tipo igual deixava passar, criando conta duplicada.
        As impressoes 2 e 3 sao complementares — uma sozinha deixa passar casos
        que a outra pega; por isso ambas sao verificadas.

        Retorna a 1a conta encontrada (id, due_date, barcode) para o chamador
        decidir entre pular ou ATUALIZAR (ex.: reemissao com vencimento mais novo).
        Conservador: so deduplica com um identificador de fornecedor presente.
        Em caso de erro de consulta, retorna None (nao bloqueia a insercao).

        `skip_settled`: VETA nas impressoes 1b e 2 a conta QUITADA de vencimento anterior
        (`_dup_is_settled_earlier_debt`) e SEGUE para as impressoes seguintes. 🔴 Parar a busca
        nela escondia a conta legitima da MESMA divida que a impressao 3 casaria (conta do
        corpo sem barcode) e fazia nascer uma 2a conta em aberto. Opt-in: so o caminho de
        anexo aplica a regra da conta quitada.
        """
        if not self._available:
            return None

        def _eq_clause(col: str, v) -> str:
            if v in (None, ""):
                return f"{col}=is.null"
            sval = f"{float(v):.2f}" if col == "amount" else str(v)
            return f"{col}=eq.{urllib.parse.quote(sval, safe='')}"

        # `processing_notes` vem junto: a reemissao retira dela a marca de vencimento presumido.
        # 🔴 `status_id` tambem, em TODA consulta: sem ele `_dup_is_settled_earlier_debt` nunca
        # ve a conta quitada e a reemissao volta a reescrever conta paga (conta 417).
        def _find(clauses: list, select: str = "id,due_date,barcode,processing_notes,status_id") -> dict | None:
            # Re-tenta em falha TRANSITORIA (rede/timeout): uma consulta que falha
            # e retorna None seria lida como "sem duplicata" e criaria conta
            # duplicada. Um resultado vazio (rows == []) NAO e erro — retorna None
            # de imediato (nao re-tenta). Esgotadas as tentativas, retorna None
            # (nao bloqueia a insercao indefinidamente) apos logar.
            filters = "&".join(clauses)
            last_err = None
            for attempt in range(1, DUP_QUERY_ATTEMPTS + 1):
                try:
                    req = urllib.request.Request(
                        f"{self.base}/rest/v1/financial_account_control"
                        f"?{filters}&select={select}&limit=1",
                        headers=self.headers,
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        rows = json.loads(r.read())
                        return rows[0] if rows else None
                except Exception as e:
                    last_err = e
                    if attempt < DUP_QUERY_ATTEMPTS:
                        time.sleep(DUP_QUERY_BACKOFF * attempt)
            log.warning(
                f"Falha na checagem de duplicidade de conteudo apos "
                f"{DUP_QUERY_ATTEMPTS} tentativas: {last_err}"
            )
            return None

        # 1. Barcode — identificador definitivo do documento de pagamento.
        barcode = (payload.get("barcode") or "").strip()
        if barcode:
            m = _find([f"barcode=eq.{urllib.parse.quote(barcode, safe='')}"])
            if m:
                return m

        # 2/3. Precisam do fornecedor ja resolvido (sk_supplier). A resolucao
        # (incl. normalizacao de nome/CNPJ via resolve_supplier_id) acontece em
        # _finalize_supplier ANTES da dedup, entao aqui basta casar por sk_supplier.
        sk_supplier = payload.get("sk_supplier")
        if not sk_supplier:
            return None  # sem fornecedor resolvido — nao deduplica

        supplier_clause = f"sk_supplier=eq.{int(sk_supplier)}"

        # 1b. fornecedor + NOSSO NÚMERO — identificador ESTÁVEL do título no banco. Uma
        # reemissão / 2ª via / aviso de vencimento mantém o MESMO nosso número, mesmo
        # mudando VALOR (juros) e VENCIMENTO — combinação que as impressões 1/2/3 deixam
        # passar (barcode difere pelo fator/valor; 2/3 exigem valor/vencimento iguais).
        # Falha real ids 323/560 (fatura SIEG reemitida: +juros e venc +1 dia → 3 boletos
        # distintos pela dedup, mas MESMO nosso número 000000091070-8). Escopo por
        # fornecedor (o nosso número é único por beneficiário/título). Só com nosso número
        # substancial (>= 8 dígitos, não-zero) para não fundir títulos distintos.
        # GUARDA (conta 316/TRT, 2026-08-04 — nao regredir): o campo extraido como "nosso
        # numero" NEM SEMPRE identifica o TITULO. Em alguns layouts o LLM copia o codigo
        # AGENCIA/CONTA do cedente (ex.: "0001/0000515-6"), que e o MESMO em todos os
        # boletos daquele fornecedor — e ai a 1b funde a mensalidade de agosto com a de
        # julho e o pagavel se PERDE em silencio (o e-mail fica 'extraido', sem conta).
        # Discriminador: uma REEMISSAO e o MESMO titulo, entao carrega o MESMO numero de
        # documento; boletos DISTINTOS tem numeros distintos. Medido: no caso que criou a
        # 1b (SIEG 323/560) `invoice_number` == `nosso_numero` nos dois; no TRT os numeros
        # diferem (00561066674 x 00569007593) com o nosso_numero identico.
        # So descarta quando AMBOS os numeros sao PROPRIOS (nao sinteticos) e diferem —
        # sem numero proprio de um dos lados, o nosso numero segue valendo sozinho.
        nosso = str(payload.get("nosso_numero") or "").strip()
        if _is_real_nosso_numero(nosso):
            m = _find([supplier_clause,
                       f"nosso_numero=eq.{urllib.parse.quote(nosso, safe='')}"],
                      select="id,due_date,barcode,invoice_number,processing_notes,nosso_numero,status_id")
            if m and not _same_title(
                    _own_document_number(payload.get("invoice_number"), nosso),
                    _own_document_number(m.get("invoice_number"), m.get("nosso_numero"))):
                log.info(
                    "    [DEDUP-1b] nosso numero igual mas Nº de documento diferente "
                    f"({payload.get('invoice_number')!r} x {m.get('invoice_number')!r}) — "
                    "titulos distintos, nao deduplica"
                )
                m = None
            if m and skip_settled and _dup_is_settled_earlier_debt(m, payload):
                m = None
            if m:
                return m

        # 2. fornecedor + numero do documento + valor (numero substancial).
        # IGNORA numero SINTETICO (PIX_/{tipo}_{ddmmaa}): ele colide entre boletos
        # distintos do mesmo fornecedor/valor/vencimento (ex.: parcelas com
        # vencimento defaultado p/ a data da extracao), causando falso-positivo de
        # duplicidade. So o numero PROPRIO do documento e chave confiavel aqui; o
        # codigo de barras distingue os demais (impressoes 1 e 3).
        invoice = str(payload.get("invoice_number") or "").strip()
        if len(invoice) >= 6 and not _is_synthetic_invoice_number(invoice):
            m = _find([
                supplier_clause,
                f"invoice_number=eq.{urllib.parse.quote(invoice, safe='')}",
                _eq_clause("amount", payload.get("amount")),
            ], select="id,due_date,barcode,processing_notes,nosso_numero,status_id")
            # GUARDA (2026-09-15 — nao regredir): desde que `invoice_number` de boleto e o
            # 'Nº do Documento' (e nao mais o nosso numero), parcelas de carne que repetem o
            # MESMO numero e o MESMO valor casariam aqui e a 2a parcela SUMIRIA em silencio.
            # Nossos numeros reais e DIFERENTES provam titulos distintos; sem nosso numero de
            # um dos lados, a impressao segue valendo como antes.
            if m and _distinct_nosso_numero(nosso, m.get("nosso_numero")):
                log.info(
                    "    [DEDUP-2] Nº de documento e valor iguais mas nosso numero diferente "
                    f"({nosso!r} x {m.get('nosso_numero')!r}) — titulos distintos, nao deduplica"
                )
                m = None
            if m and skip_settled and _dup_is_settled_earlier_debt(m, payload):
                m = None
            if m:
                return m

        # 🔴 Vencimento FIXADO (dia do recebimento) e fornecedor unico (Dr. Ricardo): valor +
        # vencimento deixa de provar "mesma divida". Processos distintos de mesmo valor chegados no
        # mesmo dia se fundiriam e a 2a conta SUMIRIA (2031/2032, R$ 153,23). Reenvio sem barcode
        # duplica de forma VISIVEL, o que e melhor que uma perda silenciosa. Vale tambem para
        # honorarios sem credor: sob a OTIMOTEX, servicos distintos de mesmo valor colidiriam.
        if payload.get(DUE_DATE_FIXED_KEY) or payload.get(SUPPLIER_UNIDENTIFIED_KEY):
            return None

        # 3. fornecedor + valor + vencimento — MESMA divida, INDEPENDENTE do tipo.
        # Regra de negocio: se fornecedor + valor + vencimento coincidem, e a mesma
        # conta a pagar (o tipo varia entre os documentos que a descrevem — 'boleto'
        # no PDF, 'fatura'/'outro'/'pix' no corpo). Exigir tipo igual deixava passar
        # duplicatas cross-e-mail em QUALQUER ordem de chegada (ids 7/176, 217/218,
        # 511/512). O document_type NAO entra mais na impressao 3.
        base3 = [supplier_clause,
                 _eq_clause("amount", payload.get("amount")),
                 _eq_clause("due_date", payload.get("due_date"))]
        # 🔴 O documento TINHA codigo de barras e ele foi DESCARTADO por não ser confiável
        # (auto-refutação ou DV no caminho visual) — vale a MESMA regra do barcode presente.
        # Sem isto, descartar o código de um boleto REAL o transformava, para a impressão 3,
        # em "documento sem linha digitável", que ela trata como nunca sendo um 2º pagável: o
        # boleto era fundido com o IRMÃO de mesmo valor e vencimento (parcela, guia) e a conta
        # sumia em silêncio — a mesma classe de perda que a isenção de carnê acabou de fechar.
        # A marca viaja em `processing_notes`, que atravessa o CSV (ver `barcode_was_discarded`).
        descartado = _barcode_was_discarded(payload.get("processing_notes"))
        if barcode or descartado:
            # NOVO doc tem codigo de barras: so casa candidatos SEM barcode. Barcode
            # presente e DIFERENTE = documento distinto (a impressao 1 ja teria casado
            # se fossem o mesmo) — assim boletos distintos de mesmo valor/vencimento
            # (parcelas, guias GNRE de R$ 399,03) NAO se fundem, cada um com sua linha
            # digitavel. O candidato sem barcode e a conta do corpo/notificacao da
            # mesma divida.
            m = _find(base3 + ["barcode=is.null"],
                      select="id,due_date,barcode,processing_notes,nosso_numero,invoice_number,status_id")
            # 🔴 ...a menos que o candidato TAMBEM tenha tido o codigo descartado: ai ele nao e
            # conta do corpo, e um BOLETO real — e barcode nulo deixa de separar os irmaos. Sem
            # este veto, dois boletos do mesmo lote (mesmo fornecedor, valor e vencimento, lidos
            # por Vision) se fundiam: o 2o nao era gravado e, se tinha codigo integro, o gravava
            # na conta do 1o (contas 1582/1583/1584, RAINHA MARIA, mesmo e-mail). O veto usa as
            # MESMAS provas de titulo distinto das impressoes 1b e 2; sem prova, a 2a via do
            # mesmo titulo continua casando, e nao nasce conta duplicada.
            if m and _barcode_was_discarded(m.get("processing_notes")) and (
                    _distinct_nosso_numero(nosso, m.get("nosso_numero"))
                    or not _same_title(
                        _own_document_number(payload.get("invoice_number"), nosso),
                        _own_document_number(m.get("invoice_number"), m.get("nosso_numero")))):
                log.info(
                    "    [DEDUP-3] candidato com codigo descartado e titulo distinto "
                    f"(conta {m.get('id')}) — boletos irmaos, nao deduplica"
                )
                return None
            return m
        # NOVO sem barcode (corpo / notificacao / reemissao): casa qualquer conta da
        # mesma divida (fornecedor+valor+vencimento), inclusive um boleto ja gravado
        # com barcode — o documento sem linha digitavel nunca e um 2o pagavel legitimo.
        return _find(base3)

    def resolve_supplier(self, payload: dict) -> int | None:
        """Resolve/cria o fornecedor via RPC resolve_supplier_for_account e devolve
        sk_supplier (surrogate key). Reusa a mesma logica antes embutida no trigger
        trg_fe_resolve_supplier (resolve_supplier_id por CNPJ->CPF->nome->e-mail->auto-insert
        + anexa o e-mail do remetente).

        TRES desfechos — confundir os dois ultimos foi o defeito das contas 895/1396:
          * int  → fornecedor resolvido ou criado;
          * None → a RPC recusou por NAO HAVER identificador (RAISE "nenhum identificador
                   valido") ou o Supabase esta indisponivel — resposta legitima; o chamador
                   segue para o fallback do pagador;
          * levanta SupplierResolutionError → a RPC FALHOU. Falha transitoria (rede, timeout,
            5xx) re-tenta antes; erro definitivo do banco (4xx) nao. 🔴 Antes TUDO virava None,
            e um 22001 do auto-insert gravava a conta sob o PAGADOR sem erro nenhum."""
        if not self._available:
            return None
        body = json.dumps({
            "p_cnpj":  payload.get("supplier_cnpj"),
            "p_cpf":   payload.get("supplier_cpf"),
            "p_name":  payload.get("supplier_name"),
            "p_email": payload.get("sender_email"),
        }).encode()
        # Faixa validada no USO: ATTEMPTS <= 0 pularia a RPC inteira (toda conta iria a /erros sem
        # chamada nenhuma) e BACKOFF negativo faria time.sleep levantar ValueError fora do contrato.
        attempts = max(1, SUPPLIER_RPC_ATTEMPTS)
        backoff = max(0.0, SUPPLIER_RPC_BACKOFF)
        last_err = None
        for attempt in range(1, attempts + 1):
            try:
                req = urllib.request.Request(
                    f"{self.base}/rest/v1/rpc/resolve_supplier_for_account",
                    data=body, headers=self.headers, method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read())  # RPC escalar → o proprio bigint
            except urllib.error.HTTPError as e:
                detail = _http_error_detail(e)
                if SUPPLIER_RPC_NO_IDENTIFIER_MARKER in detail:
                    log.info(f"    [FORNECEDOR] RPC sem identificador valido: {detail}")
                    return None
                last_err = f"HTTP {e.code}: {detail}"
                if e.code < HTTP_SERVER_ERROR_MIN:
                    break  # erro DEFINITIVO do banco — repetir devolveria o mesmo erro
            # http.client.HTTPException entra aqui porque IncompleteRead/BadStatusLine NAO herdam
            # de OSError: um corpo cortado escaparia do contrato e abortaria o e-mail inteiro.
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
                last_err = f"rede: {e}"
            except ValueError as e:
                raise SupplierResolutionError(
                    f"resposta ilegivel da RPC de fornecedor: {e}") from e
            if attempt < attempts:
                time.sleep(backoff * attempt)
        raise SupplierResolutionError(f"RPC de fornecedor falhou: {last_err}")

    def find_supplier_by_email(self, email: str | None) -> int | None:
        """Fornecedor JA CADASTRADO e ATIVO cujo email/email2/email3/email4 casa `email`
        (RPC find_supplier_by_email, migration 134).

        🔴 CONSULTA PURA — NUNCA cria fornecedor. E' exatamente isto que a separa de
        `resolve_supplier`, cuja RPC termina em auto-insert. Usada para o remetente
        ORIGINAL de um bloco encaminhado no corpo, um sinal FRACO (diz quem MANDOU o
        documento, nao quem RECEBE o pagamento): ele pode identificar um cadastro
        curado, jamais criar um.

        A comparacao (lower/trim, e-mail interno e de plataforma barrados) vive na RPC,
        nao aqui — uma 2a copia da regra em Python divergiria da do banco no primeiro
        ajuste, sem erro nenhum.

        Devolve sk_supplier ou None (nao cadastrado, e-mail interno/plataforma, RPC
        ausente ou falha de rede). Em duvida NAO atribui: o chamador segue para os
        fallbacks que ja existiam."""
        if not self._available or not email:
            return None
        body = json.dumps({"p_email": email}).encode()
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/rpc/find_supplier_by_email",
                data=body, headers=self.headers, method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read()) or None  # RPC escalar → o proprio bigint
        except Exception as e:
            log.warning(f"Falha ao consultar fornecedor por e-mail encaminhado (RPC): {e}")
            return None

    def find_supplier_by_cpf(self, cpf: str | None) -> "list[dict] | None":
        """Cadastros cujo `cpf` e `cpf` (ativos OU removidos), com nome e `deleted_at`.

        🔴 CONSULTA PURA, como find_supplier_by_email: nunca cria nem enriquece fornecedor. Traz
        tambem os removidos porque o passo de CPF da RPC NAO filtra deleted_at: o chamador
        precisa ver o mesmo conjunto que a RPC ve. Devolve None (nunca lista vazia) em falha de
        rede depois de uma nova tentativa — o chamador trata None como "nao confirmado"."""
        digits = re.sub(r"\D", "", str(cpf or ""))
        if not self._available or len(digits) != 11:
            return None
        url = (f"{self.base}/rest/v1/supplier?select=sk_supplier,legal_name,trade_name,deleted_at"
               f"&cpf=eq.{digits}&limit=3")
        for attempt in (1, 2):
            try:
                req = urllib.request.Request(url, headers=self.headers)
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read())
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                log.warning(f"Falha ao consultar fornecedor por CPF (tentativa {attempt}/2): {e}")
                if attempt == 1:
                    time.sleep(1)
            except Exception:
                log.exception("Erro inesperado ao consultar fornecedor por CPF")
                return None
        return None

    def find_supplier_by_cnpj(self, cnpj: str | None) -> "dict | None":
        """Fornecedor ATIVO de `cnpj` com seus e-mails cadastrados, ou None.

        🔴 CONSULTA PURA, como find_supplier_by_email/cpf: nunca cria nem enriquece cadastro.
        Devolve {'sk_supplier', 'emails': [...]}. None = nao cadastrado OU falha de rede apos uma
        nova tentativa — o chamador trata os dois como "nao confirmado" e NAO grava conta."""
        digits = re.sub(r"\D", "", str(cnpj or ""))
        if not self._available or len(digits) != 14:
            return None
        url = (f"{self.base}/rest/v1/supplier?select=sk_supplier,email,email2,email3,email4"
               f"&cnpj=eq.{digits}&deleted_at=is.null&limit=2")
        for attempt in (1, 2):
            try:
                req = urllib.request.Request(url, headers=self.headers)
                with urllib.request.urlopen(req, timeout=10) as r:
                    rows = json.loads(r.read())
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                log.warning(f"Falha ao consultar fornecedor por CNPJ (tentativa {attempt}/2): {e}")
                if attempt == 1:
                    time.sleep(1)
            except Exception:
                log.exception("Erro inesperado ao consultar fornecedor por CNPJ")
                return None
        else:
            return None
        if len(rows) != 1:   # 0 = nao cadastrado; 2+ = ambiguo — em duvida, nao atribui
            return None
        row = rows[0]
        return {"sk_supplier": row["sk_supplier"],
                "emails": [row.get(k) for k in ("email", "email2", "email3", "email4") if row.get(k)]}

    def find_account_by_document(self, sk_supplier: int, document_type: str,
                                 invoice_numbers: "list[str]") -> "dict | None":
        """Conta do fornecedor com o MESMO documento fiscal (tipo + numero), ou None.

        Chave propria da regra ALURA, INDEPENDENTE do valor: a dedup generica (impressao 3:
        fornecedor + valor + vencimento) poderia fundir a NF de produto com a NF de servico de
        um mes em que os dois valores coincidissem. Cancelada (status 9) conta como existente —
        o operador a cancelou de proposito, e recriar a conta desfaria essa decisao.

        🔴 FAIL-CLOSED: esgotadas as tentativas, LEVANTA em vez de devolver None. Aqui "nao sei"
        nao pode virar "nao existe" — o e-mail chega em duplicidade (2 envios em 2 s), e uma
        falha de rede gravaria as duas contas outra vez."""
        names = ",".join(urllib.parse.quote(f'"{n}"', safe='"') for n in dict.fromkeys(invoice_numbers) if n)
        if not self._available or not names:
            raise RuntimeError("consulta de duplicidade indisponivel")
        url = (f"{self.base}/rest/v1/financial_account_control?select=id,status_id,invoice_number"
               f"&sk_supplier=eq.{int(sk_supplier)}&document_type=eq.{urllib.parse.quote(document_type, safe='')}"
               f"&invoice_number=in.({names})&limit=1")
        last_err = None
        for attempt in range(1, DUP_QUERY_ATTEMPTS + 1):
            try:
                req = urllib.request.Request(url, headers=self.headers)
                with urllib.request.urlopen(req, timeout=5) as r:
                    rows = json.loads(r.read())
                return rows[0] if rows else None
            except Exception as e:
                last_err = e
                if attempt < DUP_QUERY_ATTEMPTS:
                    time.sleep(DUP_QUERY_BACKOFF * attempt)
        raise RuntimeError(f"consulta de duplicidade falhou apos {DUP_QUERY_ATTEMPTS} tentativas: {last_err}")

    def find_honorarios_supplier_by_name(self, name: str | None) -> int | None:
        """Fornecedor ATIVO de razao social ou nome fantasia iniciados por `name`.

        Com varios candidatos, decide o UNICO que ja tem conta de honorarios: "Wesley" casa o
        consultor (sk 1188, 22 contas de honorarios) e um funcionario (sk 1352, nenhuma).

        🔴 CONSULTA PURA, como find_supplier_by_email: nunca cria fornecedor. Empate, teto de
        candidatos ou falha de rede devolvem None: em duvida nao atribui. So letras, digitos,
        espaco, ponto e hifen chegam ao filtro: virgula e parenteses mudariam a expressao."""
        if not self._available or not name or not _SAFE_SUPPLIER_PREFIX_RE.fullmatch(name):
            return None
        prefix = urllib.parse.quote(f"{name}*", safe="*")
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/supplier?select=sk_supplier&deleted_at=is.null"
                f"&or=(legal_name.ilike.{prefix},trade_name.ilike.{prefix})"
                f"&limit={_HONORARIOS_MAX_CANDIDATES + 1}",
                headers=self.headers,
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                candidates = [row["sk_supplier"] for row in json.loads(r.read())]
            if len(candidates) <= 1:
                return candidates[0] if candidates else None
            if len(candidates) > _HONORARIOS_MAX_CANDIDATES:
                return None
            sks = ",".join(str(sk) for sk in candidates)
            doc_type = urllib.parse.quote(HONORARIOS_KEYWORD)
            req = urllib.request.Request(
                f"{self.base}/rest/v1/financial_account_control?select=sk_supplier"
                f"&document_type=eq.{doc_type}&sk_supplier=in.({sks})",
                headers=self.headers,
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                with_history = {row["sk_supplier"] for row in json.loads(r.read())}
            return with_history.pop() if len(with_history) == 1 else None
        except Exception as e:
            log.warning(f"Falha ao consultar fornecedor de honorarios por nome: {e}")
            return None

    def resolve_user(self, sender_email: str | None) -> str | None:
        """Resolve o UUID do usuario dono da conta a partir do e-mail do remetente,
        via RPC resolve_user_for_account (migration 076). A RPC ja devolve o usuario-
        SENTINELA (financeiro@otimotex.com.br desde a migration 110; era teste@otimotex.com.br)
        quando o e-mail nao casa nenhum usuario — mantem 100% do relacionamento. Em erro/sem
        e-mail retorna None (o DEFAULT da coluna created_by assume o mesmo sentinela).

        NAO ha UUID embutido aqui, e e' deliberado: o fallback vive na RPC e no DEFAULT da
        coluna, do lado do banco. Trocar a identidade do sentinela e' migration, sem deploy
        do pipeline.

        CACHEADO por e-mail (case-insensitive) dentro da instancia: a mesma caixa repete
        muito o remetente, e o resultado nao muda durante um run. Sem o cache, cada conta
        gravada pagaria uma RPC — e o vinculo do anexo (register_attachment) pagaria outra.
        Cache lazy (getattr): a classe tambem e instanciada via __new__ nos testes, sem __init__.
        """
        if not self._available or not sender_email:
            return None
        cache = getattr(self, "_user_cache", None)
        if cache is None:
            cache = {}
            self._user_cache = cache
        key = sender_email.strip().lower()
        if key in cache:
            return cache[key]
        body = json.dumps({"p_email": sender_email}).encode()
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/rpc/resolve_user_for_account",
                data=body, headers=self.headers, method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                owner = json.loads(r.read())  # RPC escalar → UUID (str)
        except Exception as e:
            log.warning(f"Falha ao resolver usuario dono (RPC): {e}")
            return None   # NAO cacheia a falha: o proximo e-mail tenta de novo
        cache[key] = owner
        return owner

    def supplier_defaults(self, sk_supplier: int) -> tuple[int, int]:
        """Le a classificacao contabil DEFAULT do fornecedor (migration 052) para
        pre-preencher a conta na extracao. Retorna (cost_center_id, chart_account_id);
        (0, 0) em ausencia/erro (sentinela 'nao informado')."""
        if not self._available or not sk_supplier:
            return (0, 0)
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/supplier"
                f"?sk_supplier=eq.{int(sk_supplier)}"
                f"&select=cost_center_id,chart_account_id&limit=1",
                headers=self.headers,
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.loads(r.read())
            if not rows:
                return (0, 0)
            row = rows[0]
            return (int(row.get("cost_center_id") or 0), int(row.get("chart_account_id") or 0))
        except Exception as e:
            log.warning(f"Falha ao ler classificacao do fornecedor {sk_supplier}: {e}")
            return (0, 0)

    def update_financial(self, record_id, fields: dict, nullable: "tuple[str, ...]" = ()) -> bool:
        """PATCH de uma conta existente — ex.: atualizar vencimento/boleto de uma
        guia reemitida para os dados de pagamento mais recentes. Ignora campos None.

        `nullable`: campos que DEVEM ir como null. Sem isto, limpar `processing_notes` (a
        marca de vencimento presumido era a unica nota) seria descartado em silencio."""
        if not self._available:
            return False
        clean = {k: v for k, v in fields.items() if k in nullable or v not in (None, "")}
        if not clean:
            return False
        try:
            data = json.dumps(clean).encode()
            req = urllib.request.Request(
                f"{self.base}/rest/v1/financial_account_control?id=eq.{record_id}",
                data=data,
                headers={**self.headers, "Prefer": _PREFER_MINIMAL},
                method="PATCH",
            )
            urllib.request.urlopen(req, timeout=10)
            return True
        except urllib.error.HTTPError as e:
            log.exception(f"Falha ao atualizar conta {record_id}: {e.code} {e.read().decode(errors='replace')[:150]}")
            return False
        except Exception as e:
            log.exception(f"Falha ao atualizar conta {record_id}: {e}")
            return False

    def open_accounts_for_reminder(self, sk_supplier) -> "list[dict] | None":
        """Contas EM ABERTO (status_id 1,2,3) do fornecedor, com os campos que decidem se um
        LEMBRETE de vencimento as corrige (`select_reminder_target`).

        None em falha de rede OU teto atingido — o chamador NAO atualiza em duvida. 🔴 O
        PostgREST corta a lista com HTTP 200; decidir "candidato unico" sobre um subconjunto
        truncado atualizaria a conta errada sem erro nenhum. Por isso pede TETO + 1 linhas e
        recusa a resposta que o ultrapassa."""
        if not self._available or not sk_supplier:
            return None
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/financial_account_control"
                f"?sk_supplier=eq.{int(sk_supplier)}&status_id=in.(1,2,3)"
                "&select=id,due_date,issue_date,amount,amount_charged,processing_notes"
                f"&order=id.asc&limit={REMINDER_CANDIDATES_LIMIT + 1}",
                headers=self.headers,
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.loads(r.read())
        except Exception as e:
            log.warning(f"Falha ao ler contas em aberto do fornecedor {sk_supplier} "
                        f"para lembrete de vencimento: {e}")
            return None
        if not isinstance(rows, list):
            log.warning(f"Resposta inesperada ao ler contas do fornecedor {sk_supplier}: "
                        f"{type(rows).__name__}")
            return None
        if len(rows) > REMINDER_CANDIDATES_LIMIT:
            log.warning(f"Fornecedor {sk_supplier} tem mais de {REMINDER_CANDIDATES_LIMIT} "
                        "contas em aberto — lembrete de vencimento NAO aplicado (lista truncada)")
            return None
        return rows

    def update_due_date_from_reminder(self, account_id, expected_due, new_due, notes) -> bool:
        """PATCH do vencimento de UMA conta, CONDICIONADO ao estado lido na selecao: mesmo
        `due_date` e ainda em aberto. Se a conta foi editada entre a leitura e a escrita, o
        PATCH casa 0 linhas e nada e sobrescrito.

        🔴 `return=representation` e o que prova a escrita: HTTP 200 com lista VAZIA nao e
        sucesso (o filtro nao casou). Com `return=minimal` as duas situacoes seriam iguais."""
        if not self._available or not account_id or not expected_due or not new_due:
            return False
        query = (f"?id=eq.{int(account_id)}&status_id=in.(1,2,3)"
                 f"&due_date=eq.{urllib.parse.quote(str(expected_due)[:10])}")
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/financial_account_control{query}",
                data=json.dumps({"due_date": new_due, "processing_notes": notes}).encode(),
                headers={**self.headers, "Prefer": "return=representation"},
                method="PATCH",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.loads(r.read())
            return isinstance(rows, list) and len(rows) == 1
        except urllib.error.HTTPError as e:
            log.exception(f"Falha ao atualizar vencimento da conta {account_id} por lembrete: "
                          f"{e.code} {e.read().decode(errors='replace')[:150]}")
            return False
        except Exception:
            log.exception(f"Falha ao atualizar vencimento da conta {account_id} por lembrete")
            return False

    def update_supplier_classification(self, sk_supplier, cost_center_id, chart_account_id) -> bool:
        """Write-back da classificacao contabil no cadastro do fornecedor (PATCH supplier).
        Equivalente Python do TS setSupplierClassification. Best-effort: falha NAO derruba a
        gravacao da conta. O chamador (apply_forced_classification) ja garante a excecao da
        OTIMOTEX (sk=1); aqui so validamos disponibilidade e sk.
        NOTA: fornecedor de FUNCIONARIO (trade_name com 'funcionario') e mantido em 0 pela
        trigger trg_supplier_no_funcionario_classification (migration 070) — este write-back
        vira no-op para eles (a despesa de funcionario varia por conta, sem default no cadastro)."""
        if not self._available or not sk_supplier:
            return False
        try:
            data = json.dumps({
                "cost_center_id":  int(cost_center_id),
                "chart_account_id": int(chart_account_id),
            }).encode()
            req = urllib.request.Request(
                f"{self.base}/rest/v1/supplier?sk_supplier=eq.{int(sk_supplier)}",
                data=data,
                headers={**self.headers, "Prefer": _PREFER_MINIMAL},
                method="PATCH",
            )
            urllib.request.urlopen(req, timeout=10)
            return True
        except urllib.error.HTTPError as e:
            log.warning(f"Falha no write-back de classificacao do fornecedor {sk_supplier}: "
                        f"{e.code} {e.read().decode(errors='replace')[:150]}")
            return False
        except Exception as e:
            log.warning(f"Falha no write-back de classificacao do fornecedor {sk_supplier}: {e}")
            return False

    def update_supplier_contact(self, sk_supplier, pix=None, phone=None, whatsapp=None) -> bool:
        """Write-back de contato (chave PIX / telefone / WhatsApp) no cadastro do
        fornecedor (PATCH supplier). Logica de 2 slots (mesma do trigger
        _add_supplier_email, migration 028): o 2o slot so recebe quando o 1o ja esta
        preenchido e e diferente. Best-effort — falha NAO derruba a gravacao da conta.
        Pula a OTIMOTEX (sk=1). `phone` e a tupla (ddd, fone)."""
        if not self._available or not sk_supplier or sk_supplier == OTIMOTEX_SK_SUPPLIER:
            return False
        if not (pix or phone or whatsapp):
            return False
        try:
            req = urllib.request.Request(
                f"{self.base}/rest/v1/supplier?sk_supplier=eq.{int(sk_supplier)}"
                "&select=pix_key1,pix_key2,phone_ddd1,phone1,phone_ddd2,phone2,"
                "whatsapp1,whatsapp2&limit=1",
                headers=self.headers,
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.loads(r.read())
            if not rows:
                return False
            row = rows[0]
            updates: dict = {}
            if pix:
                updates.update(_contact_slot_update(
                    row.get("pix_key1"), row.get("pix_key2"), "pix_key1", "pix_key2", pix))
            if whatsapp:
                updates.update(_contact_slot_update(
                    row.get("whatsapp1"), row.get("whatsapp2"), "whatsapp1", "whatsapp2", whatsapp))
            if phone:
                updates.update(_phone_slot_update(row, phone[0], phone[1]))
            if not updates:
                return False
            data = json.dumps(updates).encode()
            req = urllib.request.Request(
                f"{self.base}/rest/v1/supplier?sk_supplier=eq.{int(sk_supplier)}",
                data=data,
                headers={**self.headers, "Prefer": _PREFER_MINIMAL},
                method="PATCH",
            )
            urllib.request.urlopen(req, timeout=10)
            return True
        except urllib.error.HTTPError as e:
            log.warning(f"Falha no write-back de contato do fornecedor {sk_supplier}: "
                        f"{e.code} {e.read().decode(errors='replace')[:150]}")
            return False
        except Exception as e:
            log.warning(f"Falha no write-back de contato do fornecedor {sk_supplier}: {e}")
            return False

    def classification_for_account_code(self, account_code: str) -> tuple[int, int]:
        """Resolve (cost_center_id, chart_account_id) da linha de financial_chart_of_account
        com o `account_code` informado (regra DAM/DUAM: classificacao vem do plano 4.1.06).
        Retorna a classificacao PROPRIA daquela linha (seu cost_center_id + seu chart_account_id,
        que e a PK/id do plano). (0, 0) quando indisponivel/ausente. Cacheado por codigo."""
        cache = getattr(self, "_chart_code_cache", None)
        if cache is None:
            cache = self._chart_code_cache = {}
        if account_code in cache:
            return cache[account_code]

        result = (0, 0)
        if self._available:
            try:
                code = urllib.parse.quote(account_code, safe="")
                req = urllib.request.Request(
                    f"{self.base}/rest/v1/financial_chart_of_account"
                    f"?account_code=eq.{code}&select=chart_account_id,cost_center_id&limit=1",
                    headers=self.headers,
                )
                rows = json.loads(urllib.request.urlopen(req, timeout=10).read())
                if rows:
                    row = rows[0]
                    result = (int(row.get("cost_center_id") or 0),
                              int(row.get("chart_account_id") or 0))
            except Exception as e:
                log.warning(f"Falha ao resolver classificacao do plano {account_code!r}: {e}")
        cache[account_code] = result
        return result

    def load_known_ids(self) -> set:
        """Carrega todos os message_id de email_control em um set local.

        Substitui N chamadas individuais is_processed() por uma única consulta,
        eliminando a latência por e-mail no loop principal de deduplicação.

        🔴 `order=id.asc` torna a paginação DETERMINÍSTICA. Sem ORDER BY o PostgREST não
        garante a mesma ordem entre as páginas, e o offset puro pode PULAR linhas: um e-mail
        já registrado some do conjunto, parece novo e é extraído de novo (as contas casam
        por dedup e o status dele vira `duplicidade`). Mesma lição de `scripts/supabase_rest`.
        """
        if not self._available:
            return set()
        all_ids, offset, chunk = set(), 0, 1000
        try:
            while True:
                req = urllib.request.Request(
                    f"{self.base}/rest/v1/email_control"
                    f"?select=message_id&order=id.asc&limit={chunk}&offset={offset}",
                    headers=self.headers,
                )
                with urllib.request.urlopen(req, timeout=15) as r:
                    rows = json.loads(r.read())
                all_ids.update(row["message_id"] for row in rows if row.get("message_id"))
                if len(rows) < chunk:
                    break
                offset += chunk
            return all_ids
        except Exception as e:
            log.warning(f"Falha ao carregar IDs em lote: {e}")
            return set()

    @staticmethod
    def _derive_status(rec: dict) -> str:
        # email_control.status (CHECK migration 022). Fallback quando process_message
        # nao definiu o status explicitamente (ex.: caminho de excecao).
        if rec.get("notes") and "erro" in str(rec.get("notes", "")).lower():
            return "falha"
        if rec.get("pdf_extracted"):
            return "extraído" if rec.get("has_attachment") else "recebido"
        if rec.get("attachment_saved"):
            return "pendente"
        return "falha"



# ---------------------------------------------------------------------------
# Helpers de decodificação e utilitários
# ---------------------------------------------------------------------------
def decode_str(value: str) -> str:
    if not value: return ""
    parts = decode_header(value)
    result = []
    for part, enc in parts:
        if isinstance(part, bytes):
            try:
                result.append(part.decode(enc or "utf-8", errors="replace"))
            except LookupError:
                # Charset desconhecido (ex: "unknown-8bit") — fallback para latin-1
                result.append(part.decode("latin-1", errors="replace"))
        else:
            result.append(str(part))
    return " ".join(result).strip()


def _decode_body_part(part) -> str:
    """Decodifica uma parte do corpo. Charset ausente ou que nao bate cai no cp1252, o usual aqui:
    com errors="replace", "honorários" em latin-1 virava "honor?rios" e nenhuma regra por texto casava."""
    raw = part.get_payload(decode=True)
    try:
        return raw.decode(part.get_content_charset() or "utf-8")
    except (UnicodeDecodeError, LookupError):
        return raw.decode("cp1252", errors="replace")


def get_body_text(msg) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            cd = str(part.get("Content-Disposition", ""))
            if ct == "text/plain" and "attachment" not in cd:
                try:
                    body += _decode_body_part(part)
                except Exception:
                    pass
    else:
        if msg.get_content_type() == "text/plain":
            try:
                body = _decode_body_part(msg)
            except Exception:
                pass
    return body.strip()


def get_body_html(msg) -> str:
    """Extrai a parte HTML do e-mail para busca de links."""
    html = ""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            cd = str(part.get("Content-Disposition", ""))
            if ct == "text/html" and "attachment" not in cd:
                try:
                    html += _decode_body_part(part)
                except Exception:
                    pass
    else:
        if msg.get_content_type() == "text/html":
            try:
                html = _decode_body_part(msg)
            except Exception:
                pass
    return html


# Texto plano que NAO e conteudo: apenas avisa que a mensagem esta em HTML. Quem manda
# assim e o multipart/alternative cujo text/plain e so um aviso (ex.: a plataforma SSW,
# que envia "O conteudo deste e-mail esta somente disponivel em HTML" — 55 chars).
# Casa nos DOIS sentidos: o aviso tanto vem como "... disponivel em HTML" quanto como
# "enable HTML to view this email".
_PLACEHOLDER_BODY_RE = re.compile(
    r"\bhtml\b[^\n]{0,40}(?:dispon|visualiz|view|habilit|enable|suporte|support|leia|read)"
    r"|(?:dispon|visualiz|view|habilit|enable|somente|apenas|only|unicamente)[^\n]{0,40}\bhtml\b",
    re.IGNORECASE,
)
# Teto de tamanho: o aviso e UMA frase curta. Sem isso, um corpo real que mencione HTML
# (ex.: uma fatura de agencia web) seria descartado e o e-mail perderia o proprio texto.
_PLACEHOLDER_BODY_MAX_CHARS = 200


def _plain_body_is_placeholder(text: "str | None") -> bool:
    """O texto plano e apenas um aviso de "conteudo em HTML"?

    Serve para decidir se vale cair no HTML. NAO basta testar `if not body_text`: o aviso
    e uma string NAO-vazia, entao o fallback antigo nunca disparava para esses e-mails —
    e o corpo real (que traz o CEDENTE da fatura, entre outros dados) nunca era lido.

    Conservador de proposito: exige o padrao do aviso E um texto curto. Corpo curto e
    LEGITIMO e a norma neste projeto ("FORNECEDOR X / VALOR / VENCIMENTO" cabe em 90
    chars), logo um criterio por tamanho sozinho descartaria conteudo bom.

    >>> _plain_body_is_placeholder("O conteudo deste e-mail esta somente disponivel em HTML")
    True
    >>> _plain_body_is_placeholder("FORNECEDOR HORAS EXTRAS\\n\\nVALOR R$ 9.864,00")
    False
    """
    if not text:
        return False
    limpo = text.strip()
    if not limpo or len(limpo) > _PLACEHOLDER_BODY_MAX_CHARS:
        return False
    return bool(_PLACEHOLDER_BODY_RE.search(_ns_body(limpo)))


def _html_to_text(html: str) -> str:
    """Converte HTML em texto plano para a extracao de corpo de e-mails SO-HTML
    (ex.: Correios), onde get_body_text() volta vazio. Remove script/style, troca
    quebras de bloco por '\\n', tira as demais tags, desescapa entidades e colapsa
    espacos — preservando rotulos como 'Fatura nº: 3918439' e 'R$ 1.530,47'."""
    if not html:
        return ""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table)>", "\n", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_unescape(text)
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


# Remetente (dominio) -> nome de fornecedor conhecido. Usado na extracao de corpo
# quando NAO ha rotulo ("Fornecedor:") nem CNPJ/CPF: para esses remetentes o nome
# real e estavel e o corpo nao o traz. Ex.: Correios envia de
# noreply_componentes@correios.com.br e o corpo so diz "Email Correios".
_SENDER_SUPPLIER_MAP = {"correios.com.br": "Correios"}


def _supplier_from_sender(sender_email: str | None) -> "str | None":
    """Nome de fornecedor conhecido a partir do dominio do remetente, ou None."""
    domain = (sender_email or "").split("@")[-1].lower().strip()
    if not domain:
        return None
    for known, name in _SENDER_SUPPLIER_MAP.items():
        if domain == known or domain.endswith("." + known):
            return name
    return None


# Assunto como ULTIMO recurso para o nome do fornecedor/favorecido.
# E-mails internos de pagamento ("PAGAMENTO BOLETO HYOSUNG 181063-3",
# "PAGAMENTO PIX FULANO") nomeiam o favorecido no assunto, mas o anexo/imagem
# nem sempre traz nome/CNPJ/CPF e o remetente interno (@otimotex/@lebianco) e
# BLOQUEADO como fornecedor (migration 046) — sem este fallback a conta (com
# valor e codigo de barras) era PERDIDA como db_erro. Remove prefixos de
# encaminhamento (ENC:/RES:/RE:/FWD:), as palavras de ACAO de pagamento e a
# cauda de numero de documento, devolvendo o nome do favorecido.
_SUBJECT_FWD_PREFIX_RE = re.compile(
    r"^\s*(?:enc|res|re|fw|fwd|encaminhar|encaminhado)\s*[:.]\s*", re.IGNORECASE)
_SUBJECT_PAYMENT_PREFIX_RE = re.compile(
    r"^(?:\s*(?:pagamento|pagar|pgto|pgmto|boleto|bol|pix|ted|doc|"
    r"transfer[eê]ncia|dep[oó]sito|fatura|guia|t[ií]tulo|cobran[cç]a|"
    r"comprovante|recibo)\b[ \t.:\-/]*)+",
    re.IGNORECASE)
# Cauda de numero de documento ("181063-3", "Nº 12345", "- 998407913").
_SUBJECT_DOCNUM_TAIL_RE = re.compile(
    r"[ \t]*[-–—]?[ \t]*(?:n[º°o.]?\s*)?\d[\d.\-/_]*\s*$", re.IGNORECASE)

# Siglas de razao social brasileira. Servem de ANCORA para achar o nome do
# fornecedor no assunto quando a extracao nao trouxe nome/CNPJ/CPF: a razao social
# quase sempre TERMINA numa dessas formas (o usuario pediu LTDA explicitamente; as
# demais sao formas societarias comuns). Casam como palavra inteira, sem acento/caixa.
# 'ME'/'SA' isolados (sem separador) ficam de fora — ruidosos demais.
_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:ltda|eireli|epp|mei)\b\.?"   # LTDA / EIRELI / EPP / MEI (+ ponto opcional)
    r"|\bs\s*[./]\s*a\b\.?",            # S/A, S.A, S.A. (formas com separador)
    re.IGNORECASE)
# Separadores que quebram o assunto em segmentos — o nome esta no segmento da sigla
# (o prefixo "FATURAMENTO --" / "ENC:" fica em outro segmento). Hifen SIMPLES nao
# separa (nomes usam hifen); virgula tambem nao (pode compor razao social).
_SUBJECT_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:-{2,}|[–—|:])\s*")
# Ruido de assunto de faturamento/cobranca removido do inicio do nome quando ele
# NAO foi isolado por um separador ("FATURAMENTO ACME LTDA" -> "ACME LTDA").
_SUBJECT_NOISE_PREFIX_RE = re.compile(
    r"^(?:\s*(?:faturamento|faturas|financeiro|cobran[cç]a)\b[ \t.:\-/]*)+",
    re.IGNORECASE)
# Conectivos que NUNCA iniciam uma razao social: o que resta do assunto comecando por
# eles e a continuacao da frase, nao um nome ("Boleto REFERENTE a assinatura ..." —
# conta 694). Guarda de _supplier_name_from_subject contra criar fornecedor-lixo.
# "de/da/do" ficam DE FORA de proposito: iniciam nomes reais ("DE NADAI ALIMENTACAO").
_SUBJECT_NON_NAME_START_RE = re.compile(
    r"^(?:referente|refer\.?|ref\.?|relativ[oa]|sobre|conforme|acerca)\b",
    re.IGNORECASE)


def _norm_term(s: str | None) -> str:
    """Normaliza (NFD strip de acentos + lowercase) para comparar termos."""
    return unicodedata.normalize("NFD", s or "").encode("ascii", "ignore").decode().lower()


# Termos que NUNCA sao fornecedor — TIPOS DE DOCUMENTO + TIPOS DE PAGAMENTO (e os
# acronimos de tributo). Um e-mail interno "ENC: GUIA GNRE" reduzia para "GNRE"
# (um tipo de documento) e virava fornecedor — errado. A lista espelha o CHECK de
# document_type (+ keywords de tributo de WORD_KEYWORDS / _DOC_TYPE_NORM) e os
# PAYMENT_METHODS do @sheild/shared. Tudo normalizado (sem acento, minusculo).
_NON_SUPPLIER_TERMS = frozenset(_norm_term(t) for t in {
    # tipos de documento (CHECK + sinonimos de extracao)
    "boleto", "cte", "ct-e", "nfe", "nf-e", "nfse", "nfs-e", "nota fiscal",
    "tributo", "seguro", "recibo", "contrato", "fatura", "fechamento",
    "cobranca", "cobrança", "outro", "outros", "honorario", "honorarios",
    "honorário", "honorários", "container", "conteiner", "contêiner",
    "conhecimento de transporte", "dacte", "guia", "cambio", "câmbio",
    "conta de agua", "conta de água", "conta de luz",
    "conta de telefone", "internet", "conta de telefone / internet",
    # acronimos de tributo / guias
    "dar", "darf", "gps", "das", "simples nacional", "simei", "gru", "dae", "dare",
    "gnre", "ipva", "iptu", "dam", "duam", "dam / duam", "iss", "itbi", "gare",
    "multa", "penalidade",
    # tipos de pagamento (PAYMENT_METHODS)
    "pix", "ted", "doc", "cartao", "cartão", "deposito", "depósito",
    "duplicata", "bancario", "bancário", "carteira", "vale", "credito",
    "crédito", "debito", "débito", "dinheiro", "transferencia", "transferência",
    "cheque",
})


# ROTULOS DE CAMPO de um bloco de dados cadastrais — cabecalho de coluna, nunca valor. A
# Efi passou a enviar "Dados do emissor" como TABELA ("Nome | Telefone" na 1a linha, os
# valores na 2a); achatada pelo webmail, o rotulo "Nome" ficava logo abaixo do titulo do
# bloco e virava o fornecedor — cadastro-lixo sk 1319 "Nome", contas 766 (07/2026) e 1685
# (09/2026). FONTE UNICA: alimenta o regex do bloco (_BODY_ISSUER_RE, que PULA estas linhas)
# e a guarda _is_non_supplier_term (que as recusa em QUALQUER caminho). Comparacao EXATA —
# "Empresa Nome Ltda" continua valida. Grafia sem acento e minuscula; o regex e gerado por
# _accent_tolerant_pattern.
_FIELD_LABEL_TERMS = (
    "nome", "nome fantasia", "razao social", "telefone", "celular", "whatsapp", "contato",
    "e-mail", "email", "site", "endereco", "cnpj", "cpf", "cnpj/cpf", "cpf/cnpj",
    "fornecedor", "emissor", "beneficiario", "cedente", "sacador", "favorecido", "empresa",
)
_FIELD_LABEL_SET = frozenset(_norm_term(t) for t in _FIELD_LABEL_TERMS)

# Vogal/cedilha sem acento -> classe que aceita as formas acentuadas (pt-BR).
_ACCENT_CLASSES = {"a": "[aáàâã]", "e": "[eéê]", "i": "[ií]", "o": "[oóôõ]", "u": "[uúü]",
                   "c": "[cç]"}


def _accent_tolerant_pattern(term: str) -> str:
    """Padrao regex que casa `term` (grafado sem acento) com ou sem acento e com espacos
    variaveis — "razao social" casa "Razão  Social". Usar com re.IGNORECASE."""
    parts = []
    for ch in term:
        if ch.isspace():
            parts.append(r"\s+")
        else:
            parts.append(_ACCENT_CLASSES.get(ch, re.escape(ch)))
    return "".join(parts)


def _is_non_supplier_term(name: str | None) -> bool:
    """True quando `name` E, no todo, um tipo de documento/pagamento (ex.: 'GNRE',
    'Boleto', 'PIX', 'DARF SP') ou um ROTULO DE CAMPO ('Nome', 'Telefone' — ver
    _FIELD_LABEL_TERMS) — robustez para nao cadastrar um TIPO ou um cabecalho como
    fornecedor. NAO rejeita nomes que apenas CONTÊM a palavra ('Porto Seguro',
    'Vale Fertilizantes' permanecem fornecedores validos)."""
    n = re.sub(r"\s+", " ", _norm_term(name)).strip(" .-/:")
    if not n:
        return False
    if n in _NON_SUPPLIER_TERMS or n in _FIELD_LABEL_SET:
        return True
    # acronimo isolado + ruido (UF de 2 letras / numero solto): "gnre mg", "darf sp".
    core = [t for t in re.split(r"[\s/]+", n) if t and not t.isdigit() and len(t) > 2]
    return len(core) == 1 and core[0] in _NON_SUPPLIER_TERMS


# Siglas societarias removidas do FIM da razao social antes de comparar: "Textil E
# Confeccoes Otimotex Ltda" e "TEXTIL E CONFECCOES OTIMOTEX" sao a mesma pessoa juridica.
# "S.A."/"S/A" viram os tokens "s" + "a" e sao tratados a parte.
_COMPANY_NAME_SUFFIX_TOKENS = frozenset({"ltda", "me", "mei", "epp", "eireli", "sa"})


def _normalize_company_name(name: str | None) -> str:
    """Razao social em forma COMPARAVEL: sem acento, minuscula, pontuacao vira espaco e sem
    sigla societaria no fim. '' quando nao sobra nada (nunca casa)."""
    tokens = re.sub(r"[^a-z0-9]+", " ", _strip_accents_lower(str(name or ""))).split()
    while tokens:
        if tokens[-1] in _COMPANY_NAME_SUFFIX_TOKENS:
            tokens.pop()
        elif tokens[-2:] == ["s", "a"]:
            del tokens[-2:]
        else:
            break
    return " ".join(tokens)


def _company_legal_names_from_rows(rows) -> "set[str]":
    """Razoes sociais normalizadas das linhas de `company`; linha malformada ou vazia e ignorada."""
    names = (_normalize_company_name(row.get("legal_name"))
             for row in (rows or []) if isinstance(row, dict))
    return {name for name in names if name}


# Tamanho minimo de um token de MARCA: descarta "le", "de", "e" e siglas curtas, que aparecem na
# razao social e no fantasia sem identificar a empresa.
BRAND_TOKEN_MIN_LEN = 4

# Similaridade minima (SequenceMatcher sobre o nome normalizado) com a razao social de uma
# pagadora para tratar o nome como o CONTRIBUINTE de uma guia. Medido em 2026-09-15 sobre os
# 1.387 fornecedores cadastrados: a razao social COMPLETA com grafia divergente fica em 0,96-1,00
# ("TEXTIL E CONFECES OTIMOTEX LTDA" 0,963; "...OTIMOTX LTDA" 0,982), mas formas CURTAS da marca
# ficam ABAIXO do limiar ("CONFECCOES OTIMOTEX" 0,809, "LEBIANCO" 0,615) — essas sao pegas pelo
# sinal de MARCA, nao por este. O fornecedor SEM marca mais proximo de uma pagadora fica em 0,703
# ("DEXINGLONG PLASTICS") e o favorecido real de guia mais proximo em 0,453 ("Governo do Estado
# de Sao Paulo - SEFAZ"). 0,85 deixa folga dos dois lados — e so e consultada DENTRO de guia de
# tributo que ja trouxe o CNPJ de uma pagadora.
CONTRIBUINTE_NAME_SIMILARITY = 0.85


def _company_brand_tokens_from_rows(rows) -> "set[str]":
    """Tokens de MARCA das pagadoras: palavra (>= BRAND_TOKEN_MIN_LEN, nao numerica) presente
    TANTO na razao social QUANTO no nome fantasia da MESMA empresa — sai dos dados, sem lista
    escrita a mao (hoje: otimotex, lebianco, blanc). Palavra de uma so das colunas ('tecidos',
    'plasticos', 'importacoes') e generica e fica de fora de proposito."""
    tokens: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        legal = set(_normalize_company_name(row.get("legal_name")).split())
        trade = set(_normalize_company_name(row.get("trade_name")).split())
        tokens |= {token for token in legal & trade
                   if len(token) >= BRAND_TOKEN_MIN_LEN and not token.isdigit()}
    return tokens


def _is_contribuinte_name(name: str | None, payer_name: str | None,
                          own_names, brand_tokens) -> bool:
    """True quando o nome extraido JUNTO do CNPJ de uma pagadora, numa guia de tributo, e o
    proprio CONTRIBUINTE (a pagadora, na grafia impressa na guia) — e nao um favorecido real.

    Qualquer sinal basta:
      1. razao social exata de uma pagadora (`own_names`, ja normalizadas);
      2. contem um token de MARCA de pagadora ("TEXTIL E CONFECES OTIMOTEX LTDA");
      3. repete o `payer_name` lido do MESMO documento — o modelo copiou o contribuinte nos dois;
      4. similaridade >= CONTRIBUINTE_NAME_SIMILARITY com a razao social de uma pagadora (a
         marca com OCR deslocado: "OTIMOTX").
    Nenhum sinal ⇒ favorecido real ("SECRETARIA DA FAZENDA…", "PREFEITURA…"), que VENCE.
    Os sinais 2 e 4 sao complementares — "LE BLANC ADM DE BENS" so e pego pela marca (0,678) e
    "OTIMOTX" so pela similaridade. Nome vazio ⇒ False: nao ha favorecido a preservar."""
    norm = _normalize_company_name(name)
    if not norm:
        return False
    if norm in own_names or brand_tokens & set(norm.split()):
        return True
    payer = _normalize_company_name(payer_name)
    if payer and payer == norm:
        return True
    return any(SequenceMatcher(None, norm, own).ratio() >= CONTRIBUINTE_NAME_SIMILARITY
               for own in own_names)


def _beneficiary_is_own_payer(name: str | None, cnpj_digits: str, payload: dict,
                              own_cnpj: str | None, own_names, brand_tokens) -> bool:
    """True quando o documento declara a PROPRIA pagadora (sk 1) como BENEFICIARIA e um TERCEIRO
    como pagador — ver o bloco em `_finalize_supplier`. Conservadora: condicao ausente ⇒ False.

      1. CNPJ extraido (14 digitos) com a raiz do sk 1 — so a da empresa principal; a LE BLANC
         tem raiz propria e e fornecedora legitima;
      2. nome extraido reconhecido como a pagadora (`_is_contribuinte_name`, sem o sinal do
         pagador: aqui o pagador e justamente a OUTRA parte);
      3. pagador identificado POR DOCUMENTO e de outra raiz (CPF conta como terceiro). Pagador
         ausente ou da mesma raiz ⇒ a extracao pode ter copiado o bloco do DESTINATARIO."""
    own_root = re.sub(r"\D", "", str(own_cnpj or ""))[:8]
    if len(own_root) != 8 or len(cnpj_digits) != 14 or cnpj_digits[:8] != own_root:
        return False
    if not _is_contribuinte_name(name, None, own_names, brand_tokens):
        return False
    payer_digits = re.sub(r"\D", "", str(payload.get("payer_cnpj") or ""))
    if len(payer_digits) == 14:
        return payer_digits[:8] != own_root
    return len(payer_digits) == 11


def _is_own_company_name(name: str | None, own_names) -> bool:
    """True quando `name` e a RAZAO SOCIAL de uma empresa PAGADORA.

    Igualdade EXATA do nome normalizado, nunca substring: "OTIMOTEX" sozinho, ou um
    fornecedor cujo nome apenas CONTENHA o da pagadora, continuam validos.

    Caso real (contas 1020 e 1474, Leadster): o corpo traz "Empresa: Textil E Confeccoes
    Otimotex Ltda" — o DESTINATARIO da fatura. "empresa" e rotulo de fornecedor em
    `_BODY_NAME_RE`, e o nome da pagadora casava por razao social o cadastro sk 4, que
    impos a conta o plano ICMS-ST dele. O mesmo ima puxou as contas 29, 497 e 978."""
    normalized = _normalize_company_name(name)
    return bool(normalized) and normalized in own_names


def _payer_cnpj_roots(ctrl) -> "frozenset[str]":
    """Raizes (8 digitos) dos CNPJs de TODAS as empresas pagadoras, via `ctrl`.

    Usa `company_cnpjs` (todas as empresas — inclui a LE BLANC, de raiz propria). Ctrl
    legado/de teste sem o metodo degrada para `company_cnpj` (so a principal); sem nenhum
    dos dois, conjunto vazio e a regra que depende dele simplesmente nao dispara."""
    getter = getattr(ctrl, "company_cnpjs", None)
    if getter is not None:
        cnpjs = getter() or []
    else:
        single = getattr(ctrl, "company_cnpj", None)
        cnpjs = [single()] if single is not None else []
    roots = (re.sub(r"\D", "", str(cnpj or ""))[:8] for cnpj in cnpjs)
    return frozenset(root for root in roots if len(root) == 8)


def _own_brand_tokens(ctrl) -> "frozenset[str]":
    """Tokens de marca das pagadoras via `ctrl`. Ctrl legado/de teste sem o metodo devolve vazio:
    o reconhecimento do contribuinte segue pelos outros sinais (nome exato, pagador, similaridade)."""
    getter = getattr(ctrl, "company_brand_tokens", None)
    return frozenset(getter() or ()) if getter is not None else frozenset()


def _own_company_names(ctrl) -> "frozenset[str]":
    """Razoes sociais das pagadoras via `ctrl`. Vazio para ctrl de teste/legado sem o metodo:
    degrada para o comportamento anterior em vez de estourar no meio da gravacao."""
    getter = getattr(ctrl, "company_legal_names", None)
    if getter is None:
        return frozenset()
    try:
        return frozenset(getter())
    except Exception:
        log.exception("Falha ao ler as razoes sociais das empresas pagadoras")
        return frozenset()


# Tipos de documento que sao IMPOSTO/tributo (guia de arrecadacao). Lista definida
# com o usuario. Para esses, quando a extracao NAO traz favorecido real, o credor e o
# orgao arrecadador (Fisco), que a extracao nao captura — a conta e lancada sob a
# OTIMOTEX (a empresa pagadora). Ver _finalize_supplier. NAO inclui 'gps' (INSS) por
# decisao do usuario; 'multa' tambem fica de fora (pode ter fornecedor proprio).
# SUPERSET proposital: alem dos valores do dominio, guarda as formas isoladas dos tipos
# COMPOSTOS ('dam'/'duam' e 'dar'/'dare'), que aparecem como rotulo cru antes da
# normalizacao. O teste de paridade valida a direcao dominio -> emitido, nao o inverso.
_TAX_DOCUMENT_TYPES = frozenset({
    "darf", "das", "gru", "dae", "gnre", "ipva", "iptu",
    "dar", "dare", "dar / dare",
    "dam", "duam", "dam / duam", "iss", "itbi", "gare", "tributo",
})

# sk_supplier (= supplier_id) da OTIMOTEX, a propria empresa pagadora (constante do
# sistema). Guias de imposto sem favorecido identificavel sao lancadas sob a OTIMOTEX.
OTIMOTEX_SK_SUPPLIER = 1

# Fornecedores EXCLUIDOS da classificacao contabil TRIBUTARIA deterministica. Ex.: "Dr. Ricardo"
# (sk 1262) e um despachante — suas contas sao REEMBOLSO de tributos, honorarios e outros tipos
# JURIDICOS (Juridico/Reembolsos), NUNCA conta fiscal/tributaria pura, ainda que o documento seja
# uma guia de arrecadacao (Junta Comercial etc.). Para esses, a regra tributaria NAO forca —
# preserva o default do fornecedor / o valor da extracao. Ver memoria dr-ricardo-reembolso.
TAX_CLASSIFICATION_EXCLUDED_SK_SUPPLIERS = frozenset({1262})

# ── Sinal de PROCEDENCIA do fornecedor (chave EFEMERA do payload) ───────────────────
# Registra COMO o sk_supplier foi resolvido, para que a classificacao forcada saiba se
# pode fazer WRITE-BACK no cadastro. A lista acima e' uma allowlist REATIVA — so protege
# quem alguem ja descobriu e cadastrou a mao; esta marca fecha a CLASSE inteira.
#
# 🔴 POR QUE ELA EXISTE: write-back grava no CADASTRO do fornecedor a classificacao
# derivada do TIPO do documento, e isso vale para TODAS as contas futuras dele. A premissa
# e' "este documento e' deste fornecedor" — verdadeira quando o favorecido foi extraido do
# DOCUMENTO, falsa quando o fornecedor veio de um sinal CIRCUNSTANCIAL do e-mail. Uma guia
# de tributo encaminhada por um despachante e' do FISCO, nao do despachante: gravar
# "tributario" no cadastro dele reescreveria a curadoria manual, em silencio, e propagaria.
#
# 🔴 O PREFIXO "_" E' CONTRATO, NAO ESTILO: `register_financial` serializa o payload
# INTEIRO para o PostgREST, entao qualquer chave que nao seja coluna derrubaria a gravacao
# (PGRST204). Toda chave efemera nasce com "_" e e' removida NA FRONTEIRA de gravacao, em
# ponto unico — nunca espalhada pelos call sites, que era o modo de falha a evitar.
SUPPLIER_SIGNAL_KEY = "_supplier_signal"
SUPPLIER_SIGNAL_FORWARDED_EMAIL = "forwarded_email"   # 1b: e-mail do remetente encaminhado
SUPPLIER_SIGNAL_FIXED_CHAIN = "fixed_chain"           # cadeia de reembolso (_FIXED_CHAIN_SENDERS)
# Sinais considerados FRACOS para efeito de write-back. Conjunto (e nao um booleano) porque
# a proxima procedencia fraca entra aqui, e nao num `if` novo em apply_forced_classification.
SUPPLIER_SIGNAL_WEAK = frozenset({SUPPLIER_SIGNAL_FORWARDED_EMAIL})

# Remetentes cujos documentos sao REEMBOLSADOS a eles: o credor e quem encaminha, nao o orgao
# impresso no boleto, e paga-se no dia em que o e-mail chega. Caso real (decisao do usuario,
# 2026-11-04): das 165 contas encaminhadas pelo Dr. Ricardo (sk 1262), 125 foram corrigidas a
# mao de "Tribunal de Justica" para ele. Constante, e nao coluna: e um caso so. O sk continua
# vindo do cadastro por find_supplier_by_email, que so CONSULTA e nunca cria fornecedor.
_FIXED_CHAIN_SENDERS = frozenset({"ricardo.advogado@yahoo.com.br"})
# Efemeras: vencimento fixado pela regra acima e a data de chegada que o fixa.
DUE_DATE_FIXED_KEY = "_due_date_fixed"
RECEIVED_AT_KEY = "_received_at"
FIXED_CHAIN_DUE_NOTE = "Vencimento = dia do recebimento (reembolso ao remetente original)"
# Prefixo de extract_pdf.DUE_DATE_ABSENT_NOTE (o import la e pesado); paridade travada por teste.
_DUE_DATE_ABSENT_PREFIX = "Vencimento ausente"

# Citacao de honorarios: regra do usuario (2026-11-05): citar no assunto ou no corpo gera conta.
HONORARIOS_KEYWORD = "honorários"
REEMBOLSO_KEYWORD = "reembolso"
SUPPLIER_UNIDENTIFIED_KEY = "_supplier_unidentified"
HONORARIOS_SUPPLIER_NOTE = "Honorários sem fornecedor identificado — revisar o fornecedor"
_HONORARIOS_MAX_CANDIDATES = 5
_SAFE_SUPPLIER_PREFIX_RE = re.compile(r"[^\W_][\w .\-]{2,59}")
# "pix p/ fornecedor Wesley": o nome termina em pontuacao, fim de linha ou 2+ espacos.
_REQUEST_SUPPLIER_HINT_RE = re.compile(
    r"(?im)\b(?:p/|para)[ \t]+(?:o[ \t]+)?fornecedor[ \t]+"
    r"([^\r\n,.;:()]{3,60}?)[ \t]*(?:[\r\n,.;:()]|[ \t]{2,}|$)")

# Chave EFEMERA com o motivo de uma FALHA da RPC de fornecedor (SupplierResolutionError). O
# chamador de _finalize_supplier a copia para a mensagem de /erros; a conta nao e gravada.
SUPPLIER_ERROR_KEY = "_supplier_resolution_error"


def strip_transient_fields(payload: dict) -> dict:
    """Remove as chaves EFEMERAS (prefixo '_') de uma COPIA do payload.

    Elas carregam metadados de decisao entre etapas do pipeline (ex.:
    SUPPLIER_SIGNAL_KEY) e NAO sao colunas de financial_account_control. Chamada na
    fronteira de gravacao — ver register_financial.

    🔴 Generica por PREFIXO, nao por lista de nomes: uma chave efemera nova passa a ser
    limpa sem que ninguem precise lembrar de atualizar esta funcao. O oposto (allowlist de
    nomes) falharia justamente no caso novo, e o sintoma seria a conta PARAR de gravar.

    Nao muta o dict recebido — devolve outro."""
    return {k: v for k, v in payload.items() if not k.startswith("_")}


def _is_weak_supplier_signal(payload: dict) -> bool:
    """True quando o sk_supplier do payload veio de um sinal CIRCUNSTANCIAL do e-mail, e
    nao do documento. Nesse caso a classificacao forcada ainda vale para a CONTA, mas nao
    pode ser gravada no CADASTRO do fornecedor."""
    return payload.get(SUPPLIER_SIGNAL_KEY) in SUPPLIER_SIGNAL_WEAK


def _is_tax_document(document_type: str | None) -> bool:
    """True quando o document_type e uma guia de IMPOSTO/tributo (darf/das/gnre/...)."""
    return _norm_term(document_type) in _TAX_DOCUMENT_TYPES


def _supplier_name_by_legal_suffix(subject: str | None) -> str:
    """Deriva o nome do fornecedor do ASSUNTO ancorando na SIGLA de razao social
    (LTDA/EIRELI/EPP/MEI/S.A.). A sigla — LTDA em especial — quase sempre faz parte
    do nome do fornecedor, entao serve de ancora confiavel quando a extracao nao
    trouxe nome/CNPJ/CPF do favorecido. Toma o SEGMENTO do assunto que termina na
    sigla, descartando prefixos ("FATURAMENTO --", "ENC:", "PAGAMENTO") e a cauda de
    data/numero apos a sigla. Ex.:
      "ENC: FATURAMENTO -- MOVVI LOGISTICA LTDA 03/07/2026" -> "MOVVI LOGISTICA LTDA"
      "PAGAMENTO ACME COMERCIO S/A - 12345"                 -> "ACME COMERCIO S/A"
    Retorna '' quando nao ha sigla ou o nome resultante e curto/invalido."""
    if not subject:
        return ""
    s = " ".join(str(subject).split())
    m = None
    for m in _LEGAL_SUFFIX_RE.finditer(s):
        pass  # fica com a ULTIMA ocorrencia da sigla no assunto
    if m is None:
        return ""
    head = s[:m.end()]                                   # descarta data/numero apos a sigla
    segment = _SUBJECT_SEGMENT_SPLIT_RE.split(head)[-1]  # nome esta no ultimo segmento
    segment = _SUBJECT_FWD_PREFIX_RE.sub("", segment)    # ENC:/RE: no mesmo segmento
    segment = _SUBJECT_PAYMENT_PREFIX_RE.sub("", segment)  # PAGAMENTO/BOLETO/FATURA inicial
    segment = _SUBJECT_NOISE_PREFIX_RE.sub("", segment)  # FATURAMENTO/FINANCEIRO inicial
    segment = segment.strip(" -–—:.\t")
    if len(segment) < 4 or not re.search(r"[A-Za-zÀ-ÿ]", segment):
        return ""
    return segment


def _supplier_name_from_subject(subject: str | None) -> str:
    """Deriva um nome de fornecedor/favorecido do ASSUNTO (ultimo recurso).

    Retorna '' quando o assunto nao rende um nome utilizavel (vazio, so numeros,
    curto demais OU um TIPO DE DOCUMENTO/PAGAMENTO — ex.: 'GNRE', 'BOLETO').
    Conservador de proposito — so deve ser usado quando a extracao NAO trouxe
    nome/CNPJ/CPF do fornecedor. Ex.:
      "PAGAMENTO BOLETO HYOSUNG 181063-3"        -> "HYOSUNG"
      "ENC: PAGAMENTO PIX SORTEIO BLUSAS - JOAO" -> "SORTEIO BLUSAS - JOAO"
      "FATURAMENTO -- MOVVI LOGISTICA LTDA"      -> "MOVVI LOGISTICA LTDA" (ancora LTDA)
      "ENC: GUIA GNRE"                           -> ""  (tipo de documento)
    """
    if not subject:
        return ""
    # Preferencia: ancorar na SIGLA de razao social (LTDA/EIRELI/S.A./...), que quase
    # sempre nomeia o fornecedor real — nome mais limpo/assertivo que a heuristica
    # generica ("FATURAMENTO -- MOVVI LOGISTICA LTDA" -> "MOVVI LOGISTICA LTDA",
    # descartando o prefixo "FATURAMENTO --").
    by_suffix = _supplier_name_by_legal_suffix(subject)
    if by_suffix and not _is_non_supplier_term(by_suffix):
        return by_suffix
    s = " ".join(str(subject).split())  # colapsa espacos e quebras de linha
    # remove prefixos de encaminhamento repetidos (ENC: RES: RE: FWD:)
    prev = None
    while prev != s:
        prev = s
        s = _SUBJECT_FWD_PREFIX_RE.sub("", s)
    s = _SUBJECT_PAYMENT_PREFIX_RE.sub("", s).strip()
    s = _SUBJECT_DOCNUM_TAIL_RE.sub("", s).strip(" -–—:.\t")
    # precisa restar pelo menos uma LETRA e tamanho minimo (evita "12345", "-")
    if len(s) < 3 or not re.search(r"[A-Za-zÀ-ÿ]", s):
        return ""
    # O que sobra COMECANDO por conectivo nao e nome de empresa — e a continuacao da
    # frase do assunto. Sem esta guarda, "Boleto referente a assinatura 1040983896 de
    # Manutencao - ot..." (conta 694) virava o FORNECEDOR "referente a assinatura
    # 1040983896 de Manutencao - ot", criando um cadastro-lixo em supplier.
    # Deliberadamente NAO inclui "de/da/do": esses PODEM iniciar razao social
    # ("DE NADAI ALIMENTACAO") — a guarda so cobre conectivos que nunca iniciam nome.
    if _SUBJECT_NON_NAME_START_RE.match(s):
        return ""
    # robustez: um tipo de documento/pagamento nao e fornecedor (ex.: "GNRE").
    if _is_non_supplier_term(s):
        return ""
    return s


def safe_filename(text: str, max_len: int = 40) -> str:
    # Remove acentos e caracteres nao-ASCII (ex.: º, ª, ç, ã). O nome vira a
    # chave do objeto no Supabase Storage, que rejeita chaves com esses
    # caracteres (erro InvalidKey) — e tambem o source_file gravado no banco,
    # entao disco, source_file e Storage ficam consistentes.
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^\w\s-]", "", text)   # agora ASCII: mantem [A-Za-z0-9_], espaco, hifen
    text = re.sub(r"\s+", "_", text.strip())
    return text[:max_len]


# Acronimos de guias/tributos + cambio: casam como PALAVRA inteira (fronteira
# \b), nao substring — evita falsos positivos ('das' em 'cadastro'/'vendas',
# 'iss' em 'emissao', 'gru' em 'grupo', 'cambio' em 'intercambio'). A comparacao
# remove acentos e baixa a caixa, entao a chave 'cambio' casa 'cambio'/'câmbio'/
# 'CÂMBIO' e a forma gramatical correta 'câmbio' fica gravada como keyword.
# 'dar' entra aqui como DEFESA EM PROFUNDIDADE, nao porque seja keyword: o
# EMAIL_KEYWORDS de producao vem do .env (editado a mao, nao versionado). Se alguem
# um dia acrescentar 'dar' la, o casamento sera por PALAVRA inteira em vez de
# substring — sem isto, 'dar' casaria 'pa-dar-ia'/'aguar-dar'/'man-dar' e o pipeline
# passaria a extrair e-mails aleatorios. Custo zero, e travado por teste.
WORD_KEYWORDS = frozenset({
    "dar", "darf", "das", "dae", "dare", "dam", "duam", "gps", "gru", "gnre", "gare",
    "ipva", "iptu", "iss", "itbi", "cambio",
})

# Termos de NF-e/NFS-e no assunto. Um e-mail "puro" de NF-e (so notificacao de
# documento fiscal, sem indicio de pagavel) que nao gera conta vira 'ignorado'.
NFE_SUBJECT_TERMS = ("notas fiscais", "nota fiscal", "nfe", "nf-e", "nfse", "nfs-e")

# Indicios de que o e-mail traz algo PAGAVEL. Se aparecerem junto da NF-e no
# assunto (ex.: 'Boleto e NFS-e', 'NFSe e FATURA'), NAO classificar como
# 'ignorado' — pode ser um boleto/fatura cuja extracao falhou e precisa revisao.
PAYABLE_HINT_TERMS = ("boleto", "fatura", "cobranca", "guia", "pix", "duplicata",
                      "vencimento", "vencer", "pagar", "darf", "das", "dae",
                      "dare", "dam", "duam", "gps", "gru", "gnre", "gare", "ipva",
                      "iptu", "iss", "itbi", "tributo", "imposto", "taxa", "multa")


def _strip_accents_lower(s: str) -> str:
    """NFD + drop non-ASCII + lower — base da comparacao de keyword (sem acento)."""
    return unicodedata.normalize("NFD", s or "").encode("ascii", "ignore").decode().lower()


def _has_word(s_norm: str, term_norm: str) -> bool:
    """True se term_norm aparece como PALAVRA inteira em s_norm (ambos ja sem acento)."""
    return bool(term_norm) and re.search(rf"\b{re.escape(term_norm)}\b", s_norm) is not None


def match_keyword(subject: str, keywords: list) -> str | None:
    """Retorna a keyword casada (forma original) ou None. Comparacao sem acento;
    acronimos de tributo/cambio (WORD_KEYWORDS) exigem palavra inteira, o resto
    e substring."""
    s = _strip_accents_lower(subject)
    for kw in keywords:
        kw_norm = _strip_accents_lower(kw)
        if not kw_norm:
            continue
        if kw_norm in WORD_KEYWORDS:
            if re.search(rf"\b{re.escape(kw_norm)}\b", s):
                return kw
        elif kw_norm in s:
            return kw
    return None


def subject_is_pure_nfe(subject: str) -> bool:
    """True se o assunto e de NF-e/NFS-e SEM nenhum indicio de pagavel — usado
    para classificar como 'ignorado' quando nenhuma conta a pagar e gerada.

    Os termos casam por PALAVRA inteira: 'nfe' como substring casaria 'co-nfe-ccoes'
    (CONFECCOES), classificando erroneamente um aviso de transporte como NF-e pura.
    """
    s = _strip_accents_lower(subject)
    has_nfe = any(_has_word(s, _strip_accents_lower(t)) for t in NFE_SUBJECT_TERMS)
    if not has_nfe:
        return False
    return not any(_has_word(s, _strip_accents_lower(t)) for t in PAYABLE_HINT_TERMS)


# Termos de NOTIFICACAO: e-mails de aviso/confirmacao que, SEM anexo e SEM conta
# no corpo (i.e., nenhuma conta a pagar gerada), sao 'ignorado' em vez de 'falha'
# — sao notificacoes, nao contas a pagar. Diferente do PAYABLE_HINT do pure_nfe:
# aqui NAO ha exclusao por boleto/fatura, porque o gatilho ja exige ausencia de
# anexo/conta — se nao veio anexo nem dado no corpo, e so um aviso.
#   - palavra inteira (curtos/sigla): evita casar dentro de outras palavras.
#   - frase (substring): expressoes inequivocas de notificacao.
NOTIFICATION_WORD_TERMS = frozenset({
    "nfe", "nf-e", "informe", "sieg",
    # CT-e/transporte: documento FISCAL. A notificacao de disponibilizacao de CT-e
    # (ou aviso de OCORRENCIA de entrega) SEM boleto anexo/no corpo nao e conta a
    # pagar — vira 'ignorado'. Um boleto de transporte real gera conta ANTES (o
    # 'notification' e o ultimo criterio), entao nao e escondido por estes termos.
    "cte", "ct-e", "dacte",
})
NOTIFICATION_PHRASE_TERMS = (
    "informativo", "confirmado o pagamento", "confirmado pagamento",
    "confirmacao de pagamento", "confirmacao do pagamento", "pagamento confirmado",
    "pagamento processado", "aviso de vencimento",
    "titulo a vencer", "lembrete de vencimento", "titulos proximos do vencimento",
    "comprovante de pix", "protesto", "protestado", "cartorio", "comunicado",
    # Aviso/lembrete de fatura a vencer (ex.: transitobrasil "Aviso de fatura a
    # vencer") — e so um AVISO, nao a cobranca em si; sem anexo/conta → 'ignorado'.
    "fatura a vencer", "aviso de fatura",
    # Notificacao de disponibilizacao de CT-e (SSW/transportadora) sem boleto.
    "conhecimento de transporte",
    # Cadastro/alteracao de meio de pagamento (ex.: Locaweb "Nova forma de pagamento
    # registrada!"): avisa que um CARTAO foi cadastrado — nao ha valor nem documento.
    # Casava a keyword "pagamento" e caia em 'falha', poluindo /erros (ids 1262/1263).
    "forma de pagamento", "meio de pagamento",
    # Operacional de transportadora (SSW "AGENDAMENTO DE COLETA") — casa a keyword
    # "transporte" mas nao e cobranca (id 806).
    "agendamento de coleta",
    # Aviso de RECEBIMENTO de mercadoria/NF pelo destinatario — nao e conta a pagar
    # (id 429). Distinto de "confirmacao de PAGAMENTO", que ja e tratada acima e num
    # nivel FORTE (subject_is_payment_confirmation).
    "confirmacao de recebimento", "confirmacao recebimento",
)


# Subdominio DESCARTAVEL de campanha de phishing: "servidor" + hash aleatorio, sob um
# dominio que nada tem a ver com o suposto remetente — ex.:
# setorfinanceiro@servidor9n3xa9.powerallynigeria.com, no_responder@servidorj2tzqm.dkaitech.com.
# Os assuntos IMITAM cobranca ("Segue NFs e BOLETOS 60582", "Pagamento referente ao pedido"),
# entao casam keyword e caem em 'falha' — e um deles, se um dia trouxesse anexo, viraria conta
# a pagar FALSA. Padrao deliberadamente ESTREITO (o literal "servidor" + >=5 chars de hash):
# nao existe remetente legitimo com essa forma, e um filtro generico por dominio desconhecido
# barraria fornecedor novo. Ids 945/1083/1184.
_DISPOSABLE_SENDER_RE = re.compile(r"@servidor[a-z0-9]{5,}\.", re.IGNORECASE)


def is_disposable_sender(sender_email: "str | None") -> bool:
    """Remetente de subdominio descartavel (campanha de phishing). Ver _DISPOSABLE_SENDER_RE."""
    return bool(_DISPOSABLE_SENDER_RE.search(sender_email or ""))


def subject_is_ignorable_notification(subject: str) -> bool:
    """True se o assunto e de uma NOTIFICACAO (aviso/confirmacao/informe/SIEG/NF-e)
    que, sem anexo e sem conta no corpo, deve virar 'ignorado' em vez de 'falha'."""
    s = _strip_accents_lower(subject)
    if any(_has_word(s, t) for t in NOTIFICATION_WORD_TERMS):
        return True
    return any(_strip_accents_lower(t) in s for t in NOTIFICATION_PHRASE_TERMS)


# Confirmacao/comprovante de PAGAMENTO — o pagamento JA foi realizado, logo o e-mail NAO
# e conta a pagar e deve ser IGNORADO sempre (mesmo com keyword no assunto). Regex sobre o
# assunto sem acento. Diferente de NOTIFICATION_PHRASE_TERMS (que so vira 'ignorado' na
# ausencia de anexo/conta): aqui o e-mail e ignorado ANTES de baixar/extrair. O conector
# opcional (foi/ja) cobre "pagamento FOI processado"; o participio no PASSADO
# (confirmado/efetuado/…) evita casar "REALIZAR pagamento"/"pagamento A realizar" (conta a
# pagar). "confirmacao de/do pagamento" e "comprovante de pagamento/pix" sao inequivocos.
_PAYMENT_CONFIRMATION_RE = re.compile(
    r"confirmac[ao]{2} (de|do) pagamento"
    r"|comprovante (de )?(pagamento|pix|transferencia|deposito)"
    r"|confirmado o? ?pagamento"
    r"|pagamento (foi |ja |ja foi )?(confirmado|processado|efetuado|realizado|aprovado|recebido)"
    # "Recebemos o seu pagamento" / "Recebemos pagamento" / "Recebemos o pagamento da
    # fatura X" — o credor AVISA que recebeu; e recibo, nao cobranca (conta 716,
    # "Leadster | Recebemos o seu pagamento", que virou conta falsa de R$ 362,62).
    r"|recebemos (o |a )?(seu |sua )?pagamento"
)
# CONTRA-EXEMPLO que INVERTE o sentido: "(ainda) NAO recebemos o seu pagamento" e uma
# COBRANCA — o pagamento esta em aberto. Sem esta guarda a alternativa acima o trataria
# como recibo e o titulo seria perdido em silencio. Vies deliberado: na duvida NAO ignorar
# (uma conta a revisar e melhor que um pagavel perdido).
_PAYMENT_NOT_RECEIVED_RE = re.compile(r"\bnao (recebemos|identificamos|consta)\b")


def subject_is_payment_confirmation(subject: str) -> bool:
    """True se o assunto e de uma CONFIRMACAO/COMPROVANTE de pagamento (pagamento JA
    realizado). Esses e-mails NUNCA sao conta a pagar — devem ser ignorados sempre, mesmo
    com keyword financeira no assunto. Comparacao sem acento.

    A forma NEGADA ("nao recebemos o seu pagamento") e o oposto — cobranca de titulo em
    aberto — e devolve False, para o e-mail seguir o fluxo normal de extracao."""
    s = _strip_accents_lower(subject)
    if _PAYMENT_NOT_RECEIVED_RE.search(s):
        return False
    return bool(_PAYMENT_CONFIRMATION_RE.search(s))


# LEMBRETE — e-mail cujo ASSUNTO traz a palavra "lembrete" e um AVISO/lembrete, nao a cobranca em
# si. Decisao do usuario: existindo "lembrete" no assunto, ignorar SEMPRE (antes de baixar/extrair,
# mesmo com keyword/anexo). O foco e a palavra "lembrete": "vencimento" sozinho pode ser um boleto
# REAL ("Boleto vencimento 10/07"), entao NAO entra na condicao. Cobre "Lembrete de vencimento" e o
# caso real "Lembrete de Pagamento: vencimento DD/MM" (boleto@smartwebservices). Substring (sem
# acento) — pega o plural "lembretes"; "lembrete" nao e substring de outra palavra comum.


#
# AVISO COMBINADO — "aviso" SOZINHO nao entra, e a ausencia e deliberada: medido em 2026-11-17,
# "Aviso de vencimento" (PEGAMIL 3/181/261, CATAGUASES 5/18, ESPRO 176), "Aviso de fatura a
# vencer" (HB 93) e ate "Aviso de Atraso Titulo" (HB 1792) foram a UNICA fonte de contas PAGAS —
# e assim que esses fornecedores mandam o boleto. "aviso" so descarta quando o QUALIFICADOR prova
# que nao ha divida NOVA no e-mail:
#   1. REITERACAO ordinal de cobranca ja emitida ("Primeiro aviso de vencimento", "2o aviso",
#      "Ultimo aviso", "Aviso final"). Caso real: conta 2499 (Smart Web, 16/11/2026) — o aviso
#      reemitiu a fatura 18689 da conta 2278 com juros (R$ 4.690,86 -> R$ 4.784,68) e o Nº em outro
#      formato ("WHMCS-INVOICE-J1-18689"), entao nenhuma impressao da dedup a casou.
#   2. Aviso POS-pagamento: recebimento, baixa, liquidacao, quitacao, credito, compensacao — o
#      titulo ja foi pago (ou e credito A NOSSO favor).
# 🔴 Fora de proposito: "aviso de pagamento" (pode ser o envio do boleto), "aviso de debito" (nota
# de debito e pagavel) e "aviso de atraso"/"vencido" (conta 1792). Ampliar exige medir de novo.
# Ordinal NUMERICO exige o marcador COLADO ao numero ("1o", "2a", "1.o", "2a."): com espaco
# ("Pedido 5 o aviso") o "o"/"a" e artigo, nao ordinal.
_REMINDER_AVISO_RE = re.compile(
    r"\b(?:primeiro|segundo|terceiro|quarto|quinto|sexto|setimo|oitavo|nono|decimo|ultimo)"
    r"\s+aviso\b"
    r"|\b\d{1,2}\.?[oa]\.?\s*aviso\b"
    r"|\baviso\s+final\b"
    r"|\baviso\s+(?:de|do|da)\s+"
    r"(?:recebimento|baixa|liquidacao|quitacao|credito|compensacao)\b"
)
_ORDINAL_INDICATORS = str.maketrans({"º": "o", "ª": "a", "°": "o"})


def subject_is_reminder(subject: str) -> bool:
    """True se o assunto e um LEMBRETE ('lembrete') ou um AVISO COMBINADO com qualificador que
    prova que nao ha divida nova (reiteracao ordinal ou aviso pos-pagamento) — ignorado SEMPRE,
    antes de baixar/extrair (decisao do usuario). 'aviso' sozinho NAO casa (ver _REMINDER_AVISO_RE).
    Espacos colapsados: decode_str devolve espaco duplo quando so a palavra acentuada vem codificada."""
    # Indicador ordinal (º/ª/°) nao tem decomposicao NFD e sumiria no strip: "1º aviso" -> "1 aviso".
    ordinal = (subject or "").translate(_ORDINAL_INDICATORS)
    # Colapsar ANTES do strip: o strip descarta o NBSP (nao-ASCII) e colaria "ultimo\xa0aviso".
    s = _strip_accents_lower(re.sub(r"\s+", " ", ordinal))
    return "lembrete" in s or _REMINDER_AVISO_RE.search(s) is not None



# Assunto ORIGINAL de um e-mail ENCAMINHADO — no corpo, aparece como uma linha
# "Assunto: ..." (Outlook/pt) ou "Subject: ..." (en), possivelmente com marcador de
# citacao (">"). Um usuario interno pode reencaminhar um lembrete/confirmacao trocando
# o assunto VISIVEL (ex.: "pagamento Sua Fatura"), escondendo o "lembrete" original das
# guardas do run_reader, que olham so o assunto RECEBIDO. Reavaliamos o assunto original.
# Captura ate o fim da LINHA ([^\r\n]+) sem depender do ancora `$` — o CRLF (\r antes do
# \n) do webmail deixaria o \r fora do `$` do modo MULTILINE. O .strip() no consumidor
# remove qualquer espaco/CR residual.
_FORWARDED_SUBJECT_RE = re.compile(
    r"^[ \t>]*(?:assunto|subject)[ \t]*:[ \t]*([^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)


def forwarded_subjects_from_body(body_text: str | None) -> list[str]:
    """Assuntos ORIGINAIS de blocos de e-mail ENCAMINHADO achados no corpo (linhas
    'Assunto:'/'Subject:'). Lista vazia se nao houver corpo ou linha de assunto."""
    if not body_text:
        return []
    return [m.group(1).strip() for m in _FORWARDED_SUBJECT_RE.finditer(body_text) if m.group(1).strip()]


# Remetente ORIGINAL de um bloco de e-mail ENCAMINHADO — no corpo, aparece como uma
# linha "De: <Nome> <email>" (Outlook/pt) ou "From: ..." (en), mesmo padrao de
# _FORWARDED_SUBJECT_RE para "Assunto:"/"Subject:".
_FORWARDED_FROM_LINE_RE = re.compile(
    r"^[ \t>]*(?:de|from)[ \t]*:[ \t]*([^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)

# Dominios internos cujo "De:" NUNCA identifica o fornecedor (o funcionario que
# encaminhou, nao quem originou a cobranca). Mesmos dominios bloqueados na RPC
# (migration 046), mas aqui e uma checagem em Python sobre o texto do corpo.
_INTERNAL_EMAIL_DOMAINS = ("otimotex.com.br", "lebianco.com.br")


def _supplier_from_forwarded_sender(body_text: str | None) -> "str | None":
    """Nome de fornecedor a partir do REMETENTE ORIGINAL de um bloco de e-mail
    ENCAMINHADO no corpo ('De:'/'From:' — mesmo padrao de forwarded_subjects_from_body
    para 'Assunto:'). Cobre o caso em que o remetente IMEDIATO do e-mail e interno
    (@otimotex.com.br/@lebianco.com.br, bloqueado como fornecedor) mas o corpo ainda
    traz, mais abaixo na cadeia, o remetente ORIGINAL da notificacao — ex.: lembrete
    periodico de fatura ("Contabil Esquema LTDA <lembrete@contabilesquema.com.br>")
    encaminhado internamente com o assunto reescrito (caso real: contas 668/669, ver
    "Assunto como ULTIMO recurso" — aqui o corpo, nao o assunto, e a fonte).

    Conservador de proposito — SO aceita o nome quando ele ancora numa SIGLA de razao
    social (_supplier_name_by_legal_suffix): evita capturar o nome de uma PESSOA (o
    funcionario que encaminhou, ex.: "De: Eunice <eunice@otimotex.com.br>"). Usa a
    ULTIMA linha que qualificar (a mais profunda da cadeia == a mais proxima do
    remetente original) e descarta linhas que citem um dominio interno.

    Chamada em _finalize_supplier SOMENTE apos o assunto ancorado em sigla (fallback
    2) esgotar — o assunto e sinal do PROPRIO e-mail, mais confiavel que uma linha
    'De:' que pode pertencer a um TERCEIRO da cadeia (intermediario/repassador).
    Nao chamar a partir de extract_from_email_body: essa e a UNICA fonte de
    verdade, para nao regredir a precedencia do assunto (ver comentario em
    extract_from_email_body)."""
    if not body_text:
        return None
    for line in reversed(_FORWARDED_FROM_LINE_RE.findall(body_text)):
        if any(dom in line.lower() for dom in _INTERNAL_EMAIL_DOMAINS):
            continue
        display = line.split("<", 1)[0].strip()
        name = _supplier_name_by_legal_suffix(display)
        if name and not _is_non_supplier_term(name):
            return name
    return None


# Endereco de e-mail dentro de uma linha "De:" — o ENDERECO, nao o nome de exibicao.
_EMAIL_IN_LINE_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Bloco "De:" incluindo a linha seguinte que comeca em "<": clientes de e-mail quebram a linha
# entre o nome de exibicao e o endereco.
_FORWARDED_FROM_BLOCK_RE = re.compile(
    r"^[ \t>]*(?:de|from)[ \t]*:[ \t]*([^\r\n]*(?:\r?\n[ \t>]*<[^\r\n]*)?)",
    re.IGNORECASE | re.MULTILINE,
)


def _forwarded_sender_email(body_text: "str | None") -> "str | None":
    """E-MAIL do remetente ORIGINAL de um bloco ENCAMINHADO no corpo ('De:'/'From:').

    COMPLEMENTA _supplier_from_forwarded_sender, que extrai o NOME e exige ancora de
    SIGLA DE RAZAO SOCIAL (LTDA/EIRELI/S.A.) — ancora que uma PESSOA FISICA nunca
    satisfaz. O caso real e' um despachante ("De: JOSE RICARDO PRUDENTE <...>") que
    encaminha guias de Junta Comercial: o nome nunca casaria; o ENDERECO, sim.

    Mesma semantica de percurso: da linha "De:" MAIS PROFUNDA para a mais rasa (a mais
    profunda == a mais proxima do originador da cadeia), DESCARTANDO a que citar dominio
    interno (o funcionario que encaminhou, nao quem originou a cobranca). Devolve o
    endereco em minusculas, ou None.

    🔴 O RETORNO DESTA FUNCAO NUNCA PODE ALIMENTAR AUTO-INSERT DE FORNECEDOR. Ele
    identifica quem MANDOU o documento, nao quem RECEBE o pagamento — e qualquer pessoa
    pode encaminhar uma guia. O unico consumidor legitimo e' um lookup que so CONSULTA
    (SupabaseControl.find_supplier_by_email -> RPC find_supplier_by_email, migration
    134). Passar isto a resolve_supplier faria cada encaminhador virar fornecedor no
    primeiro e-mail. Ver o chamador em _finalize_supplier.
    """
    if not body_text:
        return None
    for line in reversed(_FORWARDED_FROM_LINE_RE.findall(body_text)):
        if any(dom in line.lower() for dom in _INTERNAL_EMAIL_DOMAINS):
            continue
        m = _EMAIL_IN_LINE_RE.search(line)
        if m:
            return m.group(0).lower()
    return None


def body_forwards_payment_confirmation(body_text: str | None) -> str | None:
    """Se o corpo ENCAMINHA um e-mail cujo assunto ORIGINAL e uma CONFIRMACAO/
    COMPROVANTE de pagamento, devolve o MOTIVO (str) para ignorar; senao None.
    Fecha o vetor do reencaminhamento interno que reescreve o assunto visivel e esconde a
    'confirmacao' das guardas de assunto. Uma confirmacao de pagamento NUNCA e um pagavel
    — independente de ja existir ou nao uma conta correspondente — entao continua
    bloqueada aqui, incondicionalmente. Conservador: so no caminho do CORPO (sem anexo
    pagavel) — um boleto real anexado a uma confirmacao encaminhada segue sendo pago.

    NAO dispara para 'lembrete' (subject_is_reminder) encaminhado: um lembrete/aviso de
    disponibilidade de fatura PODE ser a UNICA fonte de uma fatura ainda nao registrada
    em nenhum outro canal (caso real: conta 668/e-mail 1004, fatura Contabil Esquema
    Nº 20879, R$ 2.950,00, vencendo em 2 dias — nao havia nenhuma conta correspondente e
    o guard antigo a descartou silenciosamente). Deixar o lembrete seguir a extracao
    normal do corpo e correto: a dedup de conteudo (find_financial_duplicate, chamada
    logo apos em try_extract_from_body) ja suprime reenvios PERIODICOS do MESMO lembrete
    (mesmo fornecedor+documento/valor+vencimento) devolvendo BODY_DUPLICATE — nao e
    preciso um segundo mecanismo de supressao aqui."""
    for subj in forwarded_subjects_from_body(body_text):
        if subject_is_payment_confirmation(subj):
            return f'Confirmacao de pagamento encaminhada — assunto original "{subj[:80]}" (nao e conta a pagar)'
    return None


# Remetentes de SISTEMA (NDR/bounce/aviso de servidor) — nunca sao conta a pagar.
# Match pelo local-part (antes do @), case-insensitive, em QUALQUER dominio.
IGNORED_SENDER_LOCALPARTS = {"postmaster"}


def is_ignored_sender(sender_email: str | None) -> bool:
    """True se o remetente e um endereco de SISTEMA (ex.: postmaster@) cuja
    mensagem (NDR/bounce/aviso de entrega) deve virar 'ignorado' sem baixar nem
    extrair — MESMO que o assunto case uma keyword financeira."""
    local = (sender_email or "").split("@")[0].strip().lower()
    return local in IGNORED_SENDER_LOCALPARTS


def append_log_csv(record: dict):
    """Fallback local: acrescenta registro no CSV. Falhas são logadas e ignoradas."""
    try:
        write_header = not EMAILS_LOG.exists()
        with open(EMAILS_LOG, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=LOG_COLUMNS, delimiter=";",
                               extrasaction="ignore")
            if write_header:
                w.writeheader()
            w.writerow(record)
    except Exception as e:
        log.warning(f"Falha ao gravar log CSV local: {e}")


# ---------------------------------------------------------------------------
# Gravacao da conta extraida em financial_account_control
# ---------------------------------------------------------------------------
# Colunas geradas pelo extract_pdf.py (na mesma ordem do CSV de saida).
FINANCIAL_FIELDS = [
    "source_file", "document_type", "extraction_source",
    "supplier_name", "supplier_cnpj", "supplier_cpf", "invoice_number",
    "competence_date", "due_date", "issue_date",
    "amount", "currency", "payment_method",
    "barcode", "description", "status",
    "nosso_numero", "discount", "other_deductions",
    "fine_interest", "other_additions", "amount_charged",
    "payer_name", "payer_cnpj",
    "processing_notes", "extracted_at",
]

# Campos de valor do boleto: em branco -> 0 (regra de negocio).
FINANCIAL_VALUE_FIELDS = [
    "discount", "other_deductions", "fine_interest",
    "other_additions", "amount_charged",
]

# Tipos de documento que NAO geram conta a pagar.
# Valores em lowercase — comparados com dtype.lower() em extract_and_store_accounts().
SKIP_ACCOUNT_TYPES = ("nfe", "nfse")

# NFS-e que E A PROPRIA COBRANCA. O prestador pessoa/ME (MEI, freelancer) nao emite boleto: a
# nota traz no campo de discriminacao COMO pagar ("Pagamento por PIX para chave email: ...") e
# e o unico documento da divida. Caso de origem: DANIEL TOSHIAKI SUZUKI (sk 1289), NFS-e 34 de
# Barueri, R$ 2.051,96, e-mail 2419 (24/09/2026) — descartada por SKIP_ACCOUNT_TYPES e o e-mail
# virou 'ignorado'; a de julho so existe porque foi lancada a mao (conta 559).
# 🔴 O sinal e uma INSTRUCAO DE PAGAMENTO PIX com destino — nunca a palavra "pix" solta, nem
# "Forma Pagamento" (rotulo VAZIO impresso em todo layout de NFS-e de Barueri). Afrouxar depois e
# facil; o inverso destroi o 'ignorado' das NFS-e de prestador que cobra por boleto separado.
# ⚠️ So NFS-e: NF-e de MERCADORIA e paga por duplicata/boleto que chega em outro e-mail, e
# promove-la criaria a 2a conta da mesma divida (valor total x parcela nao casa na dedup).
_NFSE_PAYABLE_TYPES = ("nfse",)
_PIX_PAYMENT_INSTRUCTION_RE = re.compile(
    r"\bchave\s+(?:do\s+|de\s+)?pix\b"
    r"|\bpix\s+(?:para|na|pela|p/)\s+(?:a\s+)?chave\b"
    r"|\b(?:pagamento|pagar|pague|deposito|transferencia|quitacao)\s+"
    r"(?:por|via|pelo|pela|atraves\s+(?:de|do)|em)\s+pix\b"
    r"|\bpix\s*(?:copia\s+e\s+cola|copia\s*/\s*cola)\b"
)


def _nfse_payment_instruction(*texts: str | None) -> bool:
    """True se ALGUM texto traz instrucao EXPLICITA de pagamento por PIX (frase com destino)
    ou um PIX Copia-e-Cola (payload EMV com a chave de cobranca do BC).

    Comparacao sem acento e com espacos colapsados — o pdfplumber quebra a frase em linhas e
    o PDF de prefeitura chega com acentos corrompidos ('Descri��o'); a frase-gatilho
    real ("Pagamento por PIX para chave email") nao tem acento, mas "deposito"/"transferencia"
    tem. Tolerante a None/vazio (devolve False)."""
    for text in texts:
        if not text:
            continue
        flat = re.sub(r"\s+", " ", _strip_accents_lower(str(text)))
        if "br.gov.bcb.pix" in flat.replace(" ", ""):
            return True
        if _PIX_PAYMENT_INSTRUCTION_RE.search(flat):
            return True
    return False


NFSE_OWN_CHARGE_NOTE = ("NFS-e com instrução de pagamento PIX e sem boleto no e-mail — "
                        "o próprio documento é a cobrança")


def _nfse_is_own_charge(row: dict, pix_instruction_files: set, has_real_boleto: bool) -> bool:
    """True se a linha NFS-e sem barcode deve virar conta: o documento traz instrucao PIX e o
    e-mail NAO tem boleto real.

    🔴 `not has_real_boleto` nao e redundante: NFS-e + boleto em ANEXOS SEPARADOS e o caso
    normal do prestador PJ, e ali a nota continua pulada — senao a mesma divida entraria duas
    vezes (a regra fatura+boleto so descarta linha de valor IGUAL, e nota com retencao de
    tributo tem valor bruto distinto do boleto liquido).
    Fontes do sinal: o TEXTO CRU do anexo (colhido no Passo 1) e, para o PDF escaneado sem
    camada de texto, a `description` que o modelo transcreveu."""
    dtype = (row.get("document_type") or "").strip().lower()
    if dtype not in _NFSE_PAYABLE_TYPES or has_real_boleto:
        return False
    return (row.get("source_file") in pix_instruction_files
            or _nfse_payment_instruction(row.get("description")))


def _mark_nfse_own_charge(row: dict) -> None:
    """Carimba a linha promovida: forma de pagamento PIX (quando o modelo nao a leu) e a nota
    em "Observacoes" que explica por que uma NFS-e virou conta. Idempotente."""
    method = (row.get("payment_method") or "").strip().lower()
    if method in ("", "outro", "none"):
        row["payment_method"] = "pix"
    notes = (row.get("processing_notes") or "").strip()
    if NFSE_OWN_CHARGE_NOTE not in notes:
        row["processing_notes"] = f"{notes} | {NFSE_OWN_CHARGE_NOTE}" if notes else NFSE_OWN_CHARGE_NOTE


def _none_if_blank(value):
    """Normaliza vazios do CSV ('', 'None', 'nan') para None."""
    if value is None:
        return None
    s = str(value).strip()
    return None if s == "" or s.lower() in ("none", "nan", "null") else s


def read_extracted_rows(csv_path: str) -> list:
    """Le as linhas de um CSV gerado pelo extract_pdf.py (utf-8-sig, sep ';')."""
    try:
        with open(csv_path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f, delimiter=";"))
    except Exception as e:
        log.warning(f"Falha ao ler CSV de extracao {csv_path}: {e}")
        return []


def build_financial_payload(row: dict, gmail_message_id: str,
                            received_at: str | None = None,
                            subject: str | None = None) -> dict:
    """Converte uma linha do CSV de extracao em payload para financial_account_control.

    Sanitiza os campos com restricao no schema (CHAR(14) do CNPJ e
    NUMERIC do amount) para evitar rejeicao do INSERT. A situacao de vencimento
    NAO e calculada aqui — a trigger grava em `status` no banco (migration 034).
    Aplica os mesmos fallbacks do caminho de corpo: emissao->data do e-mail
    (received_at); vencimento->emissao; numero->"{tipo}_{ddmmyy}".

    Conta de concessionaria (agua/luz/telefone-internet) e classificada pelo ASSUNTO
    do e-mail com precedencia maxima (o extract_pdf.py e cego ao assunto), antes do
    fallback de invoice_number para o tipo entrar no numero sintetico.
    """
    payload = {f: _none_if_blank(row.get(f)) for f in FINANCIAL_FIELDS}
    if received_at:
        payload[RECEIVED_AT_KEY] = received_at

    # CNPJ: CHAR(14) — exatamente 14 digitos
    cnpj = re.sub(r"\D", "", payload.get("supplier_cnpj") or "")
    payload["supplier_cnpj"] = cnpj if len(cnpj) == 14 else None

    pcnpj = re.sub(r"\D", "", payload.get("payer_cnpj") or "")
    payload["payer_cnpj"] = pcnpj if len(pcnpj) == 14 else None

    # CPF: CHAR(11) — exatamente 11 digitos
    cpf = re.sub(r"\D", "", payload.get("supplier_cpf") or "")
    payload["supplier_cpf"] = cpf if len(cpf) == 11 else None

    # amount NUMERIC(15,2): garante numero ou None
    payload["amount"] = _to_decimal(payload.get("amount"), None)

    # Campos de valor do boleto: em branco -> 0 (NOT NULL DEFAULT 0 no banco)
    for vf in FINANCIAL_VALUE_FIELDS:
        payload[vf] = _to_decimal(payload.get(vf), 0)

    # Emissão ausente → data do e-mail (received_at).
    if not payload.get("issue_date") and received_at:
        payload["issue_date"] = received_at[:10]

    # Vencimento ausente (ex.: CT-e/DACTE não traz vencimento) → emissão; sem
    # emissão, a data de hoje.
    if not payload.get("due_date"):
        payload["due_date"] = payload.get("issue_date") or datetime.now().strftime("%Y-%m-%d")

    # Conta de concessionária pelo assunto ou pela marca no nome do fornecedor
    # (precedência máxima) — antes do fallback de invoice abaixo, para o nº sintético
    # usar o tipo correto.
    utility = (_classify_utility_doc_type(subject)
               or _classify_utility_by_supplier(payload.get("supplier_name")))
    if utility:
        payload["document_type"] = utility
    else:
        # Guia tributária pelo ACRÔNIMO no assunto (DARE/GARE/GNRE/DARF…) sobrepõe a
        # classificação do PDF — guias estaduais são quase idênticas e o Claude troca
        # uma pela outra; o assunto traz o tipo que o remetente declarou.
        tax_subject = _classify_tax_doc_type_from_subject(subject)
        if tax_subject:
            payload["document_type"] = tax_subject

    # Boleto de TRANSPORTE (contexto cte/transporte/transportadora ou fornecedor de
    # transporte) → document_type='cte' (regra 4). Abaixo de utility/tax (uma
    # transportadora que manda um DARF continua DARF), acima de 'boleto'. Antes do
    # nº sintético para o prefixo usar 'cte'.
    payload["document_type"] = _apply_transport_boleto_doc_type(
        payload.get("document_type"), subject, payload.get("supplier_name"),
        payload.get("barcode"))

    # Cartório (contexto "cartorio" no assunto/fornecedor) → document_type='cartório'.
    # Abaixo de utility/tax/transporte; só re-rotula tipos genéricos. Antes do nº
    # sintético para o prefixo usar 'cartório'.
    payload["document_type"] = _apply_cartorio_doc_type(
        payload.get("document_type"), subject, payload.get("supplier_name"))

    # Seguradora (assunto com seguro/seguradora/apólice) → document_type='seguro'.
    # Abaixo de cartório e das guias: um tributo cobrado por seguradora continua sendo o
    # tributo. Antes do nº sintético para o prefixo usar 'seguro'. O caminho do CORPO
    # aplica a mesma regra na sua própria cadeia (extract_from_email_body).
    payload["document_type"] = _apply_seguro_doc_type(payload.get("document_type"), subject)

    # Nº documento em branco → sintético (pagamento PIX + tipo 'outro': 'pix_' + valor;
    # demais: tipo+vencimento) — mesma regra do corpo.
    if not payload.get("invoice_number"):
        synthetic = _synthetic_invoice_number(
            payload.get("document_type"), payload.get("amount"),
            payload.get("due_date") or payload.get("issue_date"),
            payload.get("payment_method"))
        if synthetic:
            payload["invoice_number"] = synthetic

    # Honorários: PIX por padrão, EXCETO quando há código de barras / linha digitável
    # de boleto válido — aí paga-se como boleto (honorário emitido em boleto). Boleto
    # vence a regra do PIX; a chave NF-e/CT-e de 44 dígitos não casa (segue pix).
    if (payload.get("document_type") or "").lower() == "honorários":
        payload["payment_method"] = (
            "boleto" if _is_boleto_barcode(payload.get("barcode")) else "pix")

    payload["currency"] = payload.get("currency") or "BRL"
    payload["status"]   = payload.get("status") or "pendente"
    payload["gmail_message_id"] = gmail_message_id
    return payload


def _resolve_supplier_by_payer(ctrl: "SupabaseControl", payload: dict) -> int | None:
    """ULTIMO RECURSO: usa o PAGADOR (payer_name/payer_cnpj — ex.: OTIMOTEX) como
    fornecedor, apenas quando TODAS as outras formas (nome/CNPJ/CPF/e-mail/assunto)
    falharam e o pagador esta claro. Garante que a conta a pagar nunca se perca por
    falta de fornecedor identificavel; o operador reclassifica depois em /consulta.

    Retorna sk_supplier ou None (pagador ausente/indefinido)."""
    payer_name = (payload.get("payer_name") or "").strip()
    payer_cnpj = re.sub(r"\D", "", str(payload.get("payer_cnpj") or ""))
    # filtro de robustez: nome do pagador nunca pode ser um tipo de documento/pagamento.
    if _is_non_supplier_term(payer_name):
        payer_name = ""
    if not payer_name and len(payer_cnpj) != 14:
        return None  # pagador nao esta claro — nao inventa fornecedor
    probe = dict(payload)
    probe["supplier_name"] = payer_name or None
    probe["supplier_cnpj"] = payer_cnpj if len(payer_cnpj) == 14 else None
    probe["supplier_cpf"]  = None
    # 🔴 SEM o e-mail do remetente: a RPC anexa o e-mail recebido ao cadastro que resolveu
    # (_add_supplier_email), e aqui esse cadastro e o da PAGADORA. Era assim que e-mails de
    # terceiros (Panificadora Belga, OBER, cliente Acarolac) iam parar na OTIMOTEX e passavam a
    # sequestrar as contas deles pelo passo de e-mail (limpeza na migration 139). A busca por
    # e-mail ja rodou na chamada principal de _finalize_supplier.
    probe["sender_email"]  = None
    sk = ctrl.resolve_supplier(probe)
    if sk:
        log.info(f"    [FORNECEDOR-PAGADOR] fornecedor ausente — usando o pagador: "
                 f"{(payer_name or payer_cnpj)!r}")
    return sk


def _fixed_chain_sender(sender_email: "str | None", body_text: "str | None") -> "str | None":
    """Endereco de _FIXED_CHAIN_SENDERS que e o remetente imediato ou aparece em QUALQUER linha
    'De:'/'From:' da cadeia encaminhada; None se nenhum. Nao usa _forwarded_sender_email: ela so
    devolve o elo MAIS PROFUNDO, e o Dr. Ricardo pode ter repassado um e-mail do proprio tribunal."""
    sender = (sender_email or "").strip().lower()
    if sender in _FIXED_CHAIN_SENDERS:
        return sender
    for line in _FORWARDED_FROM_BLOCK_RE.findall(body_text or ""):
        for addr in _EMAIL_IN_LINE_RE.findall(line):
            if addr.lower() in _FIXED_CHAIN_SENDERS:
                return addr.lower()
    return None


def _apply_fixed_chain_override(ctrl, payload: dict, body_text: str = "") -> bool:
    """Regra do reembolso: conta do documento vindo de _FIXED_CHAIN_SENDERS fica no cadastro
    desse remetente, com vencimento = dia do recebimento em Brasilia. True quando aplicou.

    Remetente nao cadastrado degrada para a resolucao normal: esta regra nunca cria fornecedor.
    Sem data de chegada valida muda so o fornecedor, sem a flag que desliga as redes de vencimento."""
    addr = _fixed_chain_sender(payload.get("sender_email"),
                               body_text or payload.get("email_body_excerpt"))
    if not addr:
        return False
    lookup = getattr(ctrl, "find_supplier_by_email", None)
    sk_supplier = lookup(addr) if lookup else None
    if not sk_supplier:
        log.warning(f"    [FORNECEDOR-REEMBOLSO] {addr!r} sem cadastro ativo — regra nao aplicada")
        return False
    for col in ("supplier_name", "supplier_cnpj", "supplier_cpf"):
        payload.pop(col, None)
    payload["sk_supplier"] = sk_supplier
    payload[SUPPLIER_SIGNAL_KEY] = SUPPLIER_SIGNAL_FIXED_CHAIN
    cost_center_id, chart_account_id = ctrl.supplier_defaults(sk_supplier)
    if cost_center_id:
        payload["cost_center_id"] = cost_center_id
    if chart_account_id:
        payload["chart_account_id"] = chart_account_id
    received = _received_date_brt(payload.get(RECEIVED_AT_KEY))
    if received:
        payload["due_date"] = received.isoformat()
        payload[DUE_DATE_FIXED_KEY] = True
        kept = _strip_due_date_notes(_without_due_date_markers(payload.get("processing_notes")))
        segments = [seg for seg in _notes_segments(kept)
                    if not seg.startswith(_DUE_DATE_ABSENT_PREFIX)]
        payload["processing_notes"] = _NOTES_SEPARATOR.join([*segments, FIXED_CHAIN_DUE_NOTE])
    log.info(f"    [FORNECEDOR-REEMBOLSO] cadeia de {addr!r} — sk={sk_supplier}, "
             f"vencimento {payload.get('due_date')}")
    return True


def _honorarios_supplier_from_hint(ctrl, body_text: "str | None",
                                   extracted_name: "str | None" = None) -> "int | None":
    """Cadastro nomeado em "p/ fornecedor X" no texto do proprio remetente, ou pelo nome ja
    extraido. So CONSULTA: criar "Wesley" pelo auto-insert duplicaria "Wesley S. Paixão" (sk 1188)."""
    lookup = getattr(ctrl, "find_honorarios_supplier_by_name", None)
    if not lookup:
        return None
    match = _REQUEST_SUPPLIER_HINT_RE.search(_text_above_forward_chain(body_text))
    for name in (match.group(1) if match else None, extracted_name):
        sk_supplier = lookup(name.strip()) if name else None
        if sk_supplier:
            return sk_supplier
    return None


def _finalize_supplier(ctrl: "SupabaseControl", payload: dict, body_text: str = "") -> bool:
    """Resolve o fornecedor (RPC), grava payload['sk_supplier'] e REMOVE as colunas
    denormalizadas supplier_name/supplier_cnpj/supplier_cpf — o fornecedor passa a
    ser referenciado APENAS pela FK sk_supplier (fonte de verdade: tabela supplier).

    Deve ser chamado APOS a validacao 'sem_fornecedor' (que usa os campos brutos
    extraidos) e ANTES de find_financial_duplicate (a dedup casa por sk_supplier).
    Retorna False quando a resolucao falha (chamador trata como erro de gravacao).

    `body_text` e' o corpo do e-mail, usado pelo fallback 1b. Vem por PARAMETRO, e nao
    por payload['email_body_excerpt']: no caminho de ANEXO essa coluna nunca e' povoada
    (FINANCIAL_FIELDS so tem as colunas do CSV do extract_pdf), e povoa-la ali teria
    efeito colateral em apply_contact_writeback, que passaria a varrer o corpo inteiro
    e a ESCREVER contato no cadastro do fornecedor.

    Ordem de fallback (cada um so quando o anterior esgota):
      1. nome/CNPJ/CPF EXTRAIDOS (descartando o nome que for um TIPO de
         documento/pagamento — robustez: 'GNRE'/'BOLETO' nao e fornecedor);
     1b. E-MAIL do remetente ORIGINAL de um bloco ENCAMINHADO no corpo, quando esse
         endereco JA ESTA CADASTRADO num fornecedor ativo — ver o bloco proprio abaixo,
         que explica por que ele roda ANTES da regra de imposto;
      2. nome do ASSUNTO ancorado numa SIGLA de razao social (LTDA/EIRELI/S.A./…)
         — sinal do PROPRIO e-mail (quem o classificou/encaminhou o rotulou), mais
         confiavel que uma linha "De:" solta no corpo, que pode pertencer a um
         TERCEIRO da cadeia (intermediario/repassador), nao ao fornecedor. Roda
         ANTES do fallback pelo corpo para nao regredir casos ja corretos (ex.: id
         401, "FATURAMENTO -- MOVVI LOGISTICA LTDA");
      3. remetente ORIGINAL de um bloco ENCAMINHADO no corpo ('De:'/'From:'
         ancorado em sigla de razao social — _supplier_from_forwarded_sender) —
         usado so quando o ASSUNTO nao tem ancora propria (fallback 2 esgotou);
         cobre o assunto reescrito pelo funcionario que encaminhou (ex.: "boleto
         esquema" em vez do nome completo do fornecedor; caso real: conta 669);
      4. nome derivado do ASSUNTO SEM ancora (heuristica generica, idem filtro de
         tipo) — e-mail interno de pagamento ("PAGAMENTO BOLETO HYOSUNG 181063-3")
         nomeia o favorecido;
      5. e-mail do remetente (nao interno) — dentro da RPC resolve_supplier;
      6. ULTIMO RECURSO: o PAGADOR (payer_name/payer_cnpj, ex.: OTIMOTEX) — so
         quando TODAS as formas acima falham e o pagador esta claro; garante que a
         conta a pagar nunca se perca e fique rastreavel pelo pagador."""
    # 🔴 Cadeia de reembolso vence ate o fornecedor lido do documento — por isso roda antes de
    # tudo. Sem ela o Tribunal impresso no boleto ganhava em has_real_supplier e o 1b nem rodava.
    if _apply_fixed_chain_override(ctrl, payload, body_text):
        return True
    # robustez: um TIPO de documento/pagamento extraido como "fornecedor" e descartado.
    if _is_non_supplier_term(payload.get("supplier_name")):
        payload.pop("supplier_name", None)
    # 🔴 A RAZAO SOCIAL da propria pagadora NAO e o fornecedor — espelho, por NOME, da
    # exclusao por CNPJ logo abaixo. Vale para TODA fonte de nome deste metodo (extraido,
    # assunto ancorado, remetente encaminhado, assunto sem ancora): um assunto como
    # "FATURAMENTO -- TEXTIL E CONFECCOES OTIMOTEX LTDA" chegaria pela ancora de sigla. Na RPC
    # o nome casa por razao social com LIMIT sem ORDER BY, e tres cadastros (1, 4, 404) tinham
    # essa razao social: o fornecedor gravado dependia do plano de execucao.
    own_names = _own_company_names(ctrl)
    # Capturado ANTES da exclusao por razao social logo abaixo: a regra do BENEFICIARIO-PAGADORA
    # precisa do nome que a extracao entregou, inclusive quando ele e a razao social exata.
    extracted_name = payload.get("supplier_name")
    if _is_own_company_name(payload.get("supplier_name"), own_names):
        log.info(f"    [FORNECEDOR] razao social da PAGADORA ignorada como fornecedor: "
                 f"{payload.get('supplier_name')!r} — segue pelos demais sinais")
        payload.pop("supplier_name", None)
    # O CNPJ da PROPRIA empresa pagadora (OTIMOTEX) NAO e o fornecedor. E-mails de
    # faturamento reencaminhados trazem o bloco do destinatario ("TEXTIL E CONF.OTIMOTEX
    # / CNPJ: 47273917/0001-23") e a extracao capturava esse CNPJ como se fosse do
    # fornecedor, gravando a conta sob a OTIMOTEX (sk=1) — quando o favorecido real esta
    # nomeado no assunto (ex.: "MOVVI LOGISTICA LTDA"). Descarta o CNPJ do pagador para
    # que a resolucao siga pelo nome/assunto (a sigla LTDA no assunto costuma nomear o
    # fornecedor real). Nao afeta a regra de imposto nem o fallback de pagador, que
    # gravam OTIMOTEX explicitamente quando NAO ha favorecido.
    # Comparacao pela RAIZ do CNPJ (8 primeiros digitos), NAO pelo numero completo de
    # 14 digitos: OTIMOTEX/LEBIANCO/FARDOS (e outras filiais do mesmo grupo)
    # compartilham a MESMA raiz "47273917", divergindo so no sufixo de filial/DV
    # (0001-23/0002-23/0003-23/...). Um bloco de destinatario com OUTRA filial (ex.:
    # "47273917/0003-95", nao cadastrada em nenhum sk_company) escapava do match exato
    # e era resolvido como fornecedor de verdade — caso real: conta indevida sob o
    # sk_supplier de uma filial da propria OTIMOTEX mal-cadastrada como "fornecedor".
    # Capturado ANTES da exclusao abaixo (que tira o CNPJ do payload): a regra do CONTRIBUINTE,
    # logo depois, precisa saber qual CNPJ a extracao entregou JUNTO do nome.
    extracted_cnpj = re.sub(r"\D", "", str(payload.get("supplier_cnpj") or ""))
    own_cnpj = ctrl.company_cnpj() if hasattr(ctrl, "company_cnpj") else None
    if (own_cnpj and len(own_cnpj) >= 8
            and extracted_cnpj and extracted_cnpj[:8] == own_cnpj[:8]):
        payload.pop("supplier_cnpj", None)
        log.info("    [FORNECEDOR] CNPJ do pagador (OTIMOTEX, mesma raiz/filial) "
                 "ignorado como fornecedor — segue pelo nome/assunto")
    # 🔴 GUIA DE TRIBUTO com CNPJ extraido de uma PAGADORA: o CNPJ e do CONTRIBUINTE e sai
    # SEMPRE. Mantido, ele casaria a OTIMOTEX no passo de CNPJ da RPC, que vem ANTES do nome — um
    # favorecido real lido junto nunca seria consultado.
    # O NOME decide entre os dois casos que a extracao produz com esse CNPJ:
    #   * nome do CONTRIBUINTE (a pagadora na grafia da guia — `_is_contribuinte_name`) → sai
    #     tambem, e a regra de imposto abaixo grava a OTIMOTEX. Sem isto, o nome ia a RPC e casava
    #     por TEXTO um cadastro-apelido: "TEXTIL E CONFECES OTIMOTEX LTDA" criou o sk 1400 e 13
    #     guias cairam fora do sk 1 (sk 4, 1400, 1415 — dados na migration 140);
    #   * nome de um FAVORECIDO REAL ("SECRETARIA DA FAZENDA…", "PREFEITURA…") → o FAVORECIDO
    #     VENCE: fica no payload e resolve o fornecedor pela RPC, como toda guia com favorecido.
    # So em guia de tributo: nela o contribuinte e SEMPRE a pagadora. Num boleto, o CNPJ da
    # LE BLANC (raiz propria) e de FORNECEDOR legitimo (aluguel) e continua valendo.
    if (_is_tax_document(payload.get("document_type"))
            and len(extracted_cnpj) == 14
            and extracted_cnpj[:8] in _payer_cnpj_roots(ctrl)):
        payload.pop("supplier_cnpj", None)
        payload.pop("supplier_cpf", None)
        nome = payload.get("supplier_name")
        if _is_contribuinte_name(nome, payload.get("payer_name"), own_names,
                                 _own_brand_tokens(ctrl)):
            payload.pop("supplier_name", None)
            log.info(f"    [FORNECEDOR-CONTRIBUINTE] guia de tributo com o CNPJ de uma pagadora "
                     f"({extracted_cnpj[:8]}…) — contribuinte {nome!r} nao e fornecedor")
        elif str(nome or "").strip():
            log.info(f"    [FORNECEDOR-FAVORECIDO] guia de tributo com o CNPJ do contribuinte "
                     f"({extracted_cnpj[:8]}…) e o favorecido real {nome!r} — o favorecido vence")
    # 🔴 BENEFICIARIO = a PROPRIA PAGADORA, fora de guia de tributo → OTIMOTEX (sk 1). Decisao do
    # usuario (2026-09-15, conta 933): o boleto "BOLETOS SAMUEL - SHADOW 3" imprime como
    # beneficiario "CONFECCOES OTIMOTEX - CNPJ 47.273.917/0001-23" e como pagador um TERCEIRO. O
    # CNPJ saia pela raiz, o nome curto ia a RPC e criava o cadastro-apelido 1227 (migration 141) —
    # e, removido, o apelido continuaria casando: a RPC ignora deleted_at no passo por nome.
    # As tres condicoes de `_beneficiary_is_own_payer` sao CUMULATIVAS. A do PAGADOR DE OUTRA RAIZ
    # e a que separa "a OTIMOTEX e a credora" de "a extracao copiou o bloco do DESTINATARIO"
    # (fatura reencaminhada com o favorecido no assunto — MOVVI), onde o pagador e a OTIMOTEX.
    # 🔴 NAO herda o default de classificacao do sk 1 (RH / Vale Alimentacao): foi o plano errado
    # imposto nas contas 895/1396. Sem ele a conta nasce com o sentinela 0, para curadoria.
    if (not _is_tax_document(payload.get("document_type"))
            and _beneficiary_is_own_payer(extracted_name, extracted_cnpj, payload, own_cnpj,
                                          own_names, _own_brand_tokens(ctrl))):
        for col in ("supplier_name", "supplier_cnpj", "supplier_cpf"):
            payload.pop(col, None)
        payload["sk_supplier"] = OTIMOTEX_SK_SUPPLIER
        log.info(f"    [FORNECEDOR-BENEFICIARIO-PAGADORA] beneficiario {extracted_name!r} com o CNPJ "
                 f"da pagadora e pagador terceiro — gravando OTIMOTEX (sk={OTIMOTEX_SK_SUPPLIER})")
        return True
    # 🔴 Chave PIX do PROPRIO fornecedor pessoa fisica: o corpo a descartou por haver nome (pode
    # ser de terceiro); ela volta so se o cadastro confirmar que o CPF ja e deste fornecedor.
    # Sem isto a conta 1677 ia a RPC so pelo nome, e uma grafia nova criaria cadastro duplicado.
    # Fora de guia de tributo: ali o CPF/CNPJ do documento e do contribuinte.
    if (str(payload.get("supplier_name") or "").strip()
            and not payload.get("supplier_cnpj") and not payload.get("supplier_cpf")
            and not _is_tax_document(payload.get("document_type"))):
        own_pix_cpf = _confirmed_pix_key_cpf(ctrl, payload.get("supplier_name"),
                                             body_text or payload.get("email_body_excerpt"))
        if own_pix_cpf:
            payload["supplier_cpf"] = own_pix_cpf
            log.info("    [FORNECEDOR-PIX] chave PIX do corpo confirmada no cadastro de "
                     f"{payload.get('supplier_name')!r} — CPF volta a identificar")
    has_real_supplier = any(str(payload.get(k) or "").strip()
                            for k in ("supplier_name", "supplier_cnpj", "supplier_cpf"))
    # 🔴 Honorarios sem CNPJ/CPF: o cadastro nomeado vence ANTES de qualquer caminho da RPC, cujo
    # auto-insert criaria "Wesley" ao lado de "Wesley S. Paixão". Nome sem cadastro segue adiante.
    cites_honorarios = _cites_honorarios(payload.get("subject"),
                                         body_text or payload.get("email_body_excerpt"))
    if cites_honorarios and not (payload.get("supplier_cnpj") or payload.get("supplier_cpf")):
        sk_named = _honorarios_supplier_from_hint(ctrl, body_text, payload.get("supplier_name"))
        if sk_named:
            for col in ("supplier_name", "supplier_cnpj", "supplier_cpf"):
                payload.pop(col, None)
            payload["sk_supplier"] = sk_named
            log.info(f"    [FORNECEDOR-HONORARIOS] cadastro nomeado no e-mail: sk={sk_named}")
            cost_center_id, chart_account_id = ctrl.supplier_defaults(sk_named)
            if cost_center_id:
                payload["cost_center_id"] = cost_center_id
            if chart_account_id:
                payload["chart_account_id"] = chart_account_id
            return True
    # ── fallback 1b: E-MAIL do remetente ORIGINAL do bloco ENCAMINHADO ──────────────
    # Caso real (conta 1101): o despachante manda a guia da Junta Comercial para a
    # funcionaria, que a encaminha. O PDF de guia NAO traz favorecido e o remetente
    # imediato e' interno, entao o "De:" da cadeia e' o unico sinal do credor.
    #
    # 🔴 RODA ANTES DA REGRA DE IMPOSTO, e esse e' o ponto todo: a regra abaixo faz
    # `return True` INCONDICIONAL, de modo que tudo depois dela e' inalcancavel para
    # guia de tributo sem favorecido — exatamente o caso que este bloco resolve. A 1101
    # foi gravada sob a OTIMOTEX com a classificacao default dela (Recursos Humanos /
    # Festas e Confraternizacoes) numa guia da Junta Comercial.
    #
    # 🔴 SO IDENTIFICA, NUNCA CRIA. `find_supplier_by_email` e' consulta pura (RPC da
    # migration 134). Trocar por `resolve_supplier` COMPILA e passa nos testes de
    # caminho feliz, mas faria QUALQUER pessoa que encaminhasse uma guia virar
    # fornecedor no primeiro e-mail, pelo auto-insert.
    #
    # 🔴 POR QUE NAO REGRIDE OS CASOS QUE A REGRA DE IMPOSTO PROTEGE (id 374 e familia,
    # em tests/test_supplier_imposto.py): este bloco exige, CUMULATIVAMENTE, (a) nenhum
    # favorecido extraido, (b) uma linha "De:" cujo dominio NAO seja interno, (c) um
    # endereco de e-mail nessa linha e (d) esse endereco JA CADASTRADO e ATIVO em
    # `supplier`. "PAGAMENTO IMPOSTOS" com pagador OTIMOTEX falha em (b)/(c)/(d) e cai
    # na regra de imposto como antes; encaminhador nao cadastrado, idem.
    #
    # 🔴 E POR QUE NAO REGRIDE A LICAO DA CONTA 401 (assunto vence "De:" de TERCEIRO):
    # rodar antes da regra de imposto significa rodar antes do fallback 2, e sem a guarda
    # abaixo um intermediario CADASTRADO venceria um assunto ja correto ("FATURAMENTO --
    # MOVVI LOGISTICA LTDA"), atribuindo a conta ao fornecedor errado EM SILENCIO — pior
    # que o bug original. A guarda separa os dois mundos:
    #   * GUIA DE TRIBUTO: o assunto NUNCA foi fonte aqui (a regra de imposto o
    #     curto-circuita de proposito, porque assunto de guia produz fornecedor-lixo tipo
    #     "IMPOSTOS"), entao nao ha precedencia a regredir — o 1b so concorre com OTIMOTEX;
    #   * QUALQUER OUTRO documento: o 1b so entra quando o ASSUNTO NAO TEM ancora propria
    #     de sigla de razao social, preservando exatamente a ordem documentada
    #     (assunto ancorado > linha "De:" da cadeia).
    _subject_anchor = _supplier_name_by_legal_suffix(payload.get("subject"))
    _subject_has_anchor = (bool(_subject_anchor)
                           and not _is_non_supplier_term(_subject_anchor)
                           and not _is_own_company_name(_subject_anchor, own_names))
    if not has_real_supplier and (_is_tax_document(payload.get("document_type"))
                                  or not _subject_has_anchor):
        fwd_email = _forwarded_sender_email(body_text or payload.get("email_body_excerpt"))
        # getattr: ctrl de teste/legado pode nao ter o metodo — degrada para o
        # comportamento anterior em vez de estourar AttributeError no meio da gravacao.
        lookup = getattr(ctrl, "find_supplier_by_email", None)
        sk_fwd = lookup(fwd_email) if (fwd_email and lookup) else None
        if sk_fwd:
            for col in ("supplier_name", "supplier_cnpj", "supplier_cpf"):
                payload.pop(col, None)
            payload["sk_supplier"] = sk_fwd
            # 🔴 MARCA O SINAL COMO FRACO — e nao e' cosmetico: e' o que impede
            # apply_forced_classification de fazer WRITE-BACK no cadastro deste
            # fornecedor. Ver SUPPLIER_SIGNAL_WEAK e o bloco em apply_forced_classification.
            payload[SUPPLIER_SIGNAL_KEY] = SUPPLIER_SIGNAL_FORWARDED_EMAIL
            log.info(f"    [FORNECEDOR-ENCAMINHADO-EMAIL] remetente original {fwd_email!r} "
                     f"casa o fornecedor cadastrado sk={sk_fwd}")
            cost_center_id, chart_account_id = ctrl.supplier_defaults(sk_fwd)
            if cost_center_id:
                payload["cost_center_id"] = cost_center_id
            if chart_account_id:
                payload["chart_account_id"] = chart_account_id
            return True
    # Regra de IMPOSTO: guia de tributo (darf/das/gnre/gare/dare/iss/...) SEM favorecido
    # real extraido do documento — o credor e o orgao arrecadador (Fisco), que a
    # extracao nao captura. Lanca sob a OTIMOTEX (a empresa pagadora) em vez de derivar
    # um "fornecedor" generico do assunto (ex.: "IMPOSTOS", "GNRE -PAGAMENTO", "DARE -
    # REF"). Curto-circuita os fallbacks de assunto e pagador. Favorecido real extraido
    # (ex.: "PREFEITURA DE SP") NAO dispara a regra e e preservado.
    if not has_real_supplier and _is_tax_document(payload.get("document_type")):
        for col in ("supplier_name", "supplier_cnpj", "supplier_cpf"):
            payload.pop(col, None)
        payload["sk_supplier"] = OTIMOTEX_SK_SUPPLIER
        log.info("    [FORNECEDOR-IMPOSTO] guia de tributo sem favorecido — "
                 f"gravando OTIMOTEX (sk={OTIMOTEX_SK_SUPPLIER})")
        cost_center_id, chart_account_id = ctrl.supplier_defaults(OTIMOTEX_SK_SUPPLIER)
        if cost_center_id:
            payload["cost_center_id"] = cost_center_id
        if chart_account_id:
            payload["chart_account_id"] = chart_account_id
        return True
    # fallback 2: nome do ASSUNTO ancorado em sigla de razao social — sinal do PROPRIO
    # e-mail, mais confiavel que uma linha "De:" solta no corpo (que pode ser de um
    # TERCEIRO da cadeia). Roda ANTES do fallback pelo corpo para nao regredir casos
    # ja corretos (ex.: id 401, "MOVVI LOGISTICA LTDA" no assunto).
    # `_subject_anchor`/`_subject_has_anchor` ja foram calculados acima, para a guarda do
    # fallback 1b — reusados aqui em vez de recomputados. Sao seguros: derivam so de
    # payload["subject"], que nenhum bloco entre os dois pontos altera.
    if not has_real_supplier:
        if _subject_has_anchor:
            payload["supplier_name"] = _subject_anchor
            has_real_supplier = True
            log.info(f"    [FORNECEDOR-ASSUNTO-SIGLA] nome ancorado em sigla no "
                     f"assunto: {_subject_anchor!r}")
    # fallback 3: remetente ORIGINAL de um bloco ENCAMINHADO no corpo ('De:'/'From:'
    # ancorado em sigla de razao social) — so quando o assunto NAO tem ancora propria
    # (fallback 2 esgotou). So dispara quando o e-mail tem corpo (email_body_excerpt,
    # gravado por extract_from_email_body).
    if not has_real_supplier:
        guessed = _supplier_from_forwarded_sender(payload.get("email_body_excerpt"))
        if guessed and not _is_own_company_name(guessed, own_names):
            payload["supplier_name"] = guessed
            has_real_supplier = True
            log.info(f"    [FORNECEDOR-ENCAMINHADO] nome do remetente original "
                     f"(corpo encaminhado): {guessed!r}")
    # fallback 4: nome do assunto SEM ancora (heuristica generica, tambem filtra tipo
    # de documento/pagamento) — fallback 2 ja tentou a ancora e esgotou. 🔴 Fora da citacao de
    # honorarios: ali o assunto e livre ("Reuniao de sexta") e o auto-insert o tornaria fornecedor.
    if not has_real_supplier and not cites_honorarios:
        guessed = _supplier_name_from_subject(payload.get("subject"))
        if guessed and not _is_own_company_name(guessed, own_names):
            payload["supplier_name"] = guessed
            log.info(f"    [FORNECEDOR-ASSUNTO] nome derivado do assunto: {guessed!r}")
    # 🔴 FALHA da RPC NAO e "fornecedor nao encontrado". So o None (recusa por falta de
    # identificador) segue para o pagador; SupplierResolutionError devolve False e a conta vai a
    # /erros com o motivo. Contas 895/1396: o auto-insert estourava o VARCHAR(60) com o nome do
    # beneficiario, a falha virava None e o boleto do sindicato era lancado sob a OTIMOTEX, com
    # o plano dela, sem erro. Uma linha a revisar em /erros e melhor que a conta no credor errado.
    try:
        sk_supplier = ctrl.resolve_supplier(payload)  # fallback 5: e-mail do remetente (na RPC)
        # fallback 6: PAGADOR (ultimo recurso) — esgotaram nome/CNPJ/CPF/e-mail/assunto/corpo.
        if not sk_supplier:
            sk_supplier = _resolve_supplier_by_payer(ctrl, payload)
    except SupplierResolutionError as e:
        payload[SUPPLIER_ERROR_KEY] = str(e)
        log.exception("    [FORNECEDOR] resolucao FALHOU — a conta NAO cai no pagador")
        sk_supplier = None
    for col in ("supplier_name", "supplier_cnpj", "supplier_cpf"):
        payload.pop(col, None)
    # 🔴 Honorarios geram conta mesmo sem identificador (e-mail 1720, R$ 450,00, perdido em
    # silencio). So com a RECUSA da RPC: a FALHA dela segue para /erros, como acima. Sem cadastro
    # unico fica sob a OTIMOTEX, sem o default dela (migration 141) e com nota para curadoria.
    if not sk_supplier and SUPPLIER_ERROR_KEY not in payload and cites_honorarios:
        payload["sk_supplier"] = OTIMOTEX_SK_SUPPLIER
        payload[SUPPLIER_UNIDENTIFIED_KEY] = True
        prev = payload.get("processing_notes")
        payload["processing_notes"] = (f"{prev}{_NOTES_SEPARATOR}{HONORARIOS_SUPPLIER_NOTE}"
                                       if prev else HONORARIOS_SUPPLIER_NOTE)
        log.warning("    [FORNECEDOR-HONORARIOS] sem fornecedor identificado — OTIMOTEX, "
                    "com nota para revisao")
        return True
    if not sk_supplier:
        return False
    payload["sk_supplier"] = sk_supplier
    # Default de classificacao contabil do fornecedor (migration 052): a nova conta
    # herda cost_center_id/chart_account_id do supplier quando > 0. Ausentes => a
    # coluna NOT NULL DEFAULT 0 do banco assume 0 (nao enviamos None, que violaria o
    # NOT NULL). So leitura — o write-back (modal) e responsabilidade da Next API.
    cost_center_id, chart_account_id = ctrl.supplier_defaults(sk_supplier)
    if cost_center_id:
        payload["cost_center_id"] = cost_center_id
    if chart_account_id:
        payload["chart_account_id"] = chart_account_id
    return True


def _to_decimal(value, default):
    """Converte texto/numero em float (2 casas) ou retorna default."""
    if value is None:
        return default
    s = str(value).strip().replace(",", ".")
    if s == "" or s.lower() in ("none", "nan", "null"):
        return default
    try:
        return round(float(s), 2)
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Extracao a partir do corpo do e-mail (sem anexo valido)
# ---------------------------------------------------------------------------
# Pedido informal de pagamento a fornecedor — nome, valor e dados bancarios no
# proprio corpo da mensagem (geralmente PIX), sem PDF anexado. O schema ja
# reserva extraction_source='email_body' para esse caso (migration 001).
#
# Rotulo de fornecedor no inicio de uma linha do corpo. Inclui os termos pedidos
# pelo usuario (fornecedor/responsavel/prestador/nome) + variantes ja usadas.
# O separador ":"/"-" e OPCIONAL (pode vir so um espaco, ex.: "Nome MATEUS ...").
# Para NAO capturar continuacoes de frase ("Responsável pela compra", "Empresa de
# transporte"), o valor deve comecar por LETRA MAIUSCULA ou digito (nome proprio):
# o char class `[A-ZÀ-Þ0-9]` e case-SENSITIVE (so o rotulo e case-insensitive via
# `(?i:...)`); `\b` evita casar o rotulo como prefixo ("Nomeação").
_BODY_NAME_RE    = re.compile(
    r"^[ \t]*"
    r"(?i:fornecedor|favorecido|benefici[aá]rio|cedente|raz[aã]o\s+social|"
    r"empresa|nome|respons[aá]vel|prestador)"
    r"\b[ \t]*[:\-]?[ \t]*([A-ZÀ-Þ0-9][^\r\n]*?)[ \t\r]*$",
    re.MULTILINE,
)
# BLOCO rotulado "Dados do emissor/beneficiario/cedente/sacador" — o nome vem na LINHA
# SEGUINTE, nao na mesma (o webmail achata a tabela HTML). _BODY_NAME_RE exige o valor na
# MESMA linha, entao nao alcanca este layout: na conta 694 o fornecedor real
# ("AGENCIA K1 DIGITAL WEBSITES E MARKETING") estava logo abaixo de "Dados do emissor" e
# foi ignorado, e o nome acabou derivado do assunto — virando lixo.
# Aceita as duas formas (mesma linha ou proxima) e exige, como _BODY_NAME_RE, que o valor
# comece por MAIUSCULA/digito (char class case-SENSITIVE) para nao capturar prosa.
#
# So rotulos de BLOCO ("dados do ..."): "emitido por" ficaria de fora de proposito —
# no rodape aparece "Este boleto foi emitido por www.sejaefi.com.br", que e a PLATAFORMA,
# nao o fornecedor.
# O `(?:\r?\n[ \t]*){0,2}` aceita o valor na MESMA linha (0), na linha SEGUINTE (1) ou
# apos UMA linha em branco (2) — limite baixo de proposito: alem disso o texto capturado
# ja nao e o valor do rotulo, e sim uma linha distante.
#
# LAYOUT EM TABELA (conta 766 em diante): "Dados do emissor / Nome / Telefone / AGENCIA K1…
# / (87) 98862-0378" — a linha de CABECALHO vem antes dos valores. O regex PULA ate
# _FIELD_LABEL_MAX_SKIP linhas que sao so rotulo (_FIELD_LABEL_TERMS) e o lookahead
# negativo PROIBE que o valor capturado seja um rotulo — sem ele, o backtracking desfaria o
# pulo e voltaria a capturar "Nome". O teto e baixo pelo mesmo motivo do {0,2}: um cabecalho
# real tem poucas colunas.
_FIELD_LABEL_MAX_SKIP = 4
_FIELD_LABEL_LINE = (r"(?:" + "|".join(_accent_tolerant_pattern(t) for t in _FIELD_LABEL_TERMS)
                     + r")[ \t]*:?[ \t\r]*")
_BODY_ISSUER_RE = re.compile(
    r"(?im)^[ \t]*dados\s+do\s+(?:emissor|benefici[aá]rio|cedente|sacador)"
    r"[ \t]*:?[ \t]*(?:\r?\n[ \t]*){0,2}"
    r"(?:" + _FIELD_LABEL_LINE + r"\n[ \t]*(?:\r?\n[ \t]*)?){0," + str(_FIELD_LABEL_MAX_SKIP) + r"}"
    r"(?!" + _FIELD_LABEL_LINE + r"$)"
    r"([A-ZÀ-Þ0-9][^\r\n]*?)[ \t\r]*$")
# Valor monetario. Tolera separadores entre "R$" e o numero ("R$:", "R$ -")
# porque varios e-mails internos escrevem "R$:  297,08".
_BODY_AMOUNT_RE  = re.compile(r"R\$\s*[:\-]?\s*([\d.,]+)")
# Valor rotulado como "Total" / "Valor Total" — tem PRECEDENCIA: quando o corpo
# lista parcelas somadas/subtraidas, o total e o valor a pagar (nao a 1a parcela).
_BODY_TOTAL_RE   = re.compile(
    r"(?i)(?:valor\s+)?total\s*[:\-]?\s*R\$\s*[:\-]?\s*([\d.,]+)")
# Valor LIQUIDO / A PAGAR — o montante EFETIVO do documento (apos descontos). Tem
# precedencia MAXIMA (antes de "Total" e da soma). Rotulos que denotam o unico
# valor a pagar, jamais uma parcela. Cobre faturas que REPETEM o mesmo valor em
# varios rotulos (ex.: Rodonaves "Valor da fatura" == "Valor liquido"), que a soma
# das parcelas duplicava; e, quando ha desconto, o liquido e o correto (nao o bruto).
# So os rotulos INEQUIVOCOS do valor final: "liquido" e "a pagar". NAO inclui
# "valor da fatura"/"do documento"/"do boleto" (podem ser o BRUTO, antes de juros)
# — se ha varios rotulos com o MESMO valor, a dedup da soma (regra 2) ja resolve;
# se ha desconto real, so o "liquido"/"a pagar" e a fonte de verdade.
_BODY_NET_RE     = re.compile(
    r"(?i)valor\s+(?:l[ií]quido|a\s+pagar)"
    r"\s*[:\-]?\s*R\$\s*[:\-]?\s*([\d.,]+)")
# Valor ROTULADO sem "R$" (ex.: "Valor 50,00", "Valor: 1.250,00", "Total 304,04",
# "o valor de 172,39"). So usado como FALLBACK quando nao ha nenhum valor com "R$".
# Exige o rotulo (valor/total) E o formato monetario BR com EXATAMENTE 2 casas
# decimais — assim nao captura numeros soltos (quantidades, "NF 1087", datas).
# Tolera um conectivo curto (de/da/do) entre o rotulo e o numero ("valor de 172,39")
# sem casar substring ("valor desconto" nao casa: o numero nao segue o conectivo).
# group(1)=rotulo, group(2)=numero. "Total"/"Valor Total" tem precedencia sobre "Valor".
# Aceita 2-3 casas decimais: o 3º digito e digitacao com zero a mais (ex.: "VALOR:
# 1.799,960" → 1799,96, id 186) — o _brl_to_decimal normaliza. Continua exigindo >=2
# casas (nao captura numero solto/quantidade/"NF 1087").
_BODY_LABELED_AMT_RE = re.compile(
    r"(?i)\b(valor\s+total|total|valor)\b(?:\s+(?:de|da|do))?\s*[:\-]?\s*"
    r"(\d{1,3}(?:\.\d{3})*,\d{2,3}|\d+,\d{2,3})(?!\d)")
# Tabela de boletos/parcelas no corpo: cada título é uma sequência de 6 campos —
# documento, parcela, emissão (data), vencimento (data), valor (R$) e dias — que o
# webmail quebra em linhas separadas (\r). Detecta a OBER e similares. A linha
# "Total R$ ..." NÃO casa (não tem documento/parcela/datas antes). Usada para criar
# UMA conta por boleto — nunca uma conta somada com o total (regra de negócio).
_BODY_INSTALLMENTS_RE = re.compile(
    r"(\d{4,})\s+(\d{1,3})\s+(\d{2}/\d{2}/\d{2,4})\s+(\d{2}/\d{2}/\d{2,4})\s+"
    r"R\$\s*([\d.]*\d,\d{1,2})\s+\d{1,4}")
# Tabela de FATURAS no corpo (variante sem parcela/dias): cada titulo e a sequencia
# documento, emissao (data), vencimento (data) e valor (R$) — os demais campos da
# linha (desconto, link "VISUALIZAR", linha digitavel) vem depois e nao entram aqui.
# Caso real (MOVVI, conta 693): o webmail achata a tabela HTML em uma linha por
# CAMPO, entao os rotulos ficam TODOS no cabecalho e os regex ancorados em rotulo
# (_BODY_ISSUE_RE / _BODY_DUE_RE / _BODY_INVOICE_RE) nao alcancam os valores — o
# vencimento caia no fallback (data do e-mail) e o n do documento virava sintetico.
# A propria FORMA da linha (doc + 2 datas + R$ valor, so espacos entre os campos) e
# o que a identifica, sem depender de rotulo.
# Guardas contra falso positivo:
#   (?<![\w/-])       — o documento comeca em inicio de campo (nao no meio de um token)
#   (?=[\w./-]*\d)    — o documento contem ao menos um digito (descarta palavra solta)
#   {3,}              — >= 4 caracteres, para NAO casar a coluna 'Parcela' ('001') da
#                        tabela da OBER, cujo layout tem 6 campos (_BODY_INSTALLMENTS_RE)
# Valor com virgula (BR, '1.234,56') ou ponto ('181.90', como a MOVVI escreve) —
# _brl_to_decimal normaliza os dois.
_BODY_INVOICE_ROW_RE = re.compile(
    r"(?<![\w/-])((?=[A-Za-z0-9._/-]*\d)[A-Za-z0-9][A-Za-z0-9._/-]{3,})\s+"
    r"(\d{2}/\d{2}/\d{2,4})\s+"
    r"(\d{2}/\d{2}/\d{2,4})\s+"
    r"R\$\s*(\d[\d.,]*)")
# Data pura NAO e numero de documento (a classe do documento aceita '/' e digitos,
# entao 'dd/mm/aaaa' casaria a captura) — descartada em _extract_body_invoice_rows.
_BODY_DATE_ONLY_RE = re.compile(r"\d{2}/\d{2}/\d{2,4}")
# Teto do segmento em que se procura a linha digitavel da ULTIMA linha da tabela (as
# demais sao delimitadas pela linha seguinte). Na tabela real (MOVVI) a distancia do
# documento ate a linha digitavel da mesma fatura e ~120 caracteres; 500 e folgado para
# variacoes de layout e ainda impede alcancar o rodape do e-mail.
_INVOICE_ROW_BARCODE_WINDOW = 500
_BODY_PIX_RE     = re.compile(r"\bpix\b", re.IGNORECASE)
_BODY_DUE_RE     = re.compile(r"(?i)venc(?:imento|to)?\D{0,15}?(\d{2}/\d{2}/\d{2,4})")
# "DATA (PARA/DE/DO) PAGAMENTO: DD/MM/AA" — rotulo de vencimento usado nas notas
# internas de pagamento (ex.: "DATA PARA PAGAMENTO: 22/06/26", id 186). Fallback
# apos "vencimento" e antes de usar a data de emissao/extracao.
_BODY_PAYDATE_RE = re.compile(
    r"(?i)data\s+(?:para|de|do)?\s*pagamento\D{0,10}?(\d{2}/\d{2}/\d{2,4})")
_BODY_ISSUE_RE   = re.compile(r"(?i)emiss[aã]o\D{0,10}?(\d{2}/\d{2}/\d{2,4})")
_BODY_INVOICE_LABEL = r"(?i)\b(?:nf(?:[- ]?e)?|nota\s+fiscal|fatura\s+n[º°.]?)\s*[n°.:]?\s*"
_BODY_INVOICE_RE = re.compile(_BODY_INVOICE_LABEL + r"(\d{3,})")
# Numero CURTO (1-2 digitos) tambem e numero de nota: as notas internas de pagamento da LE
# BIANCO citam "NF 57", "NF 11" — so com `\d{3,}` as 9 contas desse formato nasceram com o
# no SINTETICO 'pix_R$ ...' (varredura de 1.992 corpos, 2026-11-09).
# 🔴 E o ULTIMO recurso (_short_body_invoice_number), nunca uma alternativa dentro do regex
# acima: os avisos de NF-e autorizada imprimem "Serie da Nota Fiscal: 1" ANTES de "Numero da
# Nota Fiscal: 1792" (e-mails 161/1592), e o curto, chegando primeiro, roubava o numero.
# 🔴 O curto NAO pode vir colado a "-"/"/"/"."/"," + digito NA MESMA LINHA: ai ele e a SERIE
# de um par serie-numero ("NFe 1 - 000137869", "NF-e: 1-00002512"), fracao ou decimal. `[ \t]`,
# nunca `\s`: "NF 11.\n06/11/2026" e a nota 11 fechando a frase, com a data embaixo.
_BODY_INVOICE_SHORT_RE = re.compile(
    _BODY_INVOICE_LABEL + r"(\d{1,2})(?!\d|[ \t]*[-/.,][ \t]*\d)")
# "Serie da Nota Fiscal: 1" / "Serie NF 1" — o rotulo de SERIE logo antes, na mesma linha.
_BODY_SERIES_PREFIX_RE = re.compile(r"(?i)\bs[ée]rie\b[^\n\d]{0,10}\Z")
_BODY_SERIES_LOOKBEHIND = 20
# Nº de documento rotulado EXPLICITAMENTE como "Número do documento" — valor
# ALFANUMÉRICO (ex.: boleto Sabesp "SOR202659903949", CATAGUASES "014696-001").
# Usado como fallback quando _BODY_INVOICE_RE (NF/fatura + dígitos) não casa.
# Conservador de propósito: só o rótulo "número do documento" (varredura confirmou
# 0 falso positivo; rótulos frouxos como "documento nº" capturavam "Banco").
_BODY_DOCNUM_RE  = re.compile(
    r"(?i)n[uú]mero\s+do\s+documento\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9./-]{3,})")
# "Fatura No: 20880" — variante de "fatura Nº" escrita por extenso ("No"), sem o
# sinal º/°. _BODY_INVOICE_RE exige "n" seguido OPCIONALMENTE por º/°/. e depois
# digitos; o "o" literal de "No" nao esta nessa classe e quebra o match (o "o"
# fica sem consumir, e os digitos nao vem logo em seguida). Fallback de
# precedencia MAIS BAIXA (so quando _BODY_INVOICE_RE e _BODY_DOCNUM_RE nao acham
# nada) — caso real: lembrete periodico da Contabil Esquema ("Fatura No: 20880",
# contas 668/669). Exige digitos logo apos (so espaco/':'/'-' no meio) para nao
# casar "fatura no valor de..."/"fatura no total de...".
_BODY_INVOICE_NO_RE = re.compile(r"(?i)\bfatura\s+no?\.?\s*[:\-]?\s*(\d{3,})")
# "Cobranca N 1040983896" — identificador da COBRANCA nas plataformas de assinatura
# (Efi/Gerencianet e afins). O \s* aceita quebra de linha entre o rotulo e o "N", porque
# o webmail achata a tabela HTML ("Cobranca\n N 1040983896" — conta 694).
#
# NAO capturar "Assinatura N" (nao regredir): o numero da ASSINATURA e o mesmo em TODAS
# as cobrancas do contrato, entao usa-lo como invoice_number faria a cobranca do mes
# seguinte DEDUPLICAR contra a anterior (impressao 2: fornecedor+numero+valor) e o titulo
# seria PERDIDO em silencio. O numero da COBRANCA e unico por parcela — e o correto.
_BODY_CHARGE_NUM_RE = re.compile(r"(?i)\bcobran[çc]a\s*n[º°]?\.?\s*[:\-]?\s*(\d{4,})")
# ID estável da fatura no link da SIEG (app.sieg.com/faturas?bill=NNN). Sem nº de
# documento no texto, é o identificador que faz os DOIS lembretes da mesma fatura
# ("Vencimento Próximo" + "Hoje") deduplicarem — antes geravam 2 contas/mês porque
# o corpo só tinha data relativa ("vence hoje") → nº fabricado por data divergia.
_BODY_SIEG_BILL_RE = re.compile(r"app\.sieg\.com/faturas\?bill=(\d+)", re.IGNORECASE)
# CNPJ: o "/NNNN-NN" e altamente distintivo — baixo risco de falso positivo.
_BODY_CNPJ_RE    = re.compile(r"\b\d{2}\.?\d{3}\.?\d{3}/\d{4}-?\d{2}\b")
# CPF: so quando rotulado, para nao casar outros numeros de 11 digitos.
_BODY_CPF_RE     = re.compile(r"(?i)cpf\D{0,5}(\d{3}\.?\d{3}\.?\d{3}-?\d{2})")
# "Pix CPF:", "chave Pix CPF", "PIX (CPF):" — o rotulo CPF e o TIPO DA CHAVE PIX, nao a
# identidade do fornecedor. Testado no trecho imediatamente ANTERIOR ao rotulo, na mesma linha.
# 🔴 `\Z`, nunca `$`: o `$` do Python casa ANTES de um "\n" final, e "via pix.\nCPF:" contaria.
_BODY_PIX_KEY_PREFIX_RE = re.compile(r"(?i)\bpix\b[^\n\d]{0,15}\Z")
_BODY_PIX_KEY_LOOKBEHIND = 25
# A mesma marca DEPOIS do numero: "CPF 021.797.821-52 (PIX)", "CPF: ... - chave pix". 🔴 Nunca
# "PIX:" com dois-pontos: ali comeca o rotulo de OUTRA chave na mesma linha ("CPF: X  PIX: e-mail"),
# e o CPF continua sendo a identidade.
_BODY_PIX_KEY_SUFFIX_RE = re.compile(r"(?i)\A[ \t]*[(\-–]?[ \t]*(?:chave[ \t]+)?pix\b(?![ \t]*:)")
_BODY_PIX_KEY_LOOKAHEAD = 20
# Linha digitavel / codigo de barras de boleto (47) ou guia de arrecadacao (48).
_BODY_BARCODE_RE = re.compile(
    r"(?i)(?:linha\s+digit[aá]vel|c[oó]digo\s+de\s+barras)\D{0,10}([\d.\s]{47,60})"
)
# Fallback de nome do fornecedor (sem rotulo e sem CNPJ/CPF), em ordem de confianca:
#   1) "pix/pagar/transferir ... p/|para <Nome>" — destinatario do pagamento.
#   2) Assinatura titulada "Prof./Dr./Sr. <Nome>" — quem prestou o servico.
# Caso classico: honorarios de profissional ("pix p/ Wesley" + "Prof. Wesley S. Paixao").
# Tokens capitalizados (preservam acento); o verbo/rotulo e case-insensitive.
_NAME_TOKEN = r"[A-ZÀ-Ý][A-Za-zÀ-ÿ.'-]+"
_NAME_SEQ   = r"(" + _NAME_TOKEN + r"(?:\s+" + _NAME_TOKEN + r"){0,3})"
_BODY_PAYTO_RE = re.compile(
    r"(?i:\b(?:pix|pag\w*|transfer\w*|dep[oó]sit\w*)\b)[^.\n]{0,15}?"
    r"(?i:p/|\bpra\b|\bpara\b)\s+" + _NAME_SEQ
)
_BODY_SIGN_RE  = re.compile(r"(?i:\b(?:prof|dr|dra|sr|sra)\b)\.?\s+" + _NAME_SEQ)
# Palavras que NAO fazem parte de nome — cortam a captura (evita "Wesley Ref...").
_NAME_STOPWORDS = {
    "ref", "refer", "total", "valor", "obs", "att", "atenciosamente", "hoje",
    "amanha", "favor", "gentileza", "conta", "banco", "ag", "cc", "pix", "obg",
    "obrigado", "obrigada", "desde", "ja", "agradeco",
}

def _clean_person_name(raw: str) -> "str | None":
    """Limpa a captura de nome: corta no primeiro stopword e exige >= 3 chars."""
    out = []
    for tok in (raw or "").split():
        if tok.strip(".,").lower() in _NAME_STOPWORDS:
            break
        out.append(tok)
    name = " ".join(out).strip(" .,")
    return name if len(name) >= 3 else None

def _supplier_from_signals(body_text: str) -> "str | None":
    """Tenta extrair o nome do fornecedor sem rotulo: assinatura titulada
    (mais completa) e, depois, o destinatario do pagamento ('p/ <Nome>')."""
    for rx in (_BODY_SIGN_RE, _BODY_PAYTO_RE):
        m = rx.search(body_text or "")
        if m:
            name = _clean_person_name(m.group(1))
            if name:
                return name
    return None
# Comprovante de pagamento ja feito / "pix recebido" / confirmacao — NAO e conta
# a pagar. Inclui o aviso da SIEG "identificamos o pagamento da fatura" e
# "pagamento processado" (confirma pagamento ja realizado, nao cobra).
_BODY_RECEIPT_RE = re.compile(
    r"(?i)comprovante\s+de\s+(?:pix\s+)?recebido|pix\s+recebido\s+de|"
    r"pagamento\s+(?:recebido|confirmado|processado)|"
    r"identificamos\s+o\s+pagamento"
)
# Sinais de que o e-mail PEDE um pagamento (afasta o falso positivo de comprovante).
_BODY_PAYMENT_REQUEST_RE = re.compile(
    r"(?i)fazer\s+o\s+pagamento|favor\s+pagar|por\s+gentileza|efetuar\s+o\s+pagamento"
)
# Pedido de pagamento interno: "VALOR: R$ 140,28" e "REPRESENTANTE: <nome>". O primeiro difere de
# _BODY_LABELED_AMT_RE, que nao aceita "R$" entre o rotulo e o numero.
_REQUEST_LABELED_AMOUNT_RE = re.compile(
    r"(?i)\bvalor(?:\s+total)?\b[ \t]*[:\-]?[ \t]*(?:R\$[ \t]*[:\-]?[ \t]*)?\d")
_REQUEST_REPRESENTATIVE_RE = re.compile(
    r"(?im)^[ \t]*representante\b[ \t]*[:\-][ \t]*([^\r\n]+?)[ \t\r]*$")
_TRAILING_PARENTHETICAL_RE = re.compile(r"\s*\([^()]*\)\s*$")

# Tabela de keywords por tipo de documento — verificada contra o corpo do e-mail.
# Ordem importa: termos mais específicos antes dos fallbacks genéricos.
_BODY_DOC_KEYWORDS: list[tuple[str, list[str]]] = [
    # Notas fiscais (NF-e / NFS-e) — NAO geram conta a pagar (ver SKIP_ACCOUNT_TYPES).
    # Tipos em lowercase para casar com o CHECK de financial_account_control e o skip.
    # Mais específico primeiro: NFS-e (serviço) antes de NF-e (mercadoria).
    ("nfse",       ["nota fiscal de servico", "nota fiscal eletronica de servico",
                    "nota fiscal de servicos eletronica", "nfs-e", "nfse"]),
    ("nfe",        ["nota fiscal eletronica", "danfe", "nf-e", "nfe"]),
    # Honorários (serviços profissionais) — tipo próprio; pagamento sempre PIX.
    ("honorários", ["honorario", "honorarios"]),
    # Container (frete/demurrage/movimentação de contêineres).
    ("container",  ["container", "conteiner"]),
    ("DARF",       ["darf"]),
    ("GPS",        ["guia da previdencia social", "guia previdencia social", "gps"]),
    ("DAS",        ["simples nacional", "das-simples", "das simples",
                    "documento de arrecadacao do simples", "simei"]),
    ("GRU",        ["guia de recolhimento da uniao", "gru"]),
    ("DAE",        ["documento de arrecadacao do esocial", "dae"]),
    # DAR / DARE — os dois acronimos do Documento de Arrecadacao ESTADUAL, num tipo so
    # (migration 133).
    # 🔴 SO FRASES para "dar", NUNCA a forma pura: o casamento aqui e' por PALAVRA
    # INTEIRA (_has_word), o que NAO basta — "dar" e' verbo comum e casaria "por
    # gentileza dar baixa neste titulo". Mesmo tratamento de 'das' (so "simples
    # nacional"/"simei") e de 'dam / duam' (so "duam"). "dare" e' inequivoco e entra puro.
    # 🔴 "documento de arrecadacao estadual" FICOU DE FORA: e' o nome por EXTENSO do DAE
    # em PE e no CE ("DAE JUCEPE — Documento de Arrecadacao Estadual"), entao a frase
    # rotularia DAE como DAR / DARE. O nome oficial do DARE ("de RECEITAS estaduais") e'
    # string disjunta e pode ficar.
    ("DAR / DARE", ["documento de arrecadacao de receitas estaduais", "dare",
                    "dar modelo 1", "dar-1", "dar/aut", "dar avulso"]),
    ("GNRE",       ["guia nacional de recolhimento", "gnre"]),
    ("IPVA",       ["guia de ipva", "ipva"]),
    ("IPTU",       ["guia de iptu", "iptu"]),
    ("DAM / DUAM", ["documento de arrecadacao municipal", "duam"]),
    ("ISS",        ["recolhimento de iss", "guia de iss", "guia iss", "iss a recolher"]),
    ("ITBI",       ["imposto de transmissao", "guia de itbi", "itbi"]),
    ("GARE",       ["gare"]),
    ("tributo",    ["guia de recolhimento", "guia de pagamento",
                    "documento de arrecadacao"]),
    # Multa / penalidade avulsa (auto de infracao, juros/multa isolados).
    ("multa",      ["auto de infracao", "multa", "penalidade"]),
    # Fatura generica (ex.: Correios "Valor da fatura") — fallback antes de 'outro'.
    ("fatura",     ["fatura"]),
]


def _ns_body(s: str) -> str:
    """Strip accents + lowercase — para busca de keywords no corpo do e-mail."""
    return unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode().lower()


# ── Contatos do fornecedor (telefone / WhatsApp / chave PIX) ────────────────────
# Detecta contato a partir do CORPO/assunto/descrição do e-mail (decisão: NÃO tocar
# no prompt do PDF). Gravado no cadastro `supplier` (migration 082) pela extração
# (apply_contact_writeback) e pelo backfill scripts/backfill_supplier_contacts.py.

# Chave PIX só é capturada com o rótulo "pix" por perto — anti-falso-positivo: um
# e-mail em assinatura ou o CNPJ do pagador NÃO devem virar chave PIX.
_PIX_LABEL_RE = re.compile(r"(?i)\bpix\b")
_PIX_WINDOW = 80  # chars após o rótulo "pix" onde a chave é procurada.
# Candidatos de chave na janela: e-mail > UUID (aleatória) > dígitos (CPF/CNPJ/tel).
_PIX_KEY_CAND_RE = re.compile(
    r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"                       # e-mail
    r"|(\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b)"  # UUID c/ hífen
    r"|(\b[0-9a-fA-F]{32}\b)"                                                 # UUID sem hífen
    r"|(\+?\d[\d.\-/()\s]{9,17}\d)"                                           # CPF/CNPJ/telefone
)

# Telefone: formato distintivo "(DD) NNNNN-NNNN" OU rótulo fone/tel/celular + número.
_PHONE_PAREN_RE = re.compile(r"\((\d{2})\)\s*(\d{4,5})[-.\s]?(\d{4})")
_PHONE_LABEL_RE = re.compile(
    r"(?i)\b(?:telefone|tel|fone|celular|cel)\b\D{0,4}"
    r"(?:\+?55[\s.-]?)?(\(?\d{2}\)?[\s.-]?)?(\d{4,5})[\s.-]?(\d{4})")
# WhatsApp: só com rótulo whats/zap por perto (precedência sobre o slot de telefone).
_WHATS_LABEL_RE = re.compile(
    r"(?i)\b(?:whats?app|whats|zap)\b\D{0,4}"
    r"(?:\+?55[\s.-]?)?(\(?\d{2}\)?[\s.-]?)?(\d{4,5})[\s.-]?(\d{4})")


def _extract_pix_key(text: str, exclude: "set[str] | None" = None) -> "str | None":
    """Primeira chave PIX plausível numa janela após um rótulo 'pix'. Retorna a chave
    normalizada (e-mail/UUID em minúsculas; dígitos sem máscara p/ CPF/CNPJ/telefone)
    ou None. `exclude` = dígitos que NUNCA viram chave (ex.: CNPJ do pagador/OTIMOTEX,
    que aparece no bloco reencaminhado do corpo) — evita gravar o identificador do
    pagador como chave do fornecedor."""
    if not text:
        return None
    exclude = exclude or set()
    for lab in _PIX_LABEL_RE.finditer(text):
        window = text[lab.end(): lab.end() + _PIX_WINDOW]
        for m in _PIX_KEY_CAND_RE.finditer(window):
            email, uuid_h, uuid_flat, digits = m.groups()
            if email:
                return email.lower()
            if uuid_h or uuid_flat:
                return (uuid_h or uuid_flat).lower()
            d = re.sub(r"\D", "", digits or "")
            if d.startswith("55") and len(d) in (12, 13):  # tira o código do país (+55)
                d = d[2:]
            if 10 <= len(d) <= 14 and d not in exclude:
                return d
            # candidato excluido/invalido: tenta o proximo na janela (ou proximo rotulo).
    return None


def _norm_ddd_fone(ddd_raw: str, local_raw: str) -> "tuple[str, str] | None":
    """Normaliza (DDD, fone). DDD ausente/inválido → '11' (requisito). fone deve ter
    8 ou 9 dígitos; caso contrário retorna None."""
    ddd = re.sub(r"\D", "", ddd_raw or "")
    fone = re.sub(r"\D", "", local_raw or "")
    if len(fone) not in (8, 9):
        return None
    if not re.fullmatch(r"[1-9]\d", ddd):  # DDD válido é 11..99
        ddd = "11"
    return (ddd, fone)


def _extract_whatsapp(text: str) -> "str | None":
    """Número de WhatsApp rotulado → dígitos DDD+fone (10-11). None se ausente."""
    m = _WHATS_LABEL_RE.search(text or "")
    if not m:
        return None
    pair = _norm_ddd_fone(m.group(1), (m.group(2) or "") + (m.group(3) or ""))
    return (pair[0] + pair[1]) if pair else None


def _extract_phone(text: str, exclude_digits: "str | None" = None) -> "tuple[str, str] | None":
    """Primeiro telefone (formato entre parênteses ou rotulado) como (DDD, fone).
    Pula o número igual a `exclude_digits` (o do WhatsApp, que tem precedência)."""
    text = text or ""
    for m in _PHONE_PAREN_RE.finditer(text):
        pair = _norm_ddd_fone(m.group(1), (m.group(2) or "") + (m.group(3) or ""))
        if pair and (pair[0] + pair[1]) != exclude_digits:
            return pair
    for m in _PHONE_LABEL_RE.finditer(text):
        pair = _norm_ddd_fone(m.group(1), (m.group(2) or "") + (m.group(3) or ""))
        if pair and (pair[0] + pair[1]) != exclude_digits:
            return pair
    return None


def parse_supplier_contacts(text: str, exclude_pix: "set[str] | None" = None) -> dict:
    """Extrai contato do fornecedor do texto do e-mail. Retorna
    {'pix': str|None, 'phone': (ddd, fone)|None, 'whatsapp': str|None}.
    `exclude_pix` = dígitos que nunca viram chave PIX (CNPJ do pagador/OTIMOTEX)."""
    text = text or ""
    whats = _extract_whatsapp(text)
    return {
        "pix": _extract_pix_key(text, exclude=exclude_pix),
        "phone": _extract_phone(text, exclude_digits=whats),
        "whatsapp": whats,
    }


def _contact_slot_update(cur1, cur2, key1, key2, value) -> dict:
    """Escolhe o slot (1 ou 2) para gravar `value` sem duplicar: slot1 se vazio;
    slot2 se slot1 já tem OUTRO valor; no-op se já presente ou ambos cheios/difer.
    Comparação sem espaços, case-insensitive."""
    if not value:
        return {}
    def norm(s):
        return (s or "").strip().lower()
    v = norm(value)
    if norm(cur1) == v or norm(cur2) == v:
        return {}
    if not norm(cur1):
        return {key1: value}
    if not norm(cur2):
        return {key2: value}
    return {}


def _phone_slot_update(row: dict, ddd: str, fone: str) -> dict:
    """Slot de telefone (par DDD+fone): grava no 1º par vazio; no-op se já presente
    ou ambos os pares cheios."""
    pairs = (("phone_ddd1", "phone1"), ("phone_ddd2", "phone2"))
    for dk, fk in pairs:
        if (row.get(fk) or "").strip() == fone and (row.get(dk) or "").strip() == ddd:
            return {}
    for dk, fk in pairs:
        if not (row.get(fk) or "").strip():
            return {dk: ddd, fk: fone}
    return {}


def _classify_body_doc_type(body_text: str) -> str:
    """Detecta o tipo de documento tributário a partir do corpo do e-mail.

    Retorna o primeiro tipo cujo algum termo for encontrado (case-insensitive,
    sem acentos). Retorna 'outro' se nenhum termo corresponder.
    PIX sobrescreve este resultado — tratar no chamador.

    Casa por PALAVRA inteira (_has_word), não substring: 'nfe' como substring
    casaria 'co-nfe-ccoes' (CONFECCOES) e classificaria erroneamente uma FATURA
    como NF-e (que é pulada em SKIP_ACCOUNT_TYPES) — bug real do e-mail da RTE,
    endereçado a "TEXTIL E CONFECCOES". Mesma proteção já usada em subjects.
    """
    text = _ns_body(body_text)
    for doc_type, terms in _BODY_DOC_KEYWORDS:
        if any(_has_word(text, term) for term in terms):
            return doc_type
    return "outro"


# Forma de pagamento DECLARADA no corpo do e-mail. Regra de negocio: o pagador escreve
# como pagou (ex.: "PAGAMENTO EM DINHEIRO", "pago deposito", "pagamento via pix"). Termos
# sem acento (casados por _ns_body) e por PALAVRA inteira (_has_word). O valor a gravar e
# o do enum PAYMENT_METHODS (com acento). Ordem = precedencia: credito/debito ANTES de
# cartao (para "cartao de credito" cair em 'crédito', nao 'cartão'); dinheiro primeiro
# (caso do usuario). PIX e boleto tem tratamento proprio antes (has_pix / codigo de
# barras) — aqui servem so de fallback se aquele ramo nao tiver resolvido.
_BODY_PAYMENT_METHOD_KEYWORDS: list[tuple[str, list[str]]] = [
    ("dinheiro",          ["dinheiro", "especie"]),
    ("pix",               ["pix"]),
    ("depósito",          ["deposito"]),
    # 'débito automático' ANTES de 'débito' (mais específico): "Débito Automático" casa aqui,
    # não no 'débito' genérico (cartão-débito). Ambos são valores próprios do enum.
    ("débito automático", ["debito automatico", "debito em conta"]),
    ("crédito",           ["cartao de credito", "credito"]),
    ("débito",            ["cartao de debito", "debito"]),
    ("cartão",            ["cartao"]),
    ("ted",               ["ted"]),
    ("transferência",     ["transferencia"]),
    ("cheque",            ["cheque"]),
    ("vale",              ["vale", "vale refeicao", "vale transporte", "vale alimentacao"]),
    ("boleto",            ["boleto"]),
    ("duplicata",         ["duplicata"]),
]


# Marcadores do RODAPE INSTITUCIONAL das plataformas de cobranca (Efi/Gerencianet,
# Asaas, PagSeguro e afins). Depois deles vem propaganda da plataforma — tipicamente uma
# ENUMERACAO dos produtos dela ("e possivel emitir boletos, carnes, cobrancas via cartao
# de credito e links de pagamento") — que NAO declara nada sobre ESTE titulo. Termos
# normalizados (_ns_body: sem acento, minusculas) e casados por SUBSTRING na linha.
_PLATFORM_FOOTER_MARKERS = (
    "esta cobranca foi gerada",
    "este boleto foi emitido por",
    "pela plataforma e possivel",
    "abra sua conta digital",
)


# Normalizacao que PRESERVA O COMPRIMENTO (1 caractere -> 1 caractere), ao contrario de
# _ns_body: este usa NFD, que DECOMPOE o acento em 2 code points e depois descarta um —
# mudando os indices e impedindo mapear posicao do texto normalizado de volta ao original.
# Aqui a tabela mapeia acento->ASCII e MAIUSCULA->minuscula num unico str.translate, entao
# o offset encontrado no normalizado vale, sempre, no texto original.
_KEEP_LEN_NORM_MAP = str.maketrans(
    "ÁÀÂÃÄáàâãäÉÈÊËéèêëÍÌÎÏíìîïÓÒÔÕÖóòôõöÚÙÛÜúùûüÇçÑñABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "aaaaaaaaaaeeeeeeeeiiiiiiiioooooooooouuuuuuuuccnnabcdefghijklmnopqrstuvwxyz")


def _ns_keep_len(text: str) -> str:
    """Sem acento + minuscula, com comprimento IDENTICO ao da entrada (ver mapa acima).
    Use quando a POSICAO do casamento precisar valer no texto original."""
    return text.translate(_KEEP_LEN_NORM_MAP)


def _strip_platform_boilerplate(text: str | None) -> str:
    """Corta o texto no inicio do RODAPE INSTITUCIONAL da plataforma de cobranca.

    Caso de origem (conta 694, boleto de assinatura via Efi): o rodape dizia
    "...e possivel emitir e enviar boletos, carnes, cobrancas via CARTAO DE CREDITO e
    links de pagamento", e o classificador gravou payment_method='crédito' num titulo
    que o proprio e-mail chama de BOLETO da primeira linha ao assunto. A mencao estava
    numa lista de PRODUTOS DA PLATAFORMA — nao e uma declaracao sobre o documento.

    Corta na POSICAO exata do marcador (nao a linha inteira): quando o marcador divide
    a linha com conteudo util — "Pago em dinheiro. Esta cobranca foi gerada pela Efi." —,
    descartar a linha toda jogaria fora a declaracao que se quer classificar. O corte por
    posicao so e possivel porque _ns_keep_len preserva o comprimento."""
    if not text:
        return ""
    norm = _ns_keep_len(str(text))
    cuts = [pos for pos in (norm.find(m) for m in _PLATFORM_FOOTER_MARKERS) if pos >= 0]
    return str(text) if not cuts else str(text)[:min(cuts)]


def _classify_body_payment_method(*texts: str | None) -> str | None:
    """Detecta a FORMA DE PAGAMENTO declarada no corpo/assunto (ex.: 'PAGAMENTO EM
    DINHEIRO' -> 'dinheiro', 'pago deposito' -> 'depósito'), casando por PALAVRA inteira
    sem acento. Retorna o valor do enum PAYMENT_METHODS (com acento) ou None se nada
    casar. Usado para preencher payment_method quando o ramo principal deixaria 'outro'.

    Precedência POR TEXTO (não por lista): cada texto é avaliado na ordem recebida e o
    primeiro que casar vence — chamando com (body, subject), o CORPO tem precedência sobre
    o ASSUNTO (caso id 325: corpo 'TED AGÊNCIA...' vs assunto 'PAGAMENTO PIX' → 'ted').
    Dentro de um mesmo texto, a ordem de _BODY_PAYMENT_METHOD_KEYWORDS desempata
    (crédito/débito antes de cartão).

    O RODAPÉ da plataforma de cobrança é descartado antes de classificar
    (_strip_platform_boilerplate): a enumeração de produtos dela não declara a forma
    de pagamento deste título. Sem isso, a ordem da lista — que codifica
    ESPECIFICIDADE (débito automático antes de débito), não confiança — fazia um
    'crédito' de propaganda vencer o 'boleto' declarado no assunto e no corpo."""
    for t in texts:
        if not t:
            continue
        norm = _ns_body(_strip_platform_boilerplate(t))
        for method, terms in _BODY_PAYMENT_METHOD_KEYWORDS:
            if any(_has_word(norm, term) for term in terms):
                return method
    return None


# Contas de concessionaria — classificadas por FRASE do assunto/corpo (regra de
# negocio). Tem PRECEDENCIA sobre boleto/fatura/PIX: o assunto "PAGAMENTO CONTA DE
# AGUA" define o tipo mesmo que o corpo pareca uma fatura. Termos sem acento (casados
# por _ns_body) e por PALAVRA inteira (_has_word). "vivo"/"fibra" sao termos do
# usuario para o tipo telefone/internet (a marca Vivo / fibra optica).
_UTILITY_DOC_KEYWORDS: list[tuple[str, list[str]]] = [
    ("conta de água", ["conta de agua", "conta agua"]),
    ("conta de luz",  ["conta de luz", "conta luz"]),
    ("conta de telefone / internet",
        ["conta de telefone", "conta telefone", "conta vivo", "vivo conta",
         "conta de internet", "conta internet", "vivo", "fibra"]),
]


def _classify_utility_doc_type(*texts: str | None) -> str | None:
    """Detecta conta de agua/luz/telefone-internet a partir das frases do assunto e/ou
    corpo. Retorna o tipo (primeiro que casar, na ordem da lista) ou None se nenhum."""
    blob = _ns_body(" ".join(t for t in texts if t))
    for doc_type, terms in _UTILITY_DOC_KEYWORDS:
        if any(_has_word(blob, term) for term in terms):
            return doc_type
    return None


# Marcas de concessionaria → tipo, casadas SOMENTE contra o NOME DO FORNECEDOR
# (regra de negocio). Escopo restrito de proposito: "claro"/"tim"/"vivo" sao
# palavras comuns no corpo ("esta claro", "ao vivo"), entao casar no corpo livre
# geraria falso positivo — por isso so o supplier_name alimenta este match.
_UTILITY_SUPPLIER_BRANDS: list[tuple[str, list[str]]] = [
    ("conta de luz",                  ["enel", "eletropaulo"]),
    ("conta de telefone / internet",  ["vivo", "claro", "tim"]),
    ("conta de água",                 ["sabesp"]),
]


def _classify_utility_by_supplier(supplier_name: str | None) -> str | None:
    """Detecta conta de concessionaria pela MARCA no nome do fornecedor (enel/
    eletropaulo→luz; vivo/claro/tim→telefone-internet; sabesp→água). Palavra inteira,
    sem acento. Retorna o tipo ou None."""
    if not supplier_name:
        return None
    blob = _ns_body(supplier_name)
    for doc_type, brands in _UTILITY_SUPPLIER_BRANDS:
        if any(_has_word(blob, brand) for brand in brands):
            return doc_type
    return None


# ---------------------------------------------------------------------------
# Transporte / CT-e — regra de negocio: o CT-e (documento FISCAL de transporte)
# NAO gera conta a pagar; so o BOLETO de frete gera. Um boleto de transporte fica
# rotulado como document_type='cte' (relatorio). Ver regras 1-5 do plano CTe.
# ---------------------------------------------------------------------------
# Termos de transporte no ASSUNTO (frase/sigla), sem acento (casados via _ns_body).
_TRANSPORT_SUBJECT_TERMS = (
    "cte", "ct-e", "dacte", "conhecimento de transporte", "transporte", "transportadora",
)

# Palavras no NOME DO FORNECEDOR que o identificam como transportadora (palavra
# inteira, sem acento). Escopo restrito ao supplier_name — termos como "frete"/
# "cargas" sao comuns; casar no corpo livre geraria falso positivo (mesmo criterio
# de _UTILITY_SUPPLIER_BRANDS).
_TRANSPORT_SUPPLIER_TERMS = (
    "transporte", "transportes", "transportadora", "logistica", "cargas",
    "encomendas", "frete", "fretes",
)


def _is_transport_supplier(supplier_name: str | None) -> bool:
    """True se o nome do fornecedor indica transportadora (transporte(s)/
    transportadora/logistica/cargas/encomendas/frete(s)). Palavra inteira, sem acento."""
    if not supplier_name:
        return False
    blob = _ns_body(supplier_name)
    return any(_has_word(blob, term) for term in _TRANSPORT_SUPPLIER_TERMS)


def _is_transport_context(subject: str | None, supplier_name: str | None,
                          document_type: str | None) -> bool:
    """True se o e-mail/documento e de TRANSPORTE por qualquer uma das fontes:
    assunto com termo de transporte, fornecedor de transporte (nome) ou
    document_type ja classificado como 'cte'. Base da regra: transporte SEM boleto
    e pulado (nao gera conta); boleto DE transporte vira document_type='cte'."""
    if (document_type or "").strip().lower() == "cte":
        return True
    if _is_transport_supplier(supplier_name):
        return True
    if subject:
        s = _ns_body(subject)
        if any(_has_word(s, t) if " " not in t else (t in s)
               for t in _TRANSPORT_SUBJECT_TERMS):
            return True
    return False


# Tipos "genericos" cujo rotulo pode virar 'cte' quando o documento e um BOLETO de
# transporte. NAO inclui guias/utilities (darf/gnre/conta de luz…): uma transportadora
# que manda um DARF continua DARF — o rotulo transporte so vale para o proprio boleto.
_TRANSPORT_RELABELABLE_TYPES = ("boleto", "cte", "outro", "pix", "")


def _apply_transport_boleto_doc_type(document_type: str | None, subject: str | None,
                                     supplier_name: str | None, barcode: str | None) -> str | None:
    """Regra 4: um BOLETO de transporte (contexto cte/transporte/transportadora ou
    fornecedor de transporte) e rotulado como document_type='cte'. So relabela tipos
    genericos (_TRANSPORT_RELABELABLE_TYPES) — guias/utilities sao preservadas. Exige
    codigo de barras de BOLETO valido (chave NF-e/CT-e nao casa). Idempotente."""
    if not _is_boleto_barcode(barcode):
        return document_type
    if (document_type or "").strip().lower() not in _TRANSPORT_RELABELABLE_TYPES:
        return document_type
    if _is_transport_context(subject, supplier_name, document_type):
        return "cte"
    return document_type


# ---------------------------------------------------------------------------
# Cartorio — pagamento DE/EM cartorio (custas de tabelionato/registro/protesto).
# Um boleto/custa de cartorio e rotulado document_type='cartório'. Sinal: a palavra
# "cartorio" (ou tabelionato/tabeliao) no ASSUNTO ou no NOME DO FORNECEDOR — nao no
# corpo livre (mesma cautela do transporte: casar no corpo geraria falso positivo,
# ex.: "reconhecer firma em cartorio" num e-mail de outra cobranca).
# ---------------------------------------------------------------------------
_CARTORIO_TERMS = ("cartorio", "tabelionato", "tabeliao")

# Tipos "genericos" cujo rotulo pode virar 'cartório'. NAO inclui guias/utilities/cte/
# honorarios: um ITBI pago no cartorio continua ITBI (o rotulo cartorio so vale para a
# custa generica que chega como boleto/outro/pix).
_CARTORIO_RELABELABLE_TYPES = ("boleto", "outro", "pix", "")


def _is_cartorio_context(subject: str | None, supplier_name: str | None) -> bool:
    """True se o e-mail/documento e de CARTORIO: palavra "cartorio" (ou tabelionato/
    tabeliao) no assunto OU no nome do fornecedor. Palavra inteira, sem acento
    (_has_word/_ns_body) — evita casar dentro de outra palavra."""
    for text in (subject, supplier_name):
        if text and any(_has_word(_ns_body(text), t) for t in _CARTORIO_TERMS):
            return True
    return False


def _apply_cartorio_doc_type(document_type: str | None, subject: str | None,
                             supplier_name: str | None) -> str | None:
    """Rotula como document_type='cartório' um pagamento de cartorio (contexto
    "cartorio" no assunto/fornecedor). So relabela tipos genericos
    (_CARTORIO_RELABELABLE_TYPES) — guias/utilities/cte/honorarios sao preservadas.
    Idempotente ('cartório' ja nao esta no set de relabelaveis)."""
    if (document_type or "").strip().lower() not in _CARTORIO_RELABELABLE_TYPES:
        return document_type
    if _is_cartorio_context(subject, supplier_name):
        return "cartório"
    return document_type


# ---------------------------------------------------------------------------
# SEGURADORA — so boleto valido vira conta a pagar
# ---------------------------------------------------------------------------
# Regra de negocio: e-mail de seguradora SO gera conta quando traz um BOLETO com linha
# digitavel valida; sem boleto, o e-mail e 'ignorado' (nao 'falha'). O apolice/kit digital
# costuma vir com DOIS documentos (boleto + "conjunto faturamento"): so o boleto se paga.
#
# O contexto e detectado SO PELO ASSUNTO — deliberado, nao e descuido. Incluir o
# supplier_name ou o dominio do remetente QUEBRARIA contas que hoje funcionam, porque
# "Porto Seguro" e nome de fornecedor legitimo de varios ramos:
#   - conta 348 "BOLETO - PORTO SAUDE", fornecedor "PORTO SEGURO - SEGURO SAUDE S/A",
#     gravada SEM barcode → o gate por supplier_name a teria descartado;
#   - conta  58 "Rastreador - Demonstrativo fatura", remetente @portoseguro.com.br,
#     extraida do CORPO (sem barcode) → o gate por dominio a teria descartado.
# Nenhuma das duas tem "seguro" no ASSUNTO, entao o criterio por assunto as preserva e
# ainda assim pega o alvo ("SEGUROS SURA VID_G_..."). NAO ampliar para fornecedor/remetente.
_INSURANCE_TERMS = ("seguro", "seguros", "seguradora", "seguradoras", "apolice", "apolices")

# Tipos "genericos" cujo rotulo pode virar 'seguro'. Nao inclui guias/utilities/cte/
# cartorio/honorarios: um tributo cobrado por seguradora continua sendo o tributo.
_SEGURO_RELABELABLE_TYPES = ("boleto", "outro", "")


def _is_insurance_context(subject: str | None) -> bool:
    """True se o ASSUNTO indica e-mail de seguradora (seguro/seguros/seguradora/apolice).
    Palavra inteira e sem acento (_has_word/_ns_body): "seguranca" nao casa, e "apolice"
    cobre o assunto escrito com ou sem acento. So o assunto — ver o bloco acima."""
    if not subject:
        return False
    s = _ns_body(subject)
    return any(_has_word(s, t) for t in _INSURANCE_TERMS)


def _apply_seguro_doc_type(document_type: str | None, subject: str | None) -> str | None:
    """Rotula como document_type='seguro' o pagavel de um e-mail de seguradora. So
    relabela tipos genericos (_SEGURO_RELABELABLE_TYPES) — guias/utilities/cte/cartorio/
    honorarios sao preservados. Idempotente ('seguro' nao esta no set de relabelaveis)."""
    if (document_type or "").strip().lower() not in _SEGURO_RELABELABLE_TYPES:
        return document_type
    if _is_insurance_context(subject):
        return "seguro"
    return document_type


# ---------------------------------------------------------------------------
# Classificacao contabil FORCADA por tipo/contexto de documento (regra de negocio,
# so na extracao de e-mail). Alguns documentos vao SEMPRE para uma conta contabil fixa,
# independentemente do default do fornecedor; parte deles tambem propaga a classificacao
# ao supplier (write-back). Ver "Classificacao contabil forcada" no CLAUDE.md.
# ---------------------------------------------------------------------------
# Centro de custo / plano de contas do TRANSPORTE (regra NAO-tributaria — CT-e/frete).
CC_LOGISTICA       = 4    # financial_cost_center: LOG — Logistica
CA_TRANSPORTADORAS = 339  # financial_chart_of_account: 48.2.01 — Servicos de Transportadoras

# document_type canonico da GNRE (usado no gatilho @lebianco de ICMS-ST).
GNRE_DOC_TYPE = "gnre"

# ICMS Substituicao Tributaria — frases EXPLICITAS (sem acento, substring). So GNRE com esse
# sinal vira 4.1.02; GNRE so com codigo de receita/protocolo NAO casa (decisao do usuario).
# "subst.tribut"/"subst tribut" cobrem a forma abreviada dos documentos ("ICMS SUBST.TRIBUT").
_ICMS_ST_PHRASES = ("substituicao tributaria", "subst.tribut", "subst tribut",
                    "subst. tribut", "icms st", "icms-st", "icms substituicao")

# Dominio interno cujo setor envia as guias de ICMS-ST. Uma GNRE vinda deste remetente vira
# 4.1.02 mesmo SEM a frase de ST no texto (gatilho adicional ao _ICMS_ST_PHRASES) — decisao
# do usuario. Casa o dominio (e subdominios); as regras FIXAS (ICMS Importacao) tem precedencia.
LEBIANCO_DOMAIN = "lebianco.com.br"


def _is_lebianco_sender(sender_email: str | None) -> bool:
    """True quando o remetente tem dominio lebianco.com.br (ou subdominio)."""
    domain = (sender_email or "").split("@")[-1].lower().strip()
    return domain == LEBIANCO_DOMAIN or domain.endswith("." + LEBIANCO_DOMAIN)


# Remetente cujo e-mail e SEMPRE da OTIMOTEX FARDOS (endereco EXATO, nao o dominio —
# decisao do usuario: "ester@otimotex.com.br vence o dominio otimotex.com.br").
FARDOS_SENDER = "ester@otimotex.com.br"


def _is_fardos_sender(sender_email: str | None) -> bool:
    """True quando o remetente e EXATAMENTE o endereco da OTIMOTEX FARDOS.

    Endereco completo (nao local-part nem dominio): outro usuario @otimotex.com.br NAO casa —
    e justamente isso que faz esta regra "vencer o dominio". Normalizacao strip+lower, o mesmo
    idiom de resolve_user/is_ignored_sender.
    """
    return (sender_email or "").strip().lower() == FARDOS_SENDER


# ---------------------------------------------------------------------------
# Empresa pagadora (sk_company) — regra por PRECEDENCIA (decisao do usuario, 2026-07-17;
# LE BLANC acrescentada em 2026-09-11).
#
#   1o  mencao a LE BLANC / pagador LE BLANC -> 4 (LE BLANC)        <- VENCE tudo
#   2o  remetente ester@otimotex.com.br      -> 3 (OTIMOTEX FARDOS)
#   3o  referencia a "lebianco"              -> 2 (LEBIANCO)
#   4o  nenhum dos anteriores                -> 1 (OTIMOTEX TECIDOS)
#
# LE BLANC (2026-09-11): QUALQUER mencao ("le blanc", "leblanc", "le_blanc"...) no assunto,
# corpo, anexo (texto e nome do arquivo), remetente, descricao, pagador impresso
# (payer_name/payer_cnpj pela raiz 20584679) — e TAMBEM no FORNECEDOR — marca a conta como da
# LE BLANC. Ela vence inclusive a ester (decisao explicita). ASSIMETRIA DELIBERADA com a
# LEBIANCO: fornecedor LEBIANCO NAO classifica (regra de 2026-07-17, abaixo); fornecedor
# LE BLANC classifica — o usuario decidiu que toda mencao vale, mesmo quando ela e a
# beneficiaria (a correcao nesses casos e manual pela tela; o trigger preserva a curadoria).
#
# A ester vence o DOMINIO otimotex.com.br E a mencao a lebianco (decisao explicita): tudo
# que ela extrai e da FARDOS — salvo mencao a LE BLANC. Nos e-mails/dados externos o termo "OTIMOTEX" continua
# sozinho — o rename para "OTIMOTEX TECIDOS" e so do NOME no cadastro/UI, nada que casa
# texto de fora muda (ver _RECEIVABLE_SUBJECT_TERMS, payer/CNPJ).
#
# E-mail que faz REFERENCIA a "lebianco" (assunto, corpo, ANEXO, remetente ou dominio do
# remetente) e conta da LEBIANCO -> sk_company = 2. SEM mencao -> SEMPRE OTIMOTEX (1).
#
# A REFERENCIA VENCE a busca por CNPJ (nao regredir): a conta pode ser da LEBIANCO com o
# CNPJ da OTIMOTEX impresso no boleto, entao o CNPJ NAO entra nesta regra. Na pratica o
# resolvedor SQL resolve_company_sk deixa de influenciar o pipeline — gravamos sk_company
# SEMPRE (1 ou 2) e o trigger (migration 084) respeita valor explicito.
#
# sk_company (empresa PAGADORA) e INDEPENDENTE de sk_supplier (FORNECEDOR): pode haver conta
# da LEBIANCO cujo fornecedor e a OTIMOTEX. Por isso supplier_name/supplier_cnpj FICAM FORA
# da varredura (nao regredir) — se a LEBIANCO for o FORNECEDOR, quem paga e a OTIMOTEX (=1),
# e varrer o nome do fornecedor inverteria a conta. Reforco: _finalize_supplier ja remove
# essas chaves do payload antes da gravacao.
# ---------------------------------------------------------------------------
# ATENCAO (nao confundir): estes sao sk de EMPRESA (company.sk_company). O
# OTIMOTEX_SK_SUPPLIER (=1) la em cima e sk de FORNECEDOR (supplier.sk_supplier) — mesmo
# valor, mesmo nome, TABELAS DIFERENTES. Nunca tratar um pelo outro.
SK_COMPANY_DEFAULT = 1     # OTIMOTEX TECIDOS — empresa pagadora padrao (sem ester, sem lebianco)
SK_COMPANY_LEBIANCO = 2    # LEBIANCO
SK_COMPANY_FARDOS = 3      # OTIMOTEX FARDOS — tudo que vem do FARDOS_SENDER
SK_COMPANY_LE_BLANC = 4    # LE BLANC ADMINISTRACAO DE BENS PROPRIOS LTDA (CNPJ 20584679000110)
LEBIANCO_TERM = "lebianco"

# Raiz (8 digitos) do CNPJ da LE BLANC — cobre matriz e filiais. Raiz DIFERENTE da do grupo
# OTIMOTEX (47273917), por isso a LE BLANC nao cai na exclusao "a pagadora nunca e
# fornecedor" (company_cnpj() usa so o sk=1) e continua podendo ser FORNECEDORA.
LE_BLANC_CNPJ_ROOT = "20584679"
_CNPJ_LEN = 14

# "le" + separador OPCIONAL (espaco/_/./-) + "blanc": casa "LE BLANC", "LEBLANC", "Le_Blanc",
# "Le-Blanc". Aplicado sobre texto ja normalizado por _ns_body (sem acento, minusculo).
# Fronteiras por lookaround, NAO \b: o \b do Python trata "_" como letra e perderia
# "BOLETO_LEBLANC_-_POR.pdf" (nome de arquivo real). A fronteira a DIREITA impede casar
# "LEBLANCO" — leitura OCR plausivel de "LEBIANCO" (i/l), que e OUTRA empresa.
_LE_BLANC_RE = re.compile(r"(?<![a-z0-9])le[\s_.\-]*blanc(?![a-z0-9])")

# Grafia com ESPACO ("LE BIANCO"), aceita SO NO ASSUNTO (nao regredir — verificado no dado
# real): no assunto e referencia deliberada ("LE BIANCO - PAGAMENTO FORNECEDOR"); no CORPO
# ela aparece na ASSINATURA do grupo ("Departamento Financeiro | Otimotex / Le Bianco") e
# marcaria como LEBIANCO contas que sao da OTIMOTEX (falso positivo comprovado na conta 167,
# assunto "COBRANCA OTIMOTEX TECIDO"). Por isso NAO entra em corpo/anexo/descricao.
LEBIANCO_SUBJECT_TERM = "le bianco"


def _has_lebianco_reference(*texts: "str | None") -> bool:
    r"""True se QUALQUER texto menciona "lebianco" (sem acento, case-insensitive).

    SUBSTRING (e nao _has_word/\b) de proposito: "lebianco" e nome proprio distintivo e
    precisa casar DENTRO de "@lebianco.com.br", "boleto_lebianco.pdf" e "LEBIANCO PLASTICOS".
    O \b do _has_word existe para termos comuns (das/iss/gru) — nao e o caso aqui.
    None/vazio sao ignorados (_ns_body nao e None-safe).

    So a forma JUNTA — a grafia "le bianco" e exclusiva do assunto (_subject_has_lebianco).
    """
    return any(LEBIANCO_TERM in _ns_body(t) for t in texts if t)


def _subject_has_lebianco(subject: "str | None") -> bool:
    """True se o ASSUNTO menciona a LEBIANCO — forma junta OU com espaco ("LE BIANCO")."""
    if not subject:
        return False
    norm = _ns_body(subject)
    return LEBIANCO_TERM in norm or LEBIANCO_SUBJECT_TERM in norm


def _has_le_blanc_reference(*texts: "str | None") -> bool:
    """True se QUALQUER texto menciona a LE BLANC em qualquer grafia (_LE_BLANC_RE).

    Ao contrario da LEBIANCO, a grafia com espaco vale em TODA fonte (decisao do usuario,
    2026-09-11) — e o que aparece no dado real ("Le Blanc - Boleto Porto Saude"). None/vazio
    sao ignorados (_ns_body nao e None-safe).
    """
    return any(_LE_BLANC_RE.search(_ns_body(str(t))) for t in texts if t)


def _is_le_blanc_cnpj(value: "str | None") -> bool:
    """True se o valor e um CNPJ de 14 digitos com a raiz da LE BLANC (matriz ou filial).

    Exige os 14 digitos: um CNPJ com digito deslocado por OCR (caso real, conta 759:
    "02058467900011") NAO casa — aceita-lo exigiria heuristica de substring que casaria
    lixo; nesses casos a mencao ao nome (assunto/anexo) e quem classifica.
    """
    digits = re.sub(r"\D", "", str(value or ""))
    return len(digits) == _CNPJ_LEN and digits.startswith(LE_BLANC_CNPJ_ROOT)


def _le_blanc_supplier_signal(payload: dict) -> bool:
    """True se o FORNECEDOR extraido da linha e a LE BLANC (nome ou CNPJ).

    🔴 Tem de ser avaliado ANTES de _finalize_supplier, que REMOVE supplier_name/
    supplier_cnpj do payload: a fornecedora LE BLANC lida so pelo Vision (sem texto cru do
    anexo) seria perdida em silencio se a checagem ficasse para depois. Os call sites
    capturam o resultado e o repassam a apply_sk_company(le_blanc=...).
    """
    return (_has_le_blanc_reference(payload.get("supplier_name"))
            or _is_le_blanc_cnpj(payload.get("supplier_cnpj")))


def _pdf_text(pdf_path) -> str:
    """Texto CRU do PDF anexado, ou "" — lido UMA vez e servido a dois consumidores.

    O texto do PDF nao chega ao payload (o CSV so traz description/source_file), entao quem
    precisa dele le aqui: a regra LEBIANCO (`_has_lebianco_reference`) e o registro de
    documento fiscal da Onda 3 (`_register_fiscal_documents`). Antes disto a leitura era
    exclusiva da regra LEBIANCO, que abortava na primeira pagina com "lebianco" e descartava
    o resto — a chave de acesso precisa do texto de TODO anexo, entao a leitura passou a ser
    unica e completa.

    BEST-EFFORT: qualquer falha (PDF cifrado sem senha, imagem, pdfplumber indisponivel)
    devolve "" sem levantar — nenhuma destas regras pode bloquear a gravacao da conta.
    """
    try:
        import pdfplumber  # import lazy — so quando ha PDF a inspecionar
        with pdfplumber.open(str(pdf_path)) as pdf:
            return "\n".join((page.extract_text() or "") for page in pdf.pages)
    except Exception as e:  # noqa: BLE001 — best-effort por design
        log.debug(f"Nao foi possivel ler o texto de {pdf_path}: {e}")
    return ""


def _attachment_text(path) -> str:
    """Texto CRU do anexo — PDF via pdfplumber, .docx via `docx_content`. BEST-EFFORT.

    Serve os dois consumidores de sempre (`_pdf_text` explica quais): a regra LEBIANCO e o
    registro de documento fiscal da Onda 3. Sem o ramo de .docx, uma chave de acesso de CT-e ou
    uma mencao a LEBIANCO dentro de um Word seriam perdidas exatamente como o boleto era — o
    `pdfplumber` abre qualquer coisa como PDF e devolve "" no `except`, em nivel DEBUG.
    """
    if str(path).lower().endswith(_DOCX_ATTACHMENT_EXTS):
        mod = _docx_content()
        # Modulo ausente (deploy parcial) ja avisou uma vez; devolver "" e melhor que mandar um
        # ZIP ao pdfplumber, que so produziria ruido no log.
        return mod.docx_text(path) if mod is not None else ""
    return _pdf_text(path)


def _register_fiscal_documents(ctrl, pdf_text: str, storage_key: str,
                               ctx: dict | None = None) -> int:
    """Registra em `fiscal_document` toda chave de acesso valida do texto (Onda 3).

    Devolve quantas foram INSERIDAS (duplicata nao conta) — usado so por log/teste; nenhum
    caller decide nada com isso, porque este registro NAO PODE influenciar o destino da conta.
    A regra de negocio fica intacta: CT-e/NF-e sem boleto continua sem gerar conta a pagar; o
    que muda e que o documento deixa de ser esquecido.

    NAO-FATAL por completo (o try envolve ate a varredura): um PDF fiscal mal formado nao
    pode derrubar a extracao financeira do e-mail.
    """
    if not (pdf_text and storage_key):
        return 0
    mod = _fiscal_key()
    if mod is None:
        return 0
    gravados = 0
    try:
        for chave in mod.extract_access_keys(pdf_text):
            doc = mod.parse_access_key(chave)
            if doc and ctrl.register_fiscal_document(doc, storage_key, ctx):
                gravados += 1
                log.info(f"    [FISCAL] {doc['model_name'].upper()} {doc['doc_number']} "
                         f"(serie {doc['series']}) do CNPJ {doc['emitter_cnpj']} registrado")
    except Exception as e:  # noqa: BLE001 — best-effort por design
        log.warning(f"    [FISCAL] falha ao registrar documento de {storage_key}: {e}")

    # Onda 5 — conteudo do CT-e (peso, rota, NF vinculada, frete) da fatura agregada.
    # DEPOIS do laco acima, e nao dentro dele: o conteudo e um UPDATE na linha, entao ela
    # precisa existir. Rodar antes gravaria em nada, sem erro — e o log diria "registrado".
    _register_cte_content(ctrl, pdf_text, storage_key)
    return gravados


def _register_cte_content(ctrl, pdf_text: str, storage_key: str) -> int:
    """Grava peso/rota/NF/frete dos CT-e da fatura agregada (Onda 5, item 5.3).

    Devolve quantos conhecimentos foram atualizados — so para log/teste; nenhum caller decide
    nada com isso. Igual ao resto do gancho fiscal, e NAO-FATAL e sem efeito colateral: nao
    altera o status do e-mail, nao cria nem muda conta a pagar.

    O parser ja e fail-closed (fatura cujo SUB-TOTAL nao fecha devolve lista vazia), entao aqui
    nao ha decisao de qualidade a tomar — se veio lista, ela fecha.
    """
    if not (pdf_text and storage_key):
        return 0
    mod = _cte_content()
    if mod is None:
        return 0
    try:
        itens = mod.parse_braspress_invoice(pdf_text)
        if not itens:
            return 0
        atualizados = sum(1 for item in itens if ctrl.update_fiscal_content(item))
        if atualizados:
            log.info(f"    [FISCAL] conteudo de {atualizados} CT-e gravado "
                     f"(peso/rota/frete) a partir da fatura")
        if atualizados < len(itens):
            log.warning(f"    [FISCAL] {len(itens) - atualizados} de {len(itens)} CT-e da fatura "
                        f"{storage_key} sem conteudo gravado (falha, chave nao registrada ou "
                        f"conteudo de outra fonte)")
        return atualizados
    except Exception as e:  # noqa: BLE001 — best-effort por design
        log.warning(f"    [FISCAL] falha ao extrair conteudo de CT-e de {storage_key}: {e}")
        return 0


def resolve_sk_company(subject=None, body_text=None, sender_email=None, description=None,
                       source_file=None, payer_name=None, email_body_excerpt=None,
                       pdf_lebianco: bool = False, payer_cnpj=None,
                       le_blanc: bool = False) -> int:
    """Empresa pagadora da conta, por PRECEDENCIA (nao regredir a ordem):

    1o LE BLANC (4) -> 2o ester (FARDOS=3) -> 3o referencia a lebianco (2) ->
    4o default (OTIMOTEX TECIDOS=1).

    `le_blanc` e o sinal ja apurado pelo caller (texto/nome do anexo, fornecedor capturado
    antes de _finalize_supplier) — fontes que nao chegam aqui como parametro.
    """
    # 🔴 PRIMEIRO de todos: a LE BLANC vence a ester (decisao do usuario, 2026-09-11).
    # Descer esta checagem para baixo da ester devolveria FARDOS para conta da LE BLANC.
    if (le_blanc or _is_le_blanc_cnpj(payer_cnpj)
            or _has_le_blanc_reference(subject, body_text, sender_email, description,
                                       source_file, payer_name, email_body_excerpt)):
        return SK_COMPANY_LE_BLANC
    # Em seguida: o remetente da FARDOS vence o dominio otimotex.com.br E a mencao a
    # lebianco (decisao do usuario). Mover esta checagem para baixo inverteria a regra.
    if _is_fardos_sender(sender_email):
        return SK_COMPANY_FARDOS
    if pdf_lebianco or _is_lebianco_sender(sender_email) or _subject_has_lebianco(subject):
        return SK_COMPANY_LEBIANCO
    if _has_lebianco_reference(body_text, sender_email, description,
                               source_file, payer_name, email_body_excerpt):
        return SK_COMPANY_LEBIANCO
    return SK_COMPANY_DEFAULT


def apply_sk_company(payload: dict, body_text: str = "", pdf_lebianco: bool = False,
                     le_blanc: bool = False) -> None:
    """Grava payload['sk_company'] pela regra de empresa pagadora, RESPEITANDO valor ja
    presente (mesmo idiom de created_by em register_financial).

    O fornecedor LE BLANC tambem e lido do proprio payload quando as colunas ainda estao la
    (rede universal de register_financial / scripts); nos call sites do pipeline elas ja
    foram removidas por _finalize_supplier, e o sinal chega por `le_blanc`."""
    if payload.get("sk_company"):
        return
    payload["sk_company"] = resolve_sk_company(
        subject=payload.get("subject"),
        body_text=body_text,
        sender_email=payload.get("sender_email"),
        description=payload.get("description"),
        source_file=payload.get("source_file"),
        payer_name=payload.get("payer_name"),
        email_body_excerpt=payload.get("email_body_excerpt"),
        pdf_lebianco=pdf_lebianco,
        payer_cnpj=payload.get("payer_cnpj"),
        le_blanc=le_blanc or _le_blanc_supplier_signal(payload),
    )


# ICMS de importacao — frases (sem acento, substring). NUNCA casar "icms" sozinho: ICMS/GNRE
# normal nao deve cair aqui — exige o par icms+importacao.
_ICMS_IMPORT_PHRASES = ("icms importacao", "icms de importacao",
                        "icms na importacao", "importacao icms")


# ---------------------------------------------------------------------------
# Relacao TRIBUTARIA -> plano de contas (financial_chart_of_account). ESTRITA e
# EXCLUSIVAMENTE para _is_tax_document. Determina o account_code do plano a partir do
# TIPO/CONTEXTO do imposto (nunca do supplier) e resolve para (cost_center_id,
# chart_account_id) via classification_for_account_code (segue o cadastro). Precedencia
# MAXIMA (vence o default do fornecedor) e write-back True (o supplier e atualizado com o
# mesmo destino — exceto OTIMOTEX/funcionario, barrados em apply_forced_classification).
# ---------------------------------------------------------------------------
# Nivel 2 — por document_type, quando a guia JA determina o imposto (sem palavra-chave).
# GNRE = veiculo de ICMS interestadual -> conta propria "GNRE a Recolher" (a menos que ST/
# importacao, tratados antes, no nivel 1); GARE = ICMS/SP. Vem ANTES do scan generico para
# nao rebaixar GNRE (que costuma citar "icms") a 4.1.01.
_TAX_DOCTYPE_CHART_CODES = {
    "gnre": "4.4.01",   # GNRE a Recolher
    "gare": "4.1.01",   # ICMS a Recolher (GARE = ICMS/SP)
    "iss":  "4.1.06",   # ISS a Recolher
    "ipva": "6.4.02",   # IPVA
    "iptu": "6.4.01",   # IPTU
    "das":  "4.4.04",   # Taxas Federais a Recolher (Simples Nacional — sem conta dedicada)
}
# Nivel 3 — fallback por ESFERA do document_type, quando o imposto especifico nao foi
# identificado (ex.: "PAGAMENTO IMPOSTOS" tipo darf, "DARE T05"). 'tributo' (sem esfera)
# NAO entra -> nao forca (evita mis-forcar boleto de fornecedor mal-rotulado).
_TAX_SPHERE_CHART_CODES = {
    "darf": "4.4.04", "gru": "4.4.04", "dae": "4.4.04",           # federal
    # estadual — DAR e DARE nomeiam o mesmo instrumento (migration 133). As formas
    # isoladas ficam junto do valor canonico porque este mapa e' consultado com o rotulo
    # normalizado (_norm_term), mas tambem com o rotulo cru em reprocessadores.
    "dar / dare": "4.4.02", "dare": "4.4.02", "dar": "4.4.02",    # estadual
    "dam": "4.4.03", "duam": "4.4.03", "dam / duam": "4.4.03", "itbi": "4.4.03",  # municipal
}
# Nivel 1 — palavra-chave DISTINTIVA do imposto (assunto+descricao), especifico->generico.
# (termo palavra-inteira, account_code). ICMS-import/ICMS-ST/II/PIS-COFINS-CSLL sao tratados
# a parte em _resolve_tax_chart_code (frases/combinacoes). 'das'/'gare'/'gnre'/'dare'/'dam'
# NAO entram aqui (colidem com palavras do PT ou sao ambiguos) — resolvem por doctype/esfera.
_TAX_KEYWORD_CHART_CODES = (
    ("irrf",   "4.2.03"),   # IRRF a Recolher
    ("irpj",   "4.2.01"),   # IRPJ a Recolher
    ("csll",   "4.2.02"),   # CSLL a Recolher
    ("inss",   "4.2.04"),   # INSS Retido a Recolher
    ("iss",    "4.1.06"),   # ISS a Recolher
    ("ipi",    "4.1.03"),   # IPI a Recolher
    ("cofins", "4.1.05"),   # COFINS a Recolher
    ("pis",    "4.1.04"),   # PIS a Recolher
    ("icms",   "4.1.01"),   # ICMS a Recolher
    ("ipva",   "6.4.02"),   # IPVA
    ("iptu",   "6.4.01"),   # IPTU
)


def _resolve_tax_chart_code(document_type: str | None, blob: str,
                            *, sender_email: str | None = None) -> str | None:
    """account_code do plano de contas para uma GUIA TRIBUTARIA, do TIPO/CONTEXTO do imposto
    (nunca do supplier). `blob` = assunto+descricao(+corpo) JA normalizado (`_ns_body`, sem
    acento). Ordem: (1) imposto distintivo por frase/palavra; (2) por document_type especifico;
    (3) palavra-chave distintiva no texto; (4) fallback por esfera. Retorna account_code ou
    None (nao determinavel -> o chamador nao forca)."""
    dt = (document_type or "").strip().lower()
    # (1) frases/combinacoes especificas (maior prioridade)
    if any(p in blob for p in _ICMS_IMPORT_PHRASES):
        return "4.3.05"                                    # ICMS Importacao a Recolher
    if any(p in blob for p in _ICMS_ST_PHRASES) or (
            dt == GNRE_DOC_TYPE and _is_lebianco_sender(sender_email)):
        return "4.1.02"                                    # ICMS-ST a Recolher
    if "imposto de importacao" in blob:
        return "4.3.01"                                    # Imposto de Importacao (II) a Recolher
    if _has_word(blob, "pis") and _has_word(blob, "cofins") and (
            _has_word(blob, "csll") or "retid" in blob):
        return "4.2.05"                                    # PIS/COFINS/CSLL Retidos
    # (2) document_type que JA determina o imposto (GNRE/GARE/ISS/IPVA/IPTU/DAS)
    if dt in _TAX_DOCTYPE_CHART_CODES:
        return _TAX_DOCTYPE_CHART_CODES[dt]
    # (3) palavra-chave distintiva do imposto no texto (refina DARF/DARE/GRU)
    for term, code in _TAX_KEYWORD_CHART_CODES:
        if _has_word(blob, term):
            return code
    # (4) fallback por esfera do document_type
    return _TAX_SPHERE_CHART_CODES.get(dt)


def resolve_forced_classification(ctrl, document_type: str | None, subject: str | None,
                                  *extra_texts: str | None,
                                  sender_email: str | None = None,
                                  sk_supplier: int | None = None) -> tuple[int, int, bool] | None:
    """Classificacao contabil FORCADA (retorna (cost_center_id, chart_account_id, write_back)
    ou None).

    Precedencia MAXIMA para GUIA TRIBUTARIA (`_is_tax_document`): a conta e relacionada ao
    plano de contas pelo TIPO/CONTEXTO do imposto (`_resolve_tax_chart_code` ->
    `classification_for_account_code`), VENCENDO o default do fornecedor. Grava com write-back
    (write_back=True; a exclusao OTIMOTEX/funcionario fica em apply_forced_classification). Se a
    guia nao permite determinar (sem sinal, ou codigo ausente no cadastro), NAO forca (cai no
    comportamento atual — default do fornecedor).

    EXCLUSAO: fornecedores em `TAX_CLASSIFICATION_EXCLUDED_SK_SUPPLIERS` (ex.: Dr. Ricardo,
    despachante — reembolso/honorarios/juridico) NAO recebem classificacao tributaria forcada —
    a regra e pulada e a conta mantem o default do fornecedor / o valor da extracao.

    Abaixo (NAO-tributario): TRANSPORTE — CT-e/frete -> Logistica / Servicos de Transportadoras
    (com write-back). So assunto + document_type (nao a descricao/corpo — evita falso positivo)."""
    if (_is_tax_document(document_type)
            and sk_supplier not in TAX_CLASSIFICATION_EXCLUDED_SK_SUPPLIERS):
        blob = " ".join(_ns_body(t) for t in (subject, *extra_texts) if t)
        code = _resolve_tax_chart_code(document_type, blob, sender_email=sender_email)
        if code:
            cost_center_id, chart_account_id = ctrl.classification_for_account_code(code)
            if cost_center_id or chart_account_id:
                return (cost_center_id, chart_account_id, True)
    if _is_transport_context(subject, None, document_type):
        return (CC_LOGISTICA, CA_TRANSPORTADORAS, True)
    return None


def apply_forced_classification(ctrl, payload: dict, extra_text: str | None = None) -> None:
    """Aplica as regras de classificacao FORCADA (extracao de e-mail): forca
    cost_center_id/chart_account_id na conta por tipo de documento e, quando a regra pede,
    grava a mesma classificacao no supplier (write-back).

    Deve rodar APOS _finalize_supplier (que ja setou sk_supplier + o default do fornecedor)
    e ANTES da gravacao — a classificacao forcada SOBREPOE o default do fornecedor. Textos
    escaneados: assunto + descricao do documento (extraida) + `extra_text` (o corpo do e-mail
    no caminho de corpo). O remetente (`sender_email`) tambem e um sinal: GNRE de @lebianco
    vira ICMS-ST. Write-back nunca ocorre para a OTIMOTEX (sk_supplier=1)."""
    # Cadeia de reembolso: a conta fica na classificacao do cadastro, juridica, inclusive quando
    # o assunto ou o tipo citam transporte ou tributo.
    if payload.get(SUPPLIER_SIGNAL_KEY) == SUPPLIER_SIGNAL_FIXED_CHAIN:
        return
    override = resolve_forced_classification(
        ctrl, payload.get("document_type"),
        payload.get("subject"), payload.get("description"), extra_text,
        sender_email=payload.get("sender_email"),
        sk_supplier=payload.get("sk_supplier"),
    )
    if not override:
        return
    cost_center_id, chart_account_id, write_back = override
    payload["cost_center_id"] = cost_center_id
    payload["chart_account_id"] = chart_account_id

    sk_supplier = payload.get("sk_supplier")
    # 🔴 SINAL FRACO NAO ESCREVE NO CADASTRO. Quando o fornecedor foi identificado por um
    # sinal CIRCUNSTANCIAL do e-mail (fallback 1b — o e-mail de quem ENCAMINHOU), a conta
    # ainda recebe a classificacao forcada, mas o cadastro dele NAO e' reescrito: a guia e'
    # do FISCO, nao do encaminhador, e o write-back valeria para todas as contas futuras
    # dele. Antes do 1b esse caso caia na OTIMOTEX, que a linha seguinte ja isentava — a
    # protecao existia por acidente do destino, e esta marca a torna deliberada.
    if _is_weak_supplier_signal(payload):
        log.info(f"    [CLASSIFICACAO-FORCADA] write-back SUPRIMIDO para sk={sk_supplier}: "
                 f"fornecedor veio de sinal fraco "
                 f"({payload.get(SUPPLIER_SIGNAL_KEY)}) — a conta recebe a classificacao, "
                 f"o cadastro nao")
        return
    # Write-back so quando a regra pede E o fornecedor nao e a OTIMOTEX (sk=1). Best-effort.
    if write_back and sk_supplier and sk_supplier != OTIMOTEX_SK_SUPPLIER:
        ctrl.update_supplier_classification(sk_supplier, cost_center_id, chart_account_id)


def apply_contact_writeback(ctrl, payload: dict, extra_text: str | None = None) -> None:
    """Detecta chave PIX / telefone / WhatsApp no texto do e-mail e grava no cadastro
    do fornecedor (write-back, 2 slots). Roda APOS _finalize_supplier (sk_supplier ja
    setado). Best-effort — NUNCA derruba a gravacao da conta. NAO escreve no payload
    (financial_account_control nao tem colunas de contato). Textos escaneados: assunto
    + descricao + corpo (email_body_excerpt/extra_text)."""
    sk_supplier = payload.get("sk_supplier")
    if not sk_supplier or sk_supplier == OTIMOTEX_SK_SUPPLIER:
        return
    # O texto descreve o orgao ou o cliente do processo, nao o remetente reembolsado.
    if payload.get(SUPPLIER_SIGNAL_KEY) == SUPPLIER_SIGNAL_FIXED_CHAIN:
        return
    try:
        parts = [payload.get("subject"), payload.get("description"),
                 payload.get("email_body_excerpt"), extra_text]
        text = "\n".join(p for p in parts if p)
        if not text.strip():
            return
        # Nunca gravar o CNPJ do PAGADOR (OTIMOTEX) como chave PIX do fornecedor — o
        # bloco do pagador vem no corpo reencaminhado e pode ficar perto de "pix".
        exclude = set()
        pcnpj = re.sub(r"\D", "", str(payload.get("payer_cnpj") or ""))
        if len(pcnpj) == 14:
            exclude.add(pcnpj)
        own = ctrl.company_cnpj() if hasattr(ctrl, "company_cnpj") else None
        if own:
            exclude.add(re.sub(r"\D", "", own))
        contacts = parse_supplier_contacts(text, exclude_pix=exclude)
        if any(contacts.values()):
            ctrl.update_supplier_contact(
                sk_supplier,
                pix=contacts["pix"], phone=contacts["phone"], whatsapp=contacts["whatsapp"],
            )
    except Exception as e:
        log.warning(f"Falha ao detectar/gravar contato do fornecedor {sk_supplier}: {e}")


# Acronimos/frases de GUIA TRIBUTARIA no ASSUNTO -> document_type canonico (lowercase,
# como no CHECK do banco e no enum @sheild/shared). O ASSUNTO e o sinal MAIS confiavel
# do tipo de guia: quem encaminha o pagamento digita o tipo certo ("PAGAMENTO DARE -
# REF. T05S1"), enquanto as guias estaduais sao visualmente quase identicas (DARE x GARE
# x GNRE) e o PDF/Claude troca uma pela outra. Casado por PALAVRA INTEIRA (_has_word),
# sem acento. CONSERVADOR: acronimos que colidem com palavras do portugues ('das' =
# artigo, 'dam', 'dar' = verbo) NAO sao casados pela forma pura — so por frase
# inequivoca ('simples nacional'/'simei', 'dar modelo 1') para nao gerar falso positivo
# em "pagamento DAS contas" nem em "favor dar baixa".
_SUBJECT_TAX_DOC_KEYWORDS: list[tuple[str, list[str]]] = [
    ("darf",       ["darf"]),
    ("gps",        ["gps"]),
    ("das",        ["simples nacional", "simei"]),
    ("gru",        ["gru"]),
    # DAR / DARE — os dois acronimos estaduais num tipo so (migration 133). "dare" e'
    # inequivoco e entra puro; "dar" so por FRASE, com o mesmo tratamento conservador de
    # 'das'. Aqui o risco e' o MAIOR de todas as listas, porque este mapa SOBREPOE a
    # classificacao do PDF (ver o call site em build_financial_payload): um assunto
    # "favor dar baixa" com "dar" solto transformaria um DARF corretamente extraido.
    # 🔴 "documento de arrecadacao estadual" FICOU DE FORA — e' o nome por extenso do
    # DAE em PE/CE, e este par vem ANTES do 'dae'.
    ("dar / dare", ["dare", "dar modelo 1", "dar-1", "dar/aut", "dar avulso"]),
    ("dae",        ["dae"]),
    ("gnre",       ["gnre"]),
    ("gare",       ["gare"]),
    ("ipva",       ["ipva"]),
    ("iptu",       ["iptu"]),
    ("iss",        ["iss"]),
    ("itbi",       ["itbi"]),
    ("dam / duam", ["duam"]),
    ("multa",      ["multa", "penalidade", "auto de infracao"]),
]


def _classify_tax_doc_type_from_subject(subject: str | None) -> str | None:
    """Detecta a GUIA TRIBUTARIA pelo ACRONIMO EXPLICITO no assunto (DARE/GARE/GNRE/
    DARF/...). Precedencia sobre a classificacao do PDF: o remetente declarou o tipo no
    assunto e as guias estaduais confundem o extrator. Casa por PALAVRA INTEIRA, sem
    acento. Retorna o document_type canonico (lowercase) ou None."""
    if not subject:
        return None
    blob = _ns_body(subject)
    for doc_type, terms in _SUBJECT_TAX_DOC_KEYWORDS:
        if any(_has_word(blob, term) for term in terms):
            return doc_type
    return None


def _brl_to_decimal(raw: str | None):
    """Converte valor em formato BR ('8.650,00' ou '8650,00') para float.

    O _to_decimal acima nao trata separador de milhar — necessario aqui pois
    o valor vem direto do texto do e-mail, nao normalizado pelo extract_pdf.
    """
    if not raw:
        return None
    s = re.sub(r"[^\d,.]", "", raw)
    # Vírgula = separador decimal BR. Aceita 1-3 casas: um 3º dígito é digitação com
    # zero a mais (ex.: "1.799,960" → 1799,96) — o round(…,2) normaliza. Sem esse
    # tolerância, "1.799,960" caía no ramo de milhar e virava 1,8 (bug real, id 186).
    if re.search(r",\d{1,3}$", s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _extract_body_amount(body_text: str) -> "float | None":
    """Determina o valor a pagar a partir do corpo do e-mail.

    Regra (decisao de negocio):
      0. Valor "liquido"/"a pagar" (montante efetivo, apos descontos) tem
         precedencia MAXIMA — Ex.: fatura Rodonaves "Valor liquido R$ 12.985,52".
      1. Valor rotulado como "Total"/"Valor Total" tem precedencia — quando o
         corpo lista parcelas (lado a lado, somando ou subtraindo), o total e o
         valor a pagar. Ex.: "Valor: R$ 297,08 + R$ 6,96 / Total: R$ 304,04".
      2. Sem rotulo de total e com varios valores → soma as parcelas (fallback),
         MAS valores identicos repetidos (mesmo montante sob rotulos diferentes,
         ex.: "Valor da fatura" == "Valor liquido") contam como UM so — nunca
         somar; e R$ 0,00 (ex.: "Decrescimo R$ 0,00") e ignorado.
      3. Um unico valor → o proprio valor.
      4. Sem "R$": valor ROTULADO ("Valor 50,00"/"Total 304,04") — precedencia ao total.
      5. Nenhum valor → None.
    """
    net_match = _BODY_NET_RE.search(body_text)
    if net_match:
        return _brl_to_decimal(net_match.group(1))

    total_match = _BODY_TOTAL_RE.search(body_text)
    if total_match:
        return _brl_to_decimal(total_match.group(1))

    # Ignora R$ 0,00 (linhas "Decrescimo/Desconto R$ 0,00" nao sao valor a pagar).
    valores = [v for v in (_brl_to_decimal(m) for m in _BODY_AMOUNT_RE.findall(body_text))
               if v is not None and v > 0]
    if len(valores) == 1:
        return valores[0]
    if valores:
        # Valores todos IDENTICOS = o mesmo montante repetido (subtotal/liquido/
        # total sob rotulos distintos) → e UM valor, nao parcelas. Somar duplicava
        # (caso Rodonaves). So soma quando ha valores REALMENTE distintos (parcelas).
        if len(set(valores)) == 1:
            return valores[0]
        return round(sum(valores), 2)

    # Fallback sem "R$": numero rotulado por "Valor"/"Total" (precedencia ao total).
    rotulados = _BODY_LABELED_AMT_RE.findall(body_text)  # [(rotulo, numero), ...]
    if rotulados:
        totais = [num for (lbl, num) in rotulados if "total" in lbl.lower()]
        return _brl_to_decimal(totais[0] if totais else rotulados[0][1])
    return None


def _extract_body_installments(body_text: str) -> "list[dict]":
    """Detecta uma TABELA de boletos/parcelas no corpo (documento, parcela, emissão,
    vencimento, valor, dias) e devolve uma lista de parcelas individuais.

    Regra de negócio (NÃO regredir): quando o corpo lista MÚLTIPLOS títulos com
    documentos/parcelas e vencimentos diferentes, NUNCA criar uma conta somada com o
    total — criar UMA conta por boleto. Esta função alimenta esse caminho.

    Retorna [] quando não há tabela aplicável: menos de 2 linhas, OU todas as linhas
    com o MESMO vencimento E a MESMA (documento, parcela) — aí não é um conjunto de
    parcelas distintas e o caminho de valor único/total continua valendo.
    """
    rows: list[dict] = []
    for doc, parcela, emis, venc, valor in _BODY_INSTALLMENTS_RE.findall(body_text or ""):
        amount = _brl_to_decimal(valor)
        if amount is None:
            continue
        rows.append({
            "doc": doc,
            "parcela": parcela,
            "issue_date": _br_date_to_iso(emis),
            "due_date": _br_date_to_iso(venc),
            "amount": amount,
        })
    if len(rows) < 2:
        return []
    distinct_due = {r["due_date"] for r in rows}
    distinct_doc = {(r["doc"], r["parcela"]) for r in rows}
    if len(distinct_due) < 2 and len(distinct_doc) < 2:
        return []
    return rows


def _extract_body_invoice_rows(body_text: str) -> "list[dict]":
    """Linhas de uma TABELA DE FATURAS no corpo (documento, emissão, vencimento,
    valor e a linha digitável DAQUELA linha) — ver _BODY_INVOICE_ROW_RE.

    Complementa `_extract_body_installments` (layout com parcela/dias, OBER) para o
    layout sem parcela (MOVVI): o que identifica a linha é a FORMA (nº do documento
    + duas datas + valor), não um rótulo — que na tabela HTML achatada fica no
    cabeçalho, longe do valor.

    A linha digitável é buscada no SEGMENTO da própria linha (do início dela até o
    início da próxima), nunca no corpo inteiro: numa tabela de N faturas cada linha
    tem o SEU boleto, e herdar o barcode da primeira faria as demais colidirem na
    dedup por código de barras — perdendo títulos em silêncio. A ÚLTIMA linha não tem
    "próxima" que a delimite, então o segmento dela é limitado por
    `_INVOICE_ROW_BARCODE_WINDOW` — sem esse teto ela varreria até o fim do corpo e
    poderia adotar uma linha digitável do rodapé, que não é dela.

    Sem gate: devolve todas as linhas encontradas ([] quando nenhuma). Os
    consumidores decidem (conta única × uma conta por fatura).
    """
    text = body_text or ""
    matches = list(_BODY_INVOICE_ROW_RE.finditer(text))
    rows: list[dict] = []
    for i, m in enumerate(matches):
        doc = (m.group(1) or "").strip(" .,;")
        amount = _brl_to_decimal(m.group(4))
        # Documento inválido (data pura) ou valor ilegível → a linha não é utilizável.
        if not doc or _BODY_DATE_ONLY_RE.fullmatch(doc) or amount is None:
            continue
        end = (matches[i + 1].start() if i + 1 < len(matches)
               else min(len(text), m.start() + _INVOICE_ROW_BARCODE_WINDOW))
        rows.append({
            "doc":        doc,
            "issue_date": _br_date_to_iso(m.group(2)),
            "due_date":   _br_date_to_iso(m.group(3)),
            "amount":     amount,
            "barcode":    _normalize_body_barcode_allow_misread(
                _extract_body_linha_digitavel(text[m.start():end])),
        })
    return rows


def _row_field(row: "dict | None", field: str):
    """Campo da linha da tabela de faturas, tolerante à linha ausente — permite usar
    a tabela como fallback em cadeia (`rotulado or tabela or padrão`) sem um `if`
    extra por campo no `extract_from_email_body`."""
    return row.get(field) if row else None


def _extract_body_invoice_row(body_text: str) -> "dict | None":
    """Primeira linha da tabela de faturas do corpo (ou None). Usada para preencher
    as LACUNAS do payload de conta única — nº do documento, emissão e vencimento que
    os regex ancorados em rótulo não alcançam na tabela achatada."""
    rows = _extract_body_invoice_rows(body_text)
    return rows[0] if rows else None


def _extract_body_invoice_table(body_text: str) -> "list[dict]":
    """Tabela de faturas com MÚLTIPLOS títulos distintos → uma conta por fatura.

    Mesmo gate (e mesma regra de negócio — NUNCA somar) de
    `_extract_body_installments`: [] com menos de 2 linhas ou quando todas têm o
    MESMO vencimento E o MESMO documento — aí o caminho de conta única vale.
    """
    rows = _extract_body_invoice_rows(body_text)
    if len(rows) < 2:
        return []
    if len({r["due_date"] for r in rows}) < 2 and len({r["doc"] for r in rows}) < 2:
        return []
    return rows


def _br_date_to_iso(raw: str | None) -> str | None:
    """Converte data 'dd/mm/aaaa' ou 'dd/mm/aa' do corpo do e-mail para 'aaaa-mm-dd'."""
    if not raw:
        return None
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _iso_date_to_ddmmyy(iso_date: str | None) -> str | None:
    """Converte data 'aaaa-mm-dd' para 'ddmmaa' — usado para compor invoice_number."""
    if not iso_date:
        return None
    try:
        return datetime.strptime(iso_date[:10], "%Y-%m-%d").strftime("%d%m%y")
    except ValueError:
        return None


def _format_brl(value) -> str:
    """Formata um valor numerico como moeda BR: 10999.99 -> 'R$ 10.999,99'."""
    # f-string usa formato US ('10,999.99'); troca os separadores para o padrao BR.
    s = f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


def _synthetic_invoice_number(document_type, amount, iso_date, payment_method="") -> str | None:
    """N documento sintetico quando o documento nao traz numero proprio.

    Regra de negocio:
    - Pagamento PIX sem tipo claro (payment_method='pix' E document_type='outro'):
      forma de pagamento + '_' + valor BR. Ex.: 'pix_R$ 10.999,99'.
    - Demais tipos: '{tipo}_{ddmmaa(vencimento|emissao)}' quando ha data.
    Retorna None quando nao ha base para gerar (sem regra PIX e sem data).
    """
    pm = (payment_method or "").lower()
    if pm == "pix" and (document_type or "").lower() == "outro" and amount is not None:
        return f"{pm}_{_format_brl(amount)}"
    ddmmyy = _iso_date_to_ddmmyy(iso_date)
    if ddmmyy:
        return f"{document_type or 'outro'}_{ddmmyy}"
    return None


# Numero de documento SINTETICO (gerado por _synthetic_invoice_number quando o
# documento nao traz numero proprio): 'PIX_R$ ...' ou '{tipo}_{ddmmaa}'. NAO e um
# identificador confiavel — dois boletos distintos do mesmo fornecedor, mesmo valor
# e mesmo vencimento (ou vencimento DEFAULTADO p/ a data da extracao) colidem nesse
# numero. Por isso a dedup de conteudo (impressao 2) o IGNORA: o codigo de barras
# (impressao 1) distingue os documentos.
_SYNTHETIC_INVOICE_RE = re.compile(r"_\d{6}(?:\(\d+\))?$")


def _is_synthetic_invoice_number(invoice: str | None) -> bool:
    s = (invoice or "").strip()
    if s.upper().startswith("PIX_"):
        return True
    return bool(_SYNTHETIC_INVOICE_RE.search(s))


# Teto da consulta da familia `base`/`base(N)` em unique_invoice_number. Folgado: a maior
# familia real hoje tem 3 membros ('pix_R$ 217,00', '(2)', '(3)').
_INVOICE_FAMILY_LIMIT = 1000


def _pgrst_quote(value: str) -> str:
    """Valor entre aspas para filtro logico do PostgREST (`or=(...)`): sem as aspas, a
    virgula e o ponto de 'pix_R$ 1.590,00' seriam lidos como separadores da sintaxe."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _invoice_family_filter(base: str) -> str:
    """Filtro `or` que traz `base` e as variantes `base(N)` — e nada mais relevante. O `_`
    de 'pix_' e curinga do LIKE, mas a superconjunto e inofensiva: a decisao e por igualdade
    exata em _next_free_invoice_number."""
    return (f"(invoice_number.eq.{_pgrst_quote(base)},"
            f"invoice_number.like.{_pgrst_quote(base + '(*')})")


def _next_free_invoice_number(base: str, existing: "set[str]") -> str:
    """`base` se livre; senao o primeiro `base(N)` livre, N >= 2."""
    if base not in existing:
        return base
    n = 2
    while f"{base}({n})" in existing:
        n += 1
    return f"{base}({n})"


def _same_title(novo_invoice, cand_invoice) -> bool:
    """Os dois documentos sao o MESMO TITULO, do ponto de vista do Nº DE DOCUMENTO?

    Usado como guarda da impressao 1b da dedup (fornecedor + nosso numero). Devolve
    True — "pode deduplicar" — em dois casos:
      - os numeros PROPRIOS coincidem (comparados so pelos DIGITOS: '001/00561066674-1'
        e '00561066674' sao o mesmo titulo escrito de formas diferentes); ou
      - um dos lados NAO tem numero proprio (ausente ou SINTETICO tipo 'boleto_150826'),
        e entao ele nao contradiz nada — o nosso numero segue decidindo sozinho, como
        antes desta guarda.

    So devolve False quando AMBOS tem numero proprio e eles DIFEREM: dois titulos
    distintos do mesmo fornecedor. Conservador de proposito — na duvida, mantem o
    comportamento anterior, porque deduplicar a mais PERDE um pagavel em silencio."""
    a = re.sub(r"\D", "", str(novo_invoice or ""))
    b = re.sub(r"\D", "", str(cand_invoice or ""))
    if _is_synthetic_invoice_number(str(novo_invoice or "")) or not a:
        return True
    if _is_synthetic_invoice_number(str(cand_invoice or "")) or not b:
        return True
    # Comparacao por CONTINENCIA, nao por igualdade: o mesmo titulo aparece com prefixo de
    # carteira e/ou DV conforme o campo ('001/00561066674-1' -> '001005610666741' contem
    # '00561066674'). Exige >= 6 digitos no lado menor para que numeros curtos nao casem
    # por acaso — abaixo disso a continencia nao significa nada.
    menor, maior = (a, b) if len(a) <= len(b) else (b, a)
    if len(menor) < 6:
        return a == b
    return menor in maior


def _own_document_number(invoice, nosso):
    """Nº de documento PRÓPRIO do título, ou None quando `invoice` é só a CÓPIA do nosso número.

    Até 2026-09-15 o prompt gravava o NOSSO NÚMERO em `invoice_number` nos boletos (432 contas).
    Comparada a um boleto novo, que traz o 'Nº do Documento' de verdade, uma conta desse período
    pareceria OUTRO título em `_same_title` — e a 2ª via de um título antigo deixaria de
    deduplicar pela 1b, criando conta duplicada. Cópia do nosso número não é número de documento:
    sai da comparação, e a guarda cai no ramo conservador ("não contradiz")."""
    a = re.sub(r"\D", "", str(invoice or ""))
    b = re.sub(r"\D", "", str(nosso or ""))
    if a and a == b:
        return None
    return invoice


def _distinct_nosso_numero(a, b) -> bool:
    """True só quando os DOIS nossos números são reais e DIFEREM (comparados por dígitos:
    '009/06001098465-9' e '009 / 06001098465 - 9' são o mesmo) — prova de títulos distintos."""
    if not (_is_real_nosso_numero(str(a or "")) and _is_real_nosso_numero(str(b or ""))):
        return False
    return re.sub(r"\D", "", str(a)) != re.sub(r"\D", "", str(b))


def _is_real_nosso_numero(nn: str | None) -> bool:
    """True se `nn` parece um NOSSO NÚMERO real do banco (>= 8 dígitos, não só zeros).
    O nosso número identifica o TÍTULO no banco e é ESTÁVEL entre reemissões (2ª via /
    aviso de vencimento mantêm o mesmo), então é chave de dedup imune a mudança de
    valor (juros) e vencimento. Guarda contra vazio/curto/lixo para não deduplicar
    títulos distintos por engano."""
    d = re.sub(r"\D", "", nn or "")
    return len(d) >= 8 and d.strip("0") != ""


# ── Resolvedores de campo do corpo ─────────────────────────────────────────────
# Cada campo do corpo e uma CADEIA DE PRECEDENCIA (rotulado -> tabela -> padrao).
# Mantidas inline, cada regra nova virava mais um ramo dentro de extract_from_email_body,
# que chegou a complexidade cognitiva 64. Aqui cada cadeia e uma funcao PURA, testavel
# isoladamente; a funcao principal so orquestra. Comportamento inalterado — a ordem de
# precedencia de cada cadeia e exatamente a que estava inline.

def _is_pix_key_cpf(body_text: str, cpf_match: "re.Match[str]") -> bool:
    """O CPF casado e o tipo de uma CHAVE PIX ("Pix CPF: ...", "CPF ... (PIX)")? Funcao PURA."""
    start  = cpf_match.start()
    prefix = body_text[max(0, start - _BODY_PIX_KEY_LOOKBEHIND):start]
    suffix = body_text[cpf_match.end():cpf_match.end() + _BODY_PIX_KEY_LOOKAHEAD]
    return bool(_BODY_PIX_KEY_PREFIX_RE.search(prefix)
                or _BODY_PIX_KEY_SUFFIX_RE.search(suffix))


def _body_pix_key_cpf(body_text: "str | None") -> "str | None":
    """Primeiro CPF de 11 digitos do corpo que e CHAVE PIX; None se nenhum. Funcao PURA."""
    text = body_text or ""
    for cpf_match in _BODY_CPF_RE.finditer(text):
        digits = re.sub(r"\D", "", cpf_match.group(1))
        if len(digits) == 11 and _is_pix_key_cpf(text, cpf_match):
            return digits
    return None


# Palavras que nao distinguem um fornecedor de outro: forma juridica, titulo, preposicao.
_SUPPLIER_NAME_STOPWORDS = frozenset({
    "ltda", "me", "epp", "eireli", "sa", "cia", "dr", "dra", "de", "da", "do", "das", "dos",
    "e", "the", "and", "mei", "ss",
})


def _supplier_name_tokens(name: "str | None") -> "frozenset[str]":
    """Palavras significativas de um nome (sem acento, minusculas, >= 3 caracteres)."""
    words = re.findall(r"[a-z0-9]+", _strip_accents_lower(name or ""))
    return frozenset(w for w in words if len(w) >= 3 and w not in _SUPPLIER_NAME_STOPWORDS)


def _supplier_names_match(a: "str | None", b: "str | None") -> bool:
    """Os dois nomes descrevem o MESMO fornecedor? Tolera pontuacao, acento, titulo e um
    parentese a mais ("DR. FLAVIO PRADO" x "DR.FLAVIO PRADO (ADVOGADO)").

    As palavras do nome MENOR precisam estar todas no maior, e o menor precisa ter 2+ palavras
    (ou os dois serem iguais): uma palavra so ("JACACAR", "MECANICA") nao prova nada."""
    ta, tb = _supplier_name_tokens(a), _supplier_name_tokens(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    menor, maior = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return len(menor) >= 2 and menor <= maior


def _confirmed_pix_key_cpf(ctrl, supplier_name: "str | None",
                           body_text: "str | None") -> "str | None":
    """CPF da chave PIX do corpo, SO quando ele ja pertence ao cadastro do fornecedor nomeado.

    🔴 A chave PIX pode ser de um TERCEIRO (o mecanico dos e-mails 3390-3392) ou do proprio
    fornecedor pessoa fisica (conta 1677, advogado). So o cadastro distingue: o CPF volta a
    identificar quando esta em UM unico cadastro ATIVO cujo nome bate com o rotulado. CPF sem
    cadastro, de outro cadastro, em cadastro removido ou falha de consulta ⇒ None — a RPC so
    ve o nome. Nunca o contrario: o passo por nome da RPC chama _enrich_supplier, e um CPF de
    terceiro enviado ali seria GRAVADO no cadastro e passaria a sequestrar contas (sk 1497)."""
    lookup = getattr(ctrl, "find_supplier_by_cpf", None)
    cpf = _body_pix_key_cpf(body_text)
    if not (lookup and cpf and supplier_name):
        return None
    rows = lookup(cpf)
    if not rows or len(rows) != 1 or rows[0].get("deleted_at"):
        return None
    row = rows[0]
    if (_supplier_names_match(supplier_name, row.get("legal_name"))
            or _supplier_names_match(supplier_name, row.get("trade_name"))):
        return cpf
    return None


def _resolve_body_supplier_identity(body_text: str,
                                    labeled_name: "str | None" = None,
                                    ) -> "tuple[str | None, str | None, str | None]":
    """(nome, CNPJ, CPF) do fornecedor extraidos do corpo por ROTULO.

    Nome: rotulo na MESMA linha (_BODY_NAME_RE) e, sem ele, o bloco "Dados do emissor"
    com o valor na linha seguinte (_BODY_ISSUER_RE) — o rotulo na mesma linha mantem a
    precedencia. CNPJ/CPF so valem com a quantidade exata de digitos.

    🔴 CPF de CHAVE PIX nao identifica o fornecedor quando ja ha CNPJ ou nome rotulado
    (`labeled_name` e o nome achado FORA do trecho, no caso da janela do caminho do anexo).
    O PIX pode ir a um TERCEIRO: e-mails 3390-3392 (06/11/2026) pediam pagamento a RDR
    DISTRIBUIDORA, TURBO DRIVE e ELG com "Pix CPF" do MECANICO que comprou as pecas. O CPF
    foi gravado no cadastro criado para a RDR (sk 1497), o passo de CPF da RPC (que roda
    ANTES do nome e depois do CNPJ nao casado) puxou as outras duas para ele, e a TURBO DRIVE
    — mesmo valor e vencimento — virou `duplicidade` da RDR. Sem nome nem CNPJ, a chave PIX
    segue sendo a unica identidade e vale (e-mails da Liftec: "PIX (CPF): ..." sem rotulo).

    Com nome rotulado, a chave pode ser do PROPRIO fornecedor pessoa fisica (conta 1677,
    "NOME: DR.FLAVIO PRADO (ADVOGADO) / PIX CPF ..."): esta funcao PURA nao tem como saber e a
    descarta; quem a devolve, conferindo o cadastro, e _confirmed_pix_key_cpf em
    _finalize_supplier. Todos os CPFs rotulados sao avaliados: um CPF de identidade ("CPF:")
    depois de uma chave PIX descartada continua valendo."""
    label_match = (_BODY_NAME_RE.search(body_text)
                   or _BODY_ISSUER_RE.search(body_text))
    supplier_name = label_match.group(1).strip() if label_match else None

    cnpj_match    = _BODY_CNPJ_RE.search(body_text)
    supplier_cnpj = re.sub(r"\D", "", cnpj_match.group(0)) if cnpj_match else None
    if supplier_cnpj and len(supplier_cnpj) != 14:
        supplier_cnpj = None

    has_identity = bool(supplier_cnpj or supplier_name or labeled_name)
    supplier_cpf = None
    for cpf_match in _BODY_CPF_RE.finditer(body_text):
        digits = re.sub(r"\D", "", cpf_match.group(1))
        if len(digits) != 11:
            continue
        if not _is_pix_key_cpf(body_text, cpf_match):
            supplier_cpf = digits          # CPF de identidade vence qualquer chave PIX
            break
        if supplier_cpf is None and not has_identity:
            supplier_cpf = digits          # chave PIX como unica identidade; segue procurando

    return supplier_name, supplier_cnpj, supplier_cpf


def _resolve_body_barcode(body_text: str) -> "str | None":
    """Linha digitavel do corpo. Normalizacao canonica: 44/48 mantidos, 47 -> 44.

    PRECEDENCIA — a FORMA vence o ROTULO: `_extract_body_linha_digitavel` valida a
    estrutura dos 5 campos FEBRABAN (5-5 / 5-6 / 5-6 / 1 / 14), enquanto
    `_BODY_BARCODE_RE` aceita quaisquer `[\\d.\\s]{47,60}` depois do rotulo — e `\\s`
    inclui QUEBRA DE LINHA, entao ele pode COLAR digitos de linhas diferentes num codigo
    inventado. O rotulo fica como fallback porque cobre o que a forma estruturada nao
    cobre: a linha digitavel de ARRECADACAO (48 digitos, outro layout).

    Por ser CAPTURA FROUXA, o fallback usa a variante que VALIDA o DV; a extracao
    estruturada nao — ver `extract_pdf.normalize_barcode` para o porque da assimetria."""
    structured = _normalize_body_barcode_allow_misread(
        _extract_body_linha_digitavel(body_text))
    if structured:
        return structured
    m = _BODY_BARCODE_RE.search(body_text)
    return _normalize_body_barcode(m.group(1)) if m else None


# Fontes do Nº DO DOCUMENTO no corpo, em ORDEM DE PRECEDENCIA. O 2o item do par formata
# o valor capturado (o bill da SIEG vira 'sieg_<bill>'). A justificativa de cada fonte
# esta na definicao do respectivo regex.
_BODY_INVOICE_SOURCES = (
    (_BODY_INVOICE_RE,    None),        # NF / NFe / nota fiscal / "fatura nº" + digitos
    (_BODY_DOCNUM_RE,     None),        # rotulo "Numero do documento" (alfanumerico)
    (_BODY_INVOICE_NO_RE, None),        # "Fatura No: NNNN" (sem o sinal º/°)
    (_BODY_CHARGE_NUM_RE, None),        # "Cobranca Nº NNNN" (plataforma de assinatura)
    (_BODY_SIEG_BILL_RE,  "sieg_{}"),   # link app.sieg.com/faturas?bill=NNN
)


def _resolve_body_invoice_number(body_text: str, table_row: "dict | None") -> "str | None":
    """Nº do documento do corpo, na ordem de _BODY_INVOICE_SOURCES; sem nenhuma fonte
    rotulada, cai na linha da tabela de faturas e, por ultimo, no nº CURTO de nota ("NF 57").
    None quando nada identifica o titulo — ai o chamador gera o nº SINTETICO."""
    for regex, template in _BODY_INVOICE_SOURCES:
        m = regex.search(body_text)
        if not m:
            continue
        value = m.group(1).strip()
        if value:
            return template.format(value) if template else value
    return _row_field(table_row, "doc") or _short_body_invoice_number(body_text)


def _short_body_invoice_number(body_text: str) -> "str | None":
    """Primeiro nº de nota de 1-2 digitos que NAO seja a serie ("Serie da Nota Fiscal: 1")."""
    for m in _BODY_INVOICE_SHORT_RE.finditer(body_text):
        prefix = body_text[max(0, m.start() - _BODY_SERIES_LOOKBEHIND):m.start()]
        if not _BODY_SERIES_PREFIX_RE.search(prefix):
            return m.group(1)
    return None


def _first_body_date(regex: "re.Pattern", body_text: str) -> "str | None":
    """Primeira data dd/mm/aa(aa) casada por `regex` no corpo, convertida para ISO."""
    m = regex.search(body_text)
    return _br_date_to_iso(m.group(1)) if m else None


def _explicit_body_due_date(body_text: str, table_row: "dict | None") -> "str | None":
    """Vencimento DECLARADO no corpo: rotulo 'Vencimento' -> 'DATA PARA PAGAMENTO' -> linha
    da tabela de faturas. None quando o corpo nao declara data nenhuma.

    Fonte UNICA da lista de fontes explicitas: `_resolve_body_dates` a usa para o valor e
    `extract_from_email_body` para saber se o vencimento gravado e PRESUMIDO (marca
    DUE_DATE_PRESUMED_NOTE). Duas copias da lista divergiriam — e uma fonte nova entraria na
    data sem retirar a marca, deixando um lembrete sobrescrever vencimento lido do e-mail."""
    return (_first_body_date(_BODY_DUE_RE, body_text)
            or _first_body_date(_BODY_PAYDATE_RE, body_text)
            or _row_field(table_row, "due_date"))


def _resolve_body_dates(body_text: str, table_row: "dict | None",
                        received_at: str) -> "tuple[str | None, str]":
    """(emissao, vencimento) do corpo.

    Emissao: rotulo 'Emissao DD/MM/AA' -> linha da tabela -> data de envio do e-mail.
    Vencimento: rotulo 'Vencimento' -> 'DATA PARA PAGAMENTO' (nota interna) -> linha da
    tabela -> emissao -> hoje. A linha da tabela vem ANTES do fallback pela emissao, que
    gravava vencimento ERRADO quando o rotulo esta so no cabecalho (conta 693: 25/07, a
    data do e-mail, no lugar de 01/08) — e ainda fazia a marcacao de vencido / baixa
    automatica agir sobre a data errada."""
    issue_date = (_first_body_date(_BODY_ISSUE_RE, body_text)
                  or _row_field(table_row, "issue_date")
                  or ((received_at or "")[:10] or None))
    due_date = (_explicit_body_due_date(body_text, table_row)
                or issue_date
                # Regra de negocio: sem nenhuma data, usa a data da extracao (hoje).
                or datetime.now().strftime("%Y-%m-%d"))
    return issue_date, due_date


def _resolve_body_doc_and_payment(body_text: str, subject: "str | None",
                                  supplier_name: "str | None", barcode: "str | None",
                                  has_pix: bool) -> "tuple[str, str]":
    """(document_type, payment_method) do corpo, na ordem de precedencia:

    concessionaria (agua/luz/telefone-internet, PRECEDENCIA MAXIMA — a frase no assunto/
    corpo define o tipo mesmo parecendo fatura/boleto/PIX) -> guia tributaria pelo
    acronimo do assunto -> honorarios (vence PIX) -> PIX -> keyword do corpo. Depois:
    BOLETO por codigo de barras valido vence TODOS os ramos acima (paga-se como boleto);
    a forma DECLARADA no corpo preenche o que sobrou em 'outro'; e transporte/cartorio/
    seguradora re-rotulam o tipo (mesmas regras do caminho de PDF)."""
    utility = (_classify_utility_doc_type(subject, body_text)
               or _classify_utility_by_supplier(supplier_name))
    tax_subject = _classify_tax_doc_type_from_subject(subject)
    classified = _classify_body_doc_type(body_text)
    if utility:
        document_type, payment_method = utility, ("pix" if has_pix else "outro")
    elif tax_subject:
        document_type, payment_method = tax_subject, ("pix" if has_pix else "outro")
    elif classified == "honorários":
        document_type, payment_method = "honorários", "pix"
    else:
        # PIX e FORMA DE PAGAMENTO, nao tipo de documento: o tipo fica o classificado
        # ('outro' quando nada casou) e o PIX detectado reflete so no payment_method.
        document_type = classified
        payment_method = "pix" if has_pix else "outro"

    # Chave NF-e/CT-e (44 sem moeda '9') nao casa -> segue pix.
    if barcode and _is_boleto_barcode(barcode):
        payment_method = "boleto"
        if (document_type or "outro").lower() in ("pix", "outro", ""):
            document_type = "boleto"

    # Caso de origem: id 442 "PAGAMENTO EM DINHEIRO" gravava 'outro' -> agora 'dinheiro'.
    if payment_method == "outro":
        payment_method = _classify_body_payment_method(body_text, subject) or "outro"

    document_type = _apply_transport_boleto_doc_type(
        document_type, subject, supplier_name, barcode)
    document_type = _apply_cartorio_doc_type(document_type, subject, supplier_name)
    document_type = _apply_seguro_doc_type(document_type, subject)
    return document_type, payment_method


def _text_above_forward_chain(body_text: "str | None") -> str:
    """Texto ESCRITO pelo remetente: o que vem antes do primeiro 'De:'/'From:' da cadeia."""
    first_link = _FORWARDED_FROM_LINE_RE.search(body_text or "")
    return (body_text or "")[:first_link.start()] if first_link else (body_text or "")


def _internal_request_representative(body_text: str, sender_email: "str | None") -> "str | None":
    """Nome do rotulo 'REPRESENTANTE:' de um PEDIDO DE PAGAMENTO interno, sem o parentese final
    ("PRPP Comercial e Servs Ltda (PAULO PAZ)", conta 2227). 🔴 Fica fora de _BODY_NAME_RE de
    proposito: em e-mail externo "Representante: Fulano" e o vendedor, nunca o credor. Vale so o
    texto acima da cadeia: la embaixo o rotulo e de terceiro e criaria fornecedor pelo auto-insert."""
    own_text = _text_above_forward_chain(body_text)
    if not (_is_internal_sender(sender_email) and _BODY_PAYMENT_REQUEST_RE.search(own_text)):
        return None
    match = _REQUEST_REPRESENTATIVE_RE.search(own_text)
    if not match:
        return None
    name = _TRAILING_PARENTHETICAL_RE.sub("", match.group(1)).strip()
    return None if not name or _is_non_supplier_term(name) else name


def extract_from_email_body(body_text: str, received_at: str, message_id: str,
                            sender_email: str | None = None,
                            subject: str | None = None) -> dict | None:
    """Monta um payload de financial_account_control a partir do corpo do e-mail.

    Retorna None (sem log de erro) quando nenhum sinal financeiro e encontrado
    (sem valor R$ nem numero de documento). O chamador deve ignorar silenciosamente.

    Regras de extracao:
      - amount      : valor rotulado 'Total'/'Valor Total' (precedencia); sem
                       rotulo, soma as parcelas; valor unico → ele mesmo (_extract_body_amount)
      - invoice_number: 'NF XXXX', 'NFe XXXX', 'nota fiscal XXXX', 'fatura N° XXXX';
                       fallback 'Fatura No: XXXX' (sem sinal º/°)
      - issue_date  : 'emissao DD/MM/AA(AA)'; fallback = data de envio do e-mail
      - due_date    : 'vencimento/vencto DD/MM/AA(AA)'; fallback = issue_date
      - supplier_name: 'Fornecedor:'/'Favorecido:'/'Nome:'/... no corpo; sem rotulo,
                       tenta sinais/assinatura, so entao sender_email — o remetente
                       ORIGINAL de um bloco encaminhado no corpo ('De:'/'From:') e
                       tentado DEPOIS, em _finalize_supplier (fallback 3, so quando o
                       assunto nao tem ancora propria), nao aqui
      - supplier_cnpj/cpf: extraidos do corpo (CNPJ por padrao; CPF so rotulado)
      - barcode     : linha digitavel / codigo de barras (boleto 47 / arrecadacao 48)
      - payment_method: 'pix' no corpo → 'pix'; boleto (barcode) → 'boleto'; senao a
                       FORMA DECLARADA no corpo/assunto (dinheiro/depósito/cheque/cartão/
                       crédito/débito/ted/transferência/duplicata — _classify_body_payment_method);
                       nada casando → 'outro'
      - document_type: 'PIX' quando PIX; senao keywords de tributo; fallback 'outro'
      - invoice_number fallback: PIX -> 'PIX_' + valor BR ('PIX_R$ 10.999,99');
        demais tipos -> '{document_type}_{ddmmyy}' quando nao encontrado

    Guarda: corpos de comprovante de pagamento ja feito / 'pix recebido' (sem
    pedido de pagamento) retornam None — nao sao conta a pagar.
    """
    if not body_text:
        return None

    # Guarda: comprovante de pagamento ja feito / "pix recebido" que NAO pede
    # pagamento — nao e conta a pagar (afasta phishing tipo "Comprovante de Pix
    # Recebido"). Skip silencioso.
    if (_BODY_RECEIPT_RE.search(body_text)
            and not _BODY_PAYMENT_REQUEST_RE.search(body_text)
            and not _forces_account(subject, sender_email, body_text)):
        return None

    supplier_name, supplier_cnpj, supplier_cpf = _resolve_body_supplier_identity(body_text)
    if not (supplier_name or supplier_cnpj or supplier_cpf):
        supplier_name = _internal_request_representative(body_text, sender_email)
    barcode = _resolve_body_barcode(body_text)
    amount  = _extract_body_amount(body_text)

    # Linha da TABELA DE FATURAS (documento + emissao + vencimento + valor juntos).
    # Fonte de PREENCHIMENTO DE LACUNA: so entra onde os regex ancorados em rotulo
    # nao acharam nada — nunca sobrescreve um valor explicitamente rotulado.
    table_row      = _extract_body_invoice_row(body_text)
    invoice_number = _resolve_body_invoice_number(body_text, table_row)
    amount         = amount or _row_field(table_row, "amount")

    # Sem sinal financeiro (valor ou numero de documento) — ignorar silenciosamente
    if not amount and not invoice_number:
        return None

    # Fornecedor sem rotulo nem identificador: tenta sinais (destinatario do pix
    # "p/ <Nome>" / assinatura "Prof. <Nome>") e o mapa por remetente
    # (ex.: correios.com.br -> "Correios"). Havendo CNPJ/CPF, deixa o nome vazio.
    #
    # REGRA (robusta — nao regredir): sem NENHUM nome confiavel, o nome fica VAZIO de
    # proposito. O e-mail do remetente (sender_email) NAO vira nome aqui — ele e passado
    # a RPC resolve_supplier_id como chave propria (busca por email/email2/email3/email4).
    # Se o e-mail JA constar em um fornecedor, casa com ele; SO quando o e-mail NAO for
    # encontrado e que o auto-insert da RPC usa o e-mail como nome (ULTIMO RECURSO). Assim
    # o e-mail nunca vira nome ANTES da busca, evitando criar fornecedor DUPLICADO quando o
    # e-mail ja pertence a um cadastrado (ex.: financeiro@... no email2 de um fornecedor).
    # E-mail de dominio interno nunca identifica nem cria fornecedor (migration 046).
    #
    # NAO tentar aqui o remetente ORIGINAL de um bloco encaminhado no corpo
    # (_supplier_from_forwarded_sender) — essa e uma fonte UNICA, centralizada em
    # _finalize_supplier (fallback 3, chamado logo em seguida por try_extract_from_body
    # para TODO payload desta funcao), que a testa SO DEPOIS de esgotar o assunto
    # ancorado em sigla (fallback 2). Duplicar a chamada aqui a executaria ANTES do
    # assunto ter a chance de vencer — regrediria casos ja corretos (ex.: id 401,
    # "MOVVI LOGISTICA LTDA" no assunto) sempre que o corpo tivesse uma linha "De:"
    # de OUTRO correspondente da cadeia (achado em code review, 2026-07-23).
    if not supplier_name and not supplier_cnpj and not supplier_cpf:
        supplier_name = _supplier_from_signals(body_text) or _supplier_from_sender(sender_email)

    has_pix = bool(_BODY_PIX_RE.search(body_text))

    issue_date, due_date = _resolve_body_dates(body_text, table_row, received_at)
    # Sem data declarada o vencimento e o FALLBACK (emissao/hoje): a marca e o que autoriza
    # um lembrete do fornecedor a corrigi-lo depois (apply_due_date_reminder).
    due_date_presumed = _explicit_body_due_date(body_text, table_row) is None
    document_type, payment_method = _resolve_body_doc_and_payment(
        body_text, subject, supplier_name, barcode, has_pix)

    # Numero de documento: valor encontrado no corpo ou sintetico (pagamento PIX +
    # tipo 'outro': 'pix_' + valor; demais: tipo+ddmmyy do vencimento/emissao).
    if not invoice_number:
        invoice_number = _synthetic_invoice_number(
            document_type, amount, due_date or issue_date, payment_method) or invoice_number

    payload = {f: None for f in FINANCIAL_FIELDS}
    payload.update({
        "document_type":     document_type,
        "extraction_source": "email_body",
        "supplier_name":     supplier_name,
        "supplier_cnpj":     supplier_cnpj,
        "supplier_cpf":      supplier_cpf,
        "amount":            amount,
        "currency":          "BRL",
        "payment_method":    payment_method,
        "barcode":           barcode,
        "due_date":          due_date,
        "issue_date":        issue_date,
        "invoice_number":    invoice_number,
        "processing_notes":  DUE_DATE_PRESUMED_NOTE if due_date_presumed else None,
        # Sempre 'pendente' — a baixa/atualizacao do status e feita pelo usuario.
        "status":            "pendente",
        "extracted_at":      datetime.now(timezone.utc).isoformat(),
    })
    for vf in FINANCIAL_VALUE_FIELDS:
        payload[vf] = 0
    payload["amount_charged"]     = amount or 0
    payload["gmail_message_id"]   = message_id
    payload["email_body_excerpt"] = body_text.strip()
    if received_at:
        payload[RECEIVED_AT_KEY] = received_at
    return payload


# ---------------------------------------------------------------------------
# Download de anexos PDF
# ---------------------------------------------------------------------------
def _is_within_inbox(dest_path: Path) -> bool:
    """True se dest_path resolvido fica DENTRO de PDF_INBOX — invariante explícito contra
    path traversal (safe_filename já remove `..`/separadores; isto é defesa em profundidade)."""
    try:
        inbox = PDF_INBOX.resolve()
        resolved = dest_path.resolve()
        return resolved == inbox or inbox in resolved.parents
    except OSError:
        return False


# Anexos de IMAGEM (foto/scan de recibo, comprovante, "Valor do porte" dos Correios)
# também são lidos — via Claude Vision no extract_pdf. Mapeia extensão→media_type.
_IMAGE_ATTACHMENT_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
_IMAGE_ATTACHMENT_CTS  = {"image/jpeg", "image/png", "image/gif", "image/webp"}
# Tamanho mínimo (bytes) para uma imagem INLINE ser considerada um documento e não
# um logo/assinatura/ícone embutido. Recibos/comprovantes colados no corpo passam
# bem disso (centenas de KB); logos típicos ficam abaixo. Named constant — sem magia.
_IMAGE_INLINE_MIN_BYTES = 50_000


# Anexos .docx (Word moderno): ZIP+XML, lidos por `docx_content` no extract_pdf. Caso de origem —
# e-mail 1516, boleto judicial anexado como Word e descartado em silencio por esta allowlist.
_DOCX_ATTACHMENT_EXTS = (".docx",)
_DOCX_ATTACHMENT_CTS  = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


def _attachment_image_ext(content_type: str, filename_lower: str) -> str:
    """Extensão de imagem a usar no arquivo salvo (do nome do anexo ou do MIME)."""
    for ext in _IMAGE_ATTACHMENT_EXTS:
        if filename_lower.endswith(ext):
            return ext
    return {"image/jpeg": ".jpg", "image/png": ".png",
            "image/gif": ".gif", "image/webp": ".webp"}.get(content_type, ".img")


def attachment_kind(content_type: str, filename_lower: str,
                    content_disposition: str) -> "str | None":
    """'pdf' | 'image' | 'docx' | None — REGRA ÚNICA de seleção de anexo-documento.

    Fonte única de `save_attachments`, do `_document_parts` da varredura histórica e do
    `_describe_candidates` do reprocess_message. As três eram cópias que só podiam concordar por
    disciplina — e a guarda cross-layer de `test_varredura_historica` existe justamente porque
    divergir ali significa subir ao bucket o que o pipeline nunca consideraria documento, ou
    perder o documento que a varredura existe para recuperar.

    Por que cada família tem um critério diferente:
      - PDF   — MIME, extensão OU nome com "pdf" em anexo explícito (o mais permissivo: quase todo
                PDF que chega aqui é cobrança).
      - IMAGE — exige `attachment` no Content-Disposition, senão logo/assinatura inline entrariam.
      - DOCX  — NÃO exige `attachment`: Outlook e webmails mandam .docx como
                `application/octet-stream`, às vezes sem disposition. E .docx nunca é inline — a
                razão de a regra de imagem exigir disposition simplesmente não existe aqui.
    """
    cd = (content_disposition or "").lower()
    ct = (content_type or "").lower()
    fl = (filename_lower or "").lower()
    # DOCX vem ANTES do PDF de propósito: `is_pdf` casa "pdf" em qualquer lugar do nome, então
    # um anexo chamado `boleto_pdf.docx` seria salvo com extensão .pdf e quebraria no pdfplumber.
    if fl.endswith(_DOCX_ATTACHMENT_EXTS) or ct in _DOCX_ATTACHMENT_CTS:
        return "docx"
    if ct == "application/pdf" or fl.endswith(".pdf") or ("attachment" in cd and "pdf" in fl):
        return "pdf"
    if "attachment" in cd and (ct in _IMAGE_ATTACHMENT_CTS
                               or fl.endswith(_IMAGE_ATTACHMENT_EXTS)):
        return "image"
    return None


def attachment_ext(kind: str, content_type: str, filename_lower: str) -> str:
    """Extensão IMPOSTA pelo pipeline ao arquivo salvo — nunca copiada do nome do anexo."""
    if kind == "pdf":
        return ".pdf"
    if kind == "docx":
        return _DOCX_ATTACHMENT_EXTS[0]
    return _attachment_image_ext(content_type, filename_lower)


def _unique_inbox_path(base_stem: str, ext: str) -> Path:
    """Caminho único em PDF_INBOX para base_stem+ext, somando sufixo _N se já existir."""
    dest = PDF_INBOX / f"{base_stem}{ext}"
    counter = 1
    while dest.exists():
        dest = PDF_INBOX / f"{base_stem}_{counter}{ext}"
        counter += 1
    return dest


def save_attachments(msg, sender_email: str, subject: str,
                     received_at: str) -> list:
    saved = []
    date_tag    = received_at[:10].replace("-", "")
    sender_tag  = safe_filename(sender_email.split("@")[0], 20)
    subject_tag = safe_filename(subject, 30)

    for part in msg.walk():
        cd    = str(part.get("Content-Disposition", ""))
        ct    = part.get_content_type()
        fname = decode_str(part.get_filename() or "")
        fl    = fname.lower()
        kind  = attachment_kind(ct, fl, cd)
        if kind is None:
            # 🔴 O DESCARTE PRECISA DEIXAR RASTRO. Este `continue` era MUDO, e foi assim que o
            # boleto .docx do e-mail 1516 sumiu: o anexo era jogado fora sem log, o e-mail virava
            # "sem anexo" e terminava em 'falha' culpando o corpo. O banco não registra anexo
            # rejeitado (`attachment_names` fica NULL), então esta linha é a ÚNICA fonte possível
            # de "que formatos estamos perdendo" — vale para .doc/.odt/.xlsx/.msg, que seguem
            # fora do escopo. Só loga anexo NOMEADO: parte sem filename é corpo/multipart.
            if fname:
                log.info(f"    Anexo ignorado (tipo não suportado): {fname} | {ct}")
            continue

        ext       = attachment_ext(kind, ct, fl)
        orig      = safe_filename(Path(fname).stem, 20) if fname else "anexo"
        dest_path = _unique_inbox_path(f"{sender_tag}_{subject_tag}_{date_tag}_{orig}", ext)

        payload = part.get_payload(decode=True)
        if payload:
            if not _is_within_inbox(dest_path):
                log.warning(f"    Anexo ignorado (caminho fora de PDF_INBOX): {dest_path.name}")
                continue
            dest_path.write_bytes(payload)
            saved.append(dest_path)
            log.info(f"    Anexo salvo: {dest_path.name}")
    return saved


def save_inline_images(msg, sender_email: str, subject: str, received_at: str) -> list:
    """Fallback: salva a MAIOR imagem INLINE (>= _IMAGE_INLINE_MIN_BYTES) do corpo
    para leitura via Claude Vision. Usado SÓ quando não houve anexo (PDF/imagem) nem
    PDF por link — imagem inline (Content-ID, sem 'attachment') costuma ser o próprio
    documento colado no corpo (recibo/comprovante). Pega só a MAIOR (o documento é a
    imagem mais proeminente) para evitar logos/2ª imagem e limitar chamadas ao Vision;
    loga quantas imagens inline menores foram ignoradas.
    """
    date_tag    = received_at[:10].replace("-", "")
    sender_tag  = safe_filename(sender_email.split("@")[0], 20)
    subject_tag = safe_filename(subject, 30)

    candidates = []  # (tamanho, payload, filename, content_type)
    for part in msg.walk():
        ct = part.get_content_type()
        if not ct.startswith("image/"):
            continue
        cd = str(part.get("Content-Disposition", "")).lower()
        if "attachment" in cd:
            continue  # anexo explícito já tratado por save_attachments
        payload = part.get_payload(decode=True)
        if not payload or len(payload) < _IMAGE_INLINE_MIN_BYTES:
            continue
        candidates.append((len(payload), payload, decode_str(part.get_filename() or ""), ct))

    if not candidates:
        return []
    candidates.sort(key=lambda c: c[0], reverse=True)  # maior primeiro
    size, payload, fname, ct = candidates[0]
    skipped = len(candidates) - 1

    ext       = _attachment_image_ext(ct, fname.lower())
    orig      = safe_filename(Path(fname).stem, 20) if fname else "imagem"
    dest_path = _unique_inbox_path(f"{sender_tag}_{subject_tag}_{date_tag}_{orig}", ext)
    if not _is_within_inbox(dest_path):
        log.warning(f"    Imagem inline ignorada (caminho fora de PDF_INBOX): {dest_path.name}")
        return []
    dest_path.write_bytes(payload)
    extra = f" — {skipped} imagem(ns) inline menor(es) ignorada(s)" if skipped else ""
    log.info(f"    Imagem inline salva (maior, {size} bytes): {dest_path.name}{extra}")
    return [dest_path]


# ---------------------------------------------------------------------------
# Download de PDFs a partir de links no corpo do e-mail
# ---------------------------------------------------------------------------
# Texto âncora que sugere um documento de cobrança
_LINK_TEXT_RE = re.compile(
    r"boleto|fatura|segunda\s*via|download|baixar|pagar|pagamento|"
    r"clique\s*aqui|acesse|emitir|emiss[aã]o|vencimento|cobran[cç]a|slip",
    re.IGNORECASE,
)
# Segmento de URL que sugere boleto/PDF. Inclui 'protocolo' para reconhecer
# portais de fatura via link (ex.: BRASPRESS /protocoloweb?protocolo=...), em que
# a URL nao traz 'boleto'/'fatura' no caminho.
_LINK_URL_RE = re.compile(
    r"boleto|fatura|invoice|bill|download|pdf|pagamento|documento|cobranca|protocolo",
    re.IGNORECASE,
)
# Portal BRASPRESS: o link do e-mail (/protocoloweb?protocolo=CHAVE) abre uma pagina
# cujo botao "Download" chama faturaPDF(chave), que baixa de
# /fatura/download?protocolo=CHAVE&protocoloWeb=true (exige cookie de sessao).
_BRASPRESS_PROTO_RE = re.compile(r"protocolo=([0-9A-Za-z]+)", re.IGNORECASE)

def _braspress_download_url(page_url: str) -> "str | None":
    """Se page_url for um link de fatura por protocolo BRASPRESS, retorna a URL
    direta de download do PDF; caso contrario None. Funcao pura (testavel)."""
    low = page_url.lower()
    if "braspress" not in low or "protocolo" not in low:
        return None
    m = _BRASPRESS_PROTO_RE.search(page_url)
    if not m:
        return None
    return ("https://www.braspress.com.br/fatura/download"
            f"?protocolo={m.group(1)}&protocoloWeb=true")


# Plataforma Efi (ex-Gerencianet) — boleto de assinatura ("Bolix"). O e-mail NUNCA traz o PDF:
# traz o link de uma PAGINA HTML, em duas formas reais (e-mails 1085/2422 e 1190/1299):
#   visualizacao.gerencianet.com.br/emissao/<conta>_<n>_<chave>/<XXXX>-<conta>-<m>-<chave>
#   download.sejaefi.com.br/v1/<conta>_<n>_<chave>/<conta>-<m>-<chave>
# Nenhuma das paginas tem <a href> para o PDF — o botao "Download PDF" monta a URL em JS
# (funcao pdf() da pagina): pega o trecho apos "emissao/"/"exibir/cobranca/", troca o 1o
# "/XXXX-" por "/" e remove um prefixo de 2 caracteres ("v1/"), e baixa
# https://download.sejaefi.com.br/<id>.pdf. Sem este handler o link era ignorado (ancora
# "Acessar Bolix", URL sem .pdf) ou dava HTML sem PDF, e a conta caia no fallback do CORPO:
# sem codigo de barras, sem anexo e com o fornecedor-lixo "Nome" (contas 766 e 1685).
# 🔴 O host e a forma do id sao conferidos (allowlist) — a URL derivada so aponta para o host
# de download da propria plataforma, e o conteudo ainda passa pelo guard SSRF e pelo %PDF.
_EFI_VIEW_HOSTS = frozenset({"visualizacao.gerencianet.com.br", "visualizacao.sejaefi.com.br"})
_EFI_DOWNLOAD_HOST = "download.sejaefi.com.br"
# Site INSTITUCIONAL da plataforma — o rodape do e-mail linka "Clique aqui e abra a sua
# conta" para ele, e a ancora casa _LINK_TEXT_RE. Nunca e boleto: o laco de download baixa
# TODOS os candidatos, e um PDF de marketing/tarifas achado ali viraria conta espuria.
_EFI_INSTITUTIONAL_HOSTS = frozenset({"sejaefi.com.br", "www.sejaefi.com.br",
                                      "gerencianet.com.br", "www.gerencianet.com.br"})
_EFI_VIEW_PATH_RE = re.compile(r"/(?:emissao|exibir/cobranca)/(.+)$")
_EFI_ID_RE = re.compile(r"[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-]+)+")


def _efi_pdf_url(page_url: "str | None") -> "str | None":
    """URL direta do PDF de um link de boleto Efi/Gerencianet; None se nao for um.

    Espelha a funcao pdf() da pagina da plataforma (ver bloco acima). Funcao pura: nao
    acessa rede. Devolve None para URL malformada, host fora da allowlist, link que ja e
    o .pdf (o download direto cuida dele) e id que nao tenha a forma esperada."""
    try:
        parts = urllib.parse.urlsplit((page_url or "").strip())
        port = parts.port  # porta malformada levanta ValueError
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")
    # A plataforma so publica nas portas padrao; outra porta nao e link dela.
    if (parts.scheme not in ("http", "https") or port not in (None, 80, 443)
            or path.lower().endswith(".pdf")):
        return None
    if host in _EFI_VIEW_HOSTS:
        m = _EFI_VIEW_PATH_RE.search(path)
        raw_id = m.group(1) if m else ""
    elif host == _EFI_DOWNLOAD_HOST:
        raw_id = path.lstrip("/")
    else:
        return None
    urlid = re.sub(r"/\w{4}-", "/", raw_id, count=1, flags=re.ASCII)
    urlid = re.sub(r"^\w{2}/", "", urlid, count=1, flags=re.ASCII)
    if not _EFI_ID_RE.fullmatch(urlid):
        return None
    return f"https://{_EFI_DOWNLOAD_HOST}/{urlid}.pdf"


def _is_efi_institutional_url(url: "str | None") -> bool:
    """True para link do site institucional da Efi/Gerencianet (nunca e boleto)."""
    try:
        host = (urllib.parse.urlsplit((url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in _EFI_INSTITUTIONAL_HOSTS


def _is_efi_pdf_url(url: "str | None") -> bool:
    """True para a URL de PDF que `_efi_pdf_url` produz (host de download + .pdf)."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    return ((parts.hostname or "").lower() == _EFI_DOWNLOAD_HOST
            and parts.path.lower().endswith(".pdf"))


def _warn_efi_pdf_missing(url: str) -> None:
    """WARNING, nao info: a derivacao espelha o JS da plataforma, e falhar e o sinal de que
    ele mudou (ou o boleto foi retirado) — sem o aviso, o e-mail voltaria a cair no corpo
    em silencio, que e exatamente o defeito que o handler existe para fechar."""
    log.warning("    PDF Efí/Gerencianet derivado não retornou PDF — o formato do link "
                f"pode ter mudado ou o boleto foi retirado: {url[:90]}")

# Wrappers de redirecionamento/rastreamento de cliques usados em phishing — a
# Locaweb marca mensagens com esses links como "potencialmente suspeitas".
# Nao seguir (poderiam baixar malware no lugar do boleto). Ex.: redirect do Bing
# (bing.com/ck/a?...&u=a1<base64 do destino>), SafeLinks, Proofpoint URL Defense.
_SUSPICIOUS_LINK_RE = re.compile(
    r"(?i)("
    r"bing\.com/ck/|"                    # Bing click redirect
    r"/ck/a\?|"                          # padrao /ck/a? de redirect ofuscado
    r"safelinks\.protection\.outlook|"   # Microsoft SafeLinks
    r"urldefense\.(?:com|proofpoint)|"   # Proofpoint URL Defense
    r"[?&]u=a1aHR0c"                     # destino em base64 ('aHR0c' = 'http')
    r")"
)

def _is_suspicious_link(url: str) -> bool:
    """True se a URL for um redirect/rastreador ofuscado que a Locaweb classifica
    como suspeito — esses links nao sao seguidos para download. Funcao pura."""
    return bool(_SUSPICIOUS_LINK_RE.search(url or ""))

# Aviso da Locaweb para link suspeito ("Tem certeza que deseja acessar este link?"
# / "identificada como potencialmente suspeita"). NOTA: normalmente esse aviso e um
# modal do webmail exibido APOS o clique — nao costuma estar no corpo bruto (IMAP).
# A defesa primaria e o padrao da URL (_is_suspicious_link); esta verificacao de
# corpo e uma rede secundaria (ex.: aviso citado/encaminhado dentro do corpo).
_SUSPICIOUS_BODY_RE = re.compile(
    r"(?i)tem\s+certeza\s+que\s+deseja\s+acessar\s+este\s+link"
    r"|identificada\s+como\s+potencialmente\s+suspeita"
)

def _body_has_suspicious_warning(text: str, html: str) -> bool:
    """True se o corpo trouxer o aviso de link suspeito da Locaweb. Funcao pura."""
    return bool(_SUSPICIOUS_BODY_RE.search((text or "") + " " + (html or "")))

_LINK_HREF_RE = re.compile(
    r'<a[^>]+href=["\']([^"\']{10,})["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_LINK_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>]{15,}")

# SSW (sistema de transportadoras — sswsistemas.com.br). O e-mail "Sua fatura Nº... está
# disponível" traz VÁRIOS links ssw.inf.br/cgi-local/ssw1188?id=<hex>, e o 1º BYTE do `id`
# (hex→ASCII) indica o tipo do documento: 'F' = Fatura (traz o BOLETO no rodapé) · 'D'/'E'/'X'
# = DACTE/CT-e (documento FISCAL, sem boleto). A âncora da fatura é genérica ("AQUI"/número) e
# não casa as heurísticas de boleto/fatura/download; já a do DACTE é "Download do arquivo"
# (casa 'download'). Sem tratamento, extract_pdf_links baixava o DACTE (sem linha digitável) e a
# conta caía em 'ignorado' (regra CT-e/transporte sem boleto). Preferimos a FATURA e descartamos
# os DACTE. Ver "Boleto por link (sem anexo)" no CLAUDE.md.
_SSW_LINK_RE = re.compile(r"ssw\.inf\.br/cgi-local/ssw1188\?id=([0-9a-fA-F]{2,})", re.IGNORECASE)


def _ssw_doc_kind(url: str) -> "str | None":
    """Classifica um link SSW ssw1188?id=<hex> pelo 1º byte decodificado do id:
    'fatura' (id começa com 'F' — traz o boleto), 'dacte' ('D'/'E'/'X' — CT-e/DACTE fiscal,
    sem boleto). None se não for link SSW ou o tipo for desconhecido (deixa a heurística
    normal decidir). Função pura."""
    m = _SSW_LINK_RE.search(url or "")
    if not m:
        return None
    try:
        first = bytes.fromhex(m.group(1)[:2]).decode("ascii", "ignore").upper()
    except ValueError:
        return None
    if first == "F":
        return "fatura"
    if first in ("D", "E", "X"):
        return "dacte"
    return None


def _is_ssw_sender(sender_email: "str | None") -> bool:
    """True para o remetente do sistema de faturas SSW (transportadoras)."""
    return "sswsistemas.com.br" in (sender_email or "").lower()


# Nome do CEDENTE na intro da fatura SSW: "...serviços de transporte realizados por <NOME>."
_SSW_CEDENTE_NAME_RE = re.compile(r"realizad[oa]s?\s+por\s+([^.\r\n]+)", re.IGNORECASE)


def _ssw_cedente_from_body(sender_email: "str | None", body_text: "str | None",
                           own_cnpj: "str | None") -> "tuple[str | None, str | None]":
    """CEDENTE (transportadora que EMITE a fatura e RECEBE o pagamento) de uma fatura
    SSW de transporte, extraído do CORPO do e-mail — sinal DETERMINISTICO que blinda
    contra o erro do extrator de pegar o EMITENTE do CT-e agregado (a transportadora
    SUBCONTRATADA) como fornecedor.

    O corpo da fatura SSW nomeia o cedente em dois pontos estáveis: a intro
    ("...realizados por <NOME>.") e o rodapé ("Atenciosamente / <NOME> LTDA /
    CNPJ: XX.XXX.XXX/XXXX-XX"). O CNPJ do cedente é o CNPJ mascarado do corpo que NÃO
    é o da própria empresa pagadora (OTIMOTEX); com mais de um, prefere o ÚLTIMO (rodapé).

    Retorna (name, cnpj_14_digitos) — cada um pode ser None. Função pura; só dispara para
    remetente SSW. Degrada com segurança para (None, None) quando o corpo não casa."""
    if not _is_ssw_sender(sender_email) or not body_text:
        return (None, None)
    own = re.sub(r"\D", "", str(own_cnpj or "")) or None
    cnpj = None
    for m in _BODY_CNPJ_RE.finditer(body_text):
        digits = re.sub(r"\D", "", m.group(0))
        if len(digits) == 14 and digits != own:
            cnpj = digits  # mantém o último não-próprio (rodapé do cedente)
    name_m = _SSW_CEDENTE_NAME_RE.search(body_text)
    name = name_m.group(1).strip() if name_m else None
    if not cnpj and not name:
        return (None, None)
    return (name or None, cnpj)


# Distancia MAXIMA (em caracteres) entre o NOME rotulado e o identificador (CNPJ/CPF)
# no corpo. O corpo costuma citar VARIOS CNPJs — o do pagador (bloco do destinatario),
# o da plataforma no rodape, o de um terceiro mencionado — e so vale o que esta JUNTO
# do nome rotulado. Mesmo padrao da janela usada em parse_supplier_contacts para nao
# adotar uma chave PIX distante do rotulo "pix".
_BODY_SUPPLIER_ID_WINDOW = 200


def _payload_has_strong_supplier_id(payload: dict) -> bool:
    """O documento anexado trouxe CNPJ ou CPF do fornecedor? Nome NAO conta.

    Nome sozinho e o que o Vision/LLM erra: ele copia qualquer razao social impressa
    no documento (transportadora, cliente, sacado). CNPJ/CPF sao identificadores
    FORTES — quando presentes, o anexo manda e nenhum override do corpo se aplica."""
    return any(str(payload.get(k) or "").strip()
               for k in ("supplier_cnpj", "supplier_cpf"))


def _body_supplier_identity(body_text: "str | None",
                            own_cnpj: "str | None") -> "tuple[str | None, str | None, str | None]":
    """Fornecedor ROTULADO no corpo do e-mail **com identificador forte junto**.

    Serve para blindar o caminho do ANEXO: quando o documento anexado nao traz CNPJ/CPF,
    o nome que o Vision/LLM leu dele e apenas "alguma razao social impressa na pagina" —
    e num PEDIDO isso costuma ser a TRANSPORTADORA, nao quem recebe o pagamento. Caso de
    origem (conta 822, "Pagamento Bordados"): o anexo era a foto de um pedido e o Vision
    gravou "TRANSFER EXPRESS", enquanto o CORPO nomeava o fornecedor de forma explicita
    ("Razao Social: I S da Silva Camisetas e Malharia" + "CNPJ: 44.427.588/0001-30").
    Como a regra geral e "o anexo vence o corpo", o corpo nem era consultado e a conta
    nasceu sob um fornecedor errado, recem-criado e sem CNPJ.

    Retorna (nome, cnpj_14, cpf_11) — ou (None, None, None) quando nao ha um par
    confiavel. GUARDAS (cada uma existe por um caso real do banco):

    1. EXIGE nome ROTULADO **e** CNPJ/CPF. So o CNPJ nao basta: nos boletos que o
       despachante repassa (contas 423-428, "Dr. Ricardo") o corpo traz o CNPJ do
       CLIENTE solto, sem rotulo de fornecedor — disparar ali trocaria o fornecedor
       correto pelo de um terceiro. Medido: das 8 contas historicas de anexo com
       fornecedor sem CNPJ e CNPJ no corpo, o par rotulado so existe na 822.
    2. O identificador tem de estar DENTRO da janela a partir do nome
       (_BODY_SUPPLIER_ID_WINDOW) — CNPJ do rodape/pagador nao pertence ao rotulo.
    3. Descarta o CNPJ da PROPRIA empresa pagadora pela RAIZ de 8 digitos (bloco do
       destinatario; filiais do grupo compartilham a raiz — mesma regra de
       _finalize_supplier).
    4. Descarta nome que seja um TIPO de documento/pagamento (_is_non_supplier_term).

    Funcao PURA. Reusa _resolve_body_supplier_identity (a extracao canonica do corpo)
    para nao criar uma segunda fonte de verdade do que e "fornecedor rotulado"."""
    if not body_text:
        return (None, None, None)

    label_match = (_BODY_NAME_RE.search(body_text)
                   or _BODY_ISSUER_RE.search(body_text))
    if not label_match:
        return (None, None, None)          # guarda 1: sem rotulo, nao ha par confiavel
    name = label_match.group(1).strip()
    if not name or _is_non_supplier_term(name):
        return (None, None, None)          # guarda 4

    # guarda 2: so o identificador que esta JUNTO do nome rotulado.
    window = body_text[label_match.end():label_match.end() + _BODY_SUPPLIER_ID_WINDOW]
    _, cnpj, cpf = _resolve_body_supplier_identity(window, labeled_name=name)

    # guarda 3: o CNPJ do proprio pagador nunca e o fornecedor.
    own = re.sub(r"\D", "", str(own_cnpj or ""))
    if cnpj and len(own) >= 8 and cnpj[:8] == own[:8]:
        cnpj = None

    if not cnpj and not cpf:
        return (None, None, None)          # guarda 1 (a outra metade do par)
    return (name, cnpj, cpf)


_MAX_PDF_LINK_BYTES = 50 * 1024 * 1024  # 50 MB
_LINK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def extract_pdf_links(text: str, html: str) -> list[str]:
    """Extrai URLs candidatas a PDF do texto simples e HTML do e-mail.

    Inclui links HTML cujo texto-âncora ou caminho da URL sugira boleto/fatura.
    Limita a 10 candidatas por e-mail para evitar downloads em massa.
    """
    # Aviso de link suspeito da Locaweb no corpo → não seguir nenhum link.
    if _body_has_suspicious_warning(text, html):
        log.info("    Aviso de link suspeito (Locaweb) no corpo — links ignorados")
        return []

    candidates, seen = [], set()
    # Links de PRIORIDADE (trazem o boleto com certeza): fatura SSW (id=F) e o PDF derivado
    # de um link Efi/Gerencianet.
    priority_links: list[str] = []

    def _add(url: str, *, front: bool = False):
        # Desescapa entidades HTML (&amp; → &) — links de boleto vêm escapados no
        # HTML e quebrariam os parâmetros (ex.: SIEG/Vindi ?b=…&m=…&t=…).
        u = html_unescape(url.strip()).rstrip(".,;)>\"'")
        # Ignora links que a Locaweb entende como suspeitos (redirect/ofuscados).
        if u and u not in seen and u.startswith("http") and not _is_suspicious_link(u):
            seen.add(u)
            (priority_links if front else candidates).append(u)

    def _add_efi(url: str) -> bool:
        # Efi/Gerencianet: a pagina do link nao tem o PDF — entra a URL DERIVADA dele; o
        # site institucional e CONSUMIDO sem entrar. True = link ja tratado aqui.
        u = html_unescape(url.strip())
        if _is_efi_institutional_url(u):
            return True
        efi_pdf = _efi_pdf_url(u)
        if efi_pdf:
            _add(efi_pdf, front=True)
        return efi_pdf is not None

    for m in _LINK_HREF_RE.finditer(html or ""):
        url         = m.group(1).strip()
        anchor_text = _HTML_TAG_RE.sub("", m.group(2)).strip()
        if not url.startswith("http"):
            continue
        if _add_efi(url):
            continue
        # SSW: o link de FATURA (id=F) traz o boleto; o de DACTE (id=D/E/X) é fiscal, sem
        # boleto. Preferimos a fatura (prioridade máxima) e DESCARTAMOS os DACTE — senão o
        # pipeline baixava o DACTE e a conta caía em 'ignorado' (regra CT-e/transporte).
        ssw_kind = _ssw_doc_kind(url)
        if ssw_kind == "fatura":
            _add(url, front=True)
            continue
        if ssw_kind == "dacte":
            continue
        url_path = url.lower().split("?")[0]
        if (_LINK_TEXT_RE.search(anchor_text)
                or url_path.endswith(".pdf")
                or _LINK_URL_RE.search(url)):
            _add(url)

    for url in _LINK_IN_TEXT_RE.findall(text or ""):
        if _add_efi(url):
            continue
        if _ssw_doc_kind(url) == "dacte":
            continue  # nunca seguir o DACTE do SSW pelo texto puro
        if _ssw_doc_kind(url) == "fatura":
            _add(url, front=True)
            continue
        url_path = url.lower().split("?")[0]
        if url_path.endswith(".pdf") or _LINK_URL_RE.search(url):
            _add(url)

    # Links de prioridade primeiro (trazem o boleto), depois as demais candidatas.
    return (priority_links + candidates)[:10]


# ── Guarda anti-SSRF do download por link ───────────────────────────────────
# Conteúdo de remetente DESCONHECIDO controla a URL; sem guarda, o servidor pode ser
# forçado a requisitar alvos internos (metadata cloud 169.254.169.254, localhost, LAN).
# Bloqueamos scheme != http(s) e host que resolve para IP interno — no URL inicial E a
# cada redirect (_SafeRedirectHandler), com o IP validado FIXADO no socket (_Pinned*).
#
# PORTA: NAO ha allowlist de porta. Havia {80,443}, mas ela barrava um caminho legitimo:
# o boleto de seguradora (SEGUROS SURA) chega por link que redireciona para
# `http://mdi.li:7000/api/item/<id>` — host PUBLICO servindo o PDF numa porta alta. O
# redirect era recusado ("destino nao permitido") e o e-mail caia em 'falha'. A protecao
# REAL contra SSRF e o teste de IP interno (_host_is_safe): uma vez provado que o destino
# e um IP EXTERNO, a porta nao muda o risco — nao ha servico interno a alcancar. Manter a
# allowlist so quebrava portais legitimos em porta alta. Trocar isto por uma lista de
# portas/dominios voltaria a quebrar o caso SURA quando a seguradora mudar de encurtador.
_ALLOWED_SCHEMES = ("http", "https")


def _safe_host_ips(host: str) -> "list[str]":
    """Resolve `host` e devolve os IPs SE todos forem externos; [] se a resolução falhar OU
    qualquer IP for interno (privado/loopback/link-local/reservado/multicast/unspecified).
    Base compartilhada por _host_is_safe (compat) e pelo pin de IP (anti-DNS-rebinding): o
    download conecta ao IP JÁ validado aqui, sem re-resolver o nome no socket."""
    if not host:
        return []
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return []
    ips: "list[str]" = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return []
        # S4-3: normaliza IPv6 IPv4-mapeado (ex.: ::ffff:169.254.169.254) para o IPv4
        # embutido ANTES das checagens — em runtimes < 3.13 as flags is_private/is_link_local
        # podem não delegar ao IPv4 mapeado. Defesa em profundidade (produção roda 3.14).
        # getattr: só IPv6Address tem `ipv4_mapped`; IPv4Address não → None (sem AttributeError).
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return []
        ips.append(str(ip))
    return ips


def _host_is_safe(host: str) -> bool:
    """False se o host resolve para QUALQUER IP interno — barra SSRF para metadata cloud e
    rede interna. Wrapper de _safe_host_ips (mantido para compat de chamadas/testes)."""
    return bool(_safe_host_ips(host))


def _pin_ip_for_host(host: str) -> "str | None":
    """IP EXTERNO validado para FIXAR no socket (fecha a janela de DNS rebinding entre a
    validação e o connect). None quando o host não resolve ou resolve para algum IP interno."""
    ips = _safe_host_ips(host)
    return ips[0] if ips else None


def _is_safe_download_url(url: str) -> bool:
    """Valida a URL contra SSRF: scheme http(s) e host que NÃO resolve para IP interno.
    Aplicada ao URL inicial e revalidada a cada redirect.

    QUALQUER porta é aceita em host externo (ver o comentário do bloco acima): a porta
    alta é comum em portal de boleto (ex.: mdi.li:7000, das seguradoras) e, com o destino
    já provado externo, não abre acesso a serviço interno. Segue bloqueada a porta
    MALFORMADA (`parts.port` levanta ValueError) e a porta 0 (inválida)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in _ALLOWED_SCHEMES:
            return False
        host = parts.hostname
        port = parts.port  # porta malformada levanta ValueError → bloqueada no except
    except ValueError:
        return False
    if not host:
        return False
    if port == 0:
        return False
    return _host_is_safe(host)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Revalida o destino de CADA redirect contra SSRF (impede bypass do guard via 302
    para alvo interno). O limite de saltos do urllib (max_redirections) segue ativo."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        if not _is_safe_download_url(newurl):
            raise urllib.error.HTTPError(
                newurl, code, "redirect para destino não permitido (SSRF)", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection que conecta a um IP JÁ VALIDADO e FIXADO, preservando o Host original
    no request. O socket não re-resolve o nome → fecha a janela de DNS rebinding (S4-1)."""

    def __init__(self, *args, pinned_ip: "str | None" = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):  # noqa: D102
        target = self._pinned_ip or self.host
        self.sock = self._create_connection((target, self.port), self.timeout, self.source_address)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Como _PinnedHTTPConnection, com TLS: o SNI / validação de certificado usa o HOSTNAME
    ORIGINAL (self.host), não o IP fixado — pin sem quebrar a verificação de certificado."""

    def __init__(self, *args, pinned_ip: "str | None" = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):  # noqa: D102
        target = self._pinned_ip or self.host
        self.sock = self._create_connection((target, self.port), self.timeout, self.source_address)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self._tunnel_host:
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


def _pinned_conn_factory(conn_cls, url: str):
    """Fábrica de conexão que RESOLVE + VALIDA o host uma vez e FIXA o IP externo. Levanta
    URLError se o destino resolve para IP interno (ou não resolve) — cobre também cada
    redirect, pois o salto reentra pelo handler com a nova URL."""
    host = urllib.parse.urlsplit(url).hostname
    pinned = _pin_ip_for_host(host or "")
    if pinned is None:
        raise urllib.error.URLError("destino resolve para IP interno ou não resolve (SSRF)")

    def _make(chost, **kwargs):
        return conn_cls(chost, pinned_ip=pinned, **kwargs)

    return _make


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    """Substitui o HTTPHandler default no opener: fixa o IP validado no connect (S4-1)."""

    def http_open(self, req):  # noqa: D102
        return self.do_open(_pinned_conn_factory(_PinnedHTTPConnection, req.full_url), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """Substitui o HTTPSHandler default: fixa o IP e mantém o context/SNI (verificação de
    certificado preservada) — o server_hostname continua sendo o hostname original."""

    def https_open(self, req):  # noqa: D102
        # `_check_hostname` foi REMOVIDO do HTTPSHandler no Python 3.12+ (a verificação
        # de hostname passou a ser carregada pelo `context`). Referenciá-lo direto
        # levantava AttributeError e quebrava TODO download de link HTTPS sob Python
        # 3.14 (produção) — BRASPRESS e qualquer portal por link. Passamos só `context`
        # (que preserva a validação de certificado/hostname); em Python < 3.12 o
        # atributo ainda existe e é aceito pela HTTPSConnection.
        kwargs = {"context": self._context}
        if hasattr(self, "_check_hostname"):
            kwargs["check_hostname"] = self._check_hostname
        return self.do_open(
            _pinned_conn_factory(_PinnedHTTPSConnection, req.full_url), req, **kwargs)


def _build_safe_opener(*handlers: "urllib.request.BaseHandler") -> "urllib.request.OpenerDirector":
    """Opener com: pin de IP anti-rebinding (_Pinned*Handler substituem os HTTP/HTTPS
    handlers default por serem subclasses deles) + revalidação de CADA redirect
    (_SafeRedirectHandler) + handlers extras (ex.: cookies para BRASPRESS)."""
    return urllib.request.build_opener(
        _SafeRedirectHandler(), _PinnedHTTPHandler(), _PinnedHTTPSHandler(), *handlers)


def _fetch_url(url: str, timeout: int = 30,
               opener: "urllib.request.OpenerDirector | None" = None
               ) -> "tuple[bytes, str, str] | None":
    """GET em url; retorna (conteúdo, content_type, url_final) ou None.

    Quando `opener` é informado (build_opener com HTTPCookieProcessor), a chamada
    reutiliza a mesma sessão/cookies — necessário para portais que exigem cookie
    de sessão entre a página e o download (ex.: BRASPRESS JSESSIONID). O opener deve
    incluir o _SafeRedirectHandler; o caminho sem opener usa um opener seguro próprio."""
    if not _is_safe_download_url(url):
        log.info(f"    Link bloqueado (destino não permitido / SSRF): {url[:70]}")
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _LINK_UA})
        _open = opener.open if opener is not None else _build_safe_opener().open
        with _open(req, timeout=timeout) as resp:
            return (
                resp.read(_MAX_PDF_LINK_BYTES),
                resp.headers.get("Content-Type", "").lower(),
                resp.geturl(),
            )
    except urllib.error.HTTPError as e:
        log.info(f"    HTTP {e.code}: {url[:70]}")
        return None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        # Falha de REDE esperada (host inacessivel / timeout / TLS / conexao). Silenciosa.
        # OSError cobre socket.timeout, ssl.SSLError, ConnectionError e TimeoutError.
        log.info(f"    Falha de rede ao acessar link ({type(e).__name__}): {url[:70]}")
        return None
    except Exception:
        # Erro INESPERADO = provavel BUG de codigo (ex.: incompatibilidade de versao
        # do Python que quebrou TODO download HTTPS sob 3.14 — AttributeError
        # '_check_hostname'). NAO pode se disfarcar de "link inacessivel": loga com
        # TRACEBACK (visivel no log/`/erros`) e segue sem derrubar o run inteiro.
        log.exception(f"    Erro inesperado ao acessar link (possivel bug): {url[:70]}")
        return None


# Sufixo do PDF baixado de LINK; o nome pode ganhar `_N` (disco) ou `_<hash>` (bucket).
_LINK_PDF_TAG = "_link"
_LINK_PDF_NAME_RE = re.compile(rf"{_LINK_PDF_TAG}(?:_[0-9a-f]+)*\.pdf$")


def is_link_download_name(name: "str | None") -> bool:
    """O anexo veio de um LINK do corpo? Importa porque link cujo download falhou nao consta em
    `attachment_names`: o conjunto de um e-mail assim nunca e comprovadamente completo."""
    return bool(_LINK_PDF_NAME_RE.search(name or ""))


def _save_pdf_data(data: bytes, sender_email: str, subject: str,
                   received_at: str) -> "Path | None":
    date_tag    = received_at[:10].replace("-", "")
    sender_tag  = safe_filename((sender_email or "").split("@")[0], 20)
    subject_tag = safe_filename(subject, 30)
    dest_name   = f"{sender_tag}_{subject_tag}_{date_tag}{_LINK_PDF_TAG}.pdf"
    dest_path   = PDF_INBOX / dest_name
    counter = 1
    while dest_path.exists():
        dest_path = PDF_INBOX / f"{dest_name[:-4]}_{counter}.pdf"
        counter += 1
    if not _is_within_inbox(dest_path):
        log.warning(f"    PDF de link ignorado (caminho fora de PDF_INBOX): {dest_name}")
        return None
    dest_path.write_bytes(data)
    log.info(f"    PDF via link salvo: {dest_path.name} ({len(data) // 1024} KB)")
    return dest_path


def download_pdf_from_url(url: str, sender_email: str, subject: str,
                           received_at: str) -> Path | None:
    """Baixa um PDF de uma URL, seguindo até um nível de página HTML intermediária.

    Fluxo:
      1. Faz GET na URL (segue redirects; usa sessão com cookies).
      2. Se a resposta contiver bytes PDF (%PDF), salva e retorna.
      3. Portal conhecido (BRASPRESS protocoloweb): monta a URL direta de
         download da fatura e baixa com o mesmo cookie de sessão.
      4. Se a resposta for HTML (landing page / tracking redirect),
         varre os links da página em busca de um link PDF e tenta baixá-lo.
      5. Qualquer outro conteúdo é ignorado.
    """
    # Sessão com cookies — necessária para portais que exigem JSESSIONID entre a
    # página inicial e o download (ex.: BRASPRESS). O cookiejar do http.cookiejar só
    # envia cookies a domínios correspondentes (sem vazamento cross-domain). O
    # _SafeRedirectHandler revalida cada redirect contra SSRF.
    cj = http.cookiejar.CookieJar()
    opener = _build_safe_opener(urllib.request.HTTPCookieProcessor(cj))

    efi_derived = _is_efi_pdf_url(url)
    result = _fetch_url(url, timeout=60 if efi_derived else 30, opener=opener)
    if not result:
        if efi_derived:
            _warn_efi_pdf_missing(url)
        return None
    data, content_type, final_url = result

    if final_url != url:
        log.info(f"    Redirecionou para: {final_url[:80]}")

    # Caso 1: PDF direto (checa assinatura %PDF independente do Content-Type)
    if b"%PDF" in data[:32]:
        return _save_pdf_data(data, sender_email, subject, received_at)
    if efi_derived:
        _warn_efi_pdf_missing(url)
        return None

    # Caso 2: portal BRASPRESS — a página inicial setou o JSESSIONID; agora baixa
    # a fatura pela URL direta (mesma sessão/cookies).
    bp_url = _braspress_download_url(url)
    if bp_url:
        log.info(f"    Portal BRASPRESS — baixando fatura: {bp_url[:80]}")
        inner = _fetch_url(bp_url, timeout=60, opener=opener)
        if inner and b"%PDF" in inner[0][:32]:
            return _save_pdf_data(inner[0], sender_email, subject, received_at)
        log.info("    Download BRASPRESS não retornou PDF")

    # Caso 2b: pagina de boleto Efi/Gerencianet alcancada por REDIRECT (link de rastreamento
    # no e-mail) — extract_pdf_links ja converte o link direto; aqui cobre o destino final.
    efi_url = _efi_pdf_url(final_url)
    if efi_url and efi_url != url:
        log.info(f"    Boleto Efí/Gerencianet — baixando PDF: {efi_url[:80]}")
        inner = _fetch_url(efi_url, timeout=60, opener=opener)
        if inner and b"%PDF" in inner[0][:32]:
            return _save_pdf_data(inner[0], sender_email, subject, received_at)
        _warn_efi_pdf_missing(efi_url)

    # Caso 3: página HTML intermediária — busca link PDF na página
    is_html = "text/html" in content_type or b"<html" in data[:200].lower()
    if not is_html:
        log.info(f"    Conteúdo não reconhecido (tipo: {content_type[:40]})")
        return None

    log.info("    Página HTML recebida — buscando link PDF interno")
    html_text = data.decode("utf-8", errors="replace")
    for m in _LINK_HREF_RE.finditer(html_text):
        # Desescapa &amp; etc. — ex.: SIEG linka o boleto na Vindi (?b=…&m=…&t=…),
        # cujos parâmetros quebrariam se mantidos como &amp;.
        inner_url   = html_unescape(m.group(1).strip())
        anchor_text = _HTML_TAG_RE.sub("", m.group(2)).strip()
        if not inner_url.startswith("http"):
            continue
        url_path = inner_url.lower().split("?")[0]
        if (url_path.endswith(".pdf")
                or _LINK_URL_RE.search(inner_url)
                or _LINK_TEXT_RE.search(anchor_text)):
            log.info(f"    Candidato na página: {inner_url[:70]}")
            inner = _fetch_url(inner_url, opener=opener)
            if inner and b"%PDF" in inner[0][:32]:
                return _save_pdf_data(inner[0], sender_email, subject, received_at)

    log.info("    Nenhum PDF encontrado na página HTML")
    return None


# ---------------------------------------------------------------------------
# Acionar extract_pdf (IN-PROCESS)
# ---------------------------------------------------------------------------
# A extração roda no MESMO processo do chamador — NÃO mais via subprocesso
# `python extract_pdf.py`. Motivo (busca geral 2026-06-22): o spawn de subprocesso
# partindo do processo do Flask falhava 100% com rc=0xC0000142 (STATUS_DLL_INIT_FAILED),
# o subprocesso nem inicializava (DLLs nativas de pandas/Pillow não carregavam naquele
# contexto). Chamar a função diretamente elimina a criação de processo — funciona
# idêntico no app (Flask), no CLI/terminal e no scheduler. Bônus: sem reimport de
# pdfplumber/pandas/anthropic a cada PDF, e sem o problema de encoding do pipe.
#
# Robustez mantida: falha transitória (I/O, lib nativa) repete com backoff; falha
# definitiva (PDF sem registros extraíveis) não repete. O motivo é propagado para
# gravar em email_processing_errors.
EXTRACTION_MAX_ATTEMPTS = 3
EXTRACTION_RETRY_BACKOFF = (2, 5)  # segundos de espera entre tentativas


# Comprimentos de prefixo do CNPJ do pagador aceitos como senha de boleto, do mais curto
# para o mais longo. `None` = o CNPJ COMPLETO (14 dígitos) — usado por emissores que pedem
# "o CNPJ sem pontuação". Constante nomeada: a regra é de NEGÓCIO e muda por emissor novo,
# não por refactor. Prefixo curto NUNCA abre um PDF cifrado com senha mais longa (a
# comparação do pypdf é exata), então a ordem só afeta o número de tentativas.
PDF_PASSWORD_CNPJ_LENGTHS: "tuple[int | None, ...]" = (3, 4, 5, 6, None)
# Mínimo de dígitos para a fonte valer como CNPJ — DERIVADO dos prefixos acima, nunca
# escrito à mão: prefixo novo maior sem ajustar o mínimo geraria senha truncada em silêncio.
PDF_PASSWORD_MIN_DIGITS = max(t for t in PDF_PASSWORD_CNPJ_LENGTHS if t is not None)


def _payer_cnpjs(ctrl) -> list[str]:
    """CNPJ de todas as empresas pagadoras a partir do controle Supabase, degradando para
    a pagadora principal quando o objeto não expõe a lista (controles falsos de teste e
    scripts antigos) e para vazio quando não expõe nenhuma das duas."""
    if hasattr(ctrl, "company_cnpjs"):
        return ctrl.company_cnpjs() or []
    if hasattr(ctrl, "company_cnpj"):
        um = ctrl.company_cnpj()
        return [um] if isinstance(um, str) else []
    return []


def pdf_password_candidates(cnpj: "str | list[str] | tuple[str, ...] | None") -> list[str]:
    """Senhas candidatas para boletos protegidos, derivadas do CNPJ do pagador.

    Aceita um CNPJ ou uma lista deles (as filiais pagadoras compartilham a raiz, mas o CNPJ
    COMPLETO de cada uma é distinto — e o pagador do e-mail só é resolvido depois da
    extração). Gera, por CNPJ e nesta ordem, os prefixos de `PDF_PASSWORD_CNPJ_LENGTHS` e o
    número completo; duplicatas são removidas PRESERVANDO a ordem, para não repetir a mesma
    tentativa de decrypt. Entrada inválida, vazia ou curta demais → lista vazia (o caller
    simplesmente não tenta abrir o cifrado)."""
    if isinstance(cnpj, str):
        fontes = [cnpj]
    elif isinstance(cnpj, (list, tuple)):
        fontes = [c for c in cnpj if isinstance(c, str)]
    else:
        return []

    candidatas: list[str] = []
    for fonte in fontes:
        digits = re.sub(r"\D", "", fonte)
        # Menos dígitos que o maior prefixo pedido = dado inutilizável como senha (um
        # "CNPJ" de 3 dígitos não produz "os 6 primeiros"). Fonte inteira descartada,
        # em vez de gerar senha curta que não corresponde a regra nenhuma.
        if len(digits) < PDF_PASSWORD_MIN_DIGITS:
            continue
        for tamanho in PDF_PASSWORD_CNPJ_LENGTHS:
            senha = digits if tamanho is None else digits[:tamanho]
            if senha not in candidatas:
                candidatas.append(senha)
    return candidatas


# Teto do motivo de falha levado a /erros (a coluna error_message corta em 500).
_EXTRACTION_FAILURE_DETAIL_MAX = 300


def _extraction_failure_detail(output_dir) -> str | None:
    """Motivo(s) de falha que o extract_pdf gravou no `*_errors.log` do diretório de saída.

    🔴 Lido ANTES de o diretório temporário sumir. Sem isto, o motivo real morria com o
    tempdir e `/erros` mostrava só "extração não gerou registros" — o texto é o mesmo para
    PDF ilegível, resposta truncada do modelo e documento recusado pela API, e é a diferença
    entre os três que diz o que fazer. Best-effort: falha de leitura devolve None e loga.
    """
    try:
        parts = [p.read_text(encoding="utf-8", errors="replace").strip()
                 for p in sorted(Path(output_dir).glob("*_errors.log"))]
    except OSError as e:
        log.warning(f"    não foi possível ler o motivo da falha de extração: {e}")
        return None
    detail = " || ".join(part for part in parts if part)
    return detail[:_EXTRACTION_FAILURE_DETAIL_MAX] or None


def _run_extraction_once(pdf_path: Path, pdf_passwords: list[str] | None = None) -> tuple[str | None, str | None, bool]:
    """Uma tentativa de extração IN-PROCESS. Retorna (csv_path, motivo, transitorio).

    `motivo` é o motivo da falha quando não há CSV e, quando HÁ CSV, o detalhe da falha
    PARCIAL (parte do documento não foi extraída) — None se tudo foi extraído.
    `transitorio=True` indica que vale repetir (exceção de I/O/runtime); `False` é
    falha definitiva (extração não gerou registros — repetir não muda). Usa diretório
    de saída temporário exclusivo, evitando CSV obsoleto de run anterior.
    """
    try:
        # Import lazy: só carrega pdfplumber/pandas/anthropic quando há PDF a extrair
        # (mantém o import do read_emails leve — mesmo padrão de _normalize_body_barcode).
        if str(EXTRACT_SCRIPT.parent) not in sys.path:
            sys.path.insert(0, str(EXTRACT_SCRIPT.parent))
        import extract_pdf  # noqa: E402

        with tempfile.TemporaryDirectory(dir=CSV_OUTPUT) as tmp_out:
            csv_path = extract_pdf.extract_to_csv(pdf_path, tmp_out, pdf_passwords=pdf_passwords)
            failure_detail = _extraction_failure_detail(tmp_out)
            if not csv_path or not Path(csv_path).exists():
                # Sem CSV = nenhum registro válido (PDF ilegível/sem dados). Definitivo.
                reason = "extração não gerou registros (PDF ilegível ou sem dados)"
                if failure_detail:
                    reason = f"{reason}: {failure_detail}"
                return None, reason, False
            # Move o CSV para o diretório definitivo antes que o tempdir seja removido
            final = CSV_OUTPUT / Path(csv_path).name
            Path(csv_path).replace(final)
            return str(final), failure_detail, False
    except Exception as e:
        return None, f"exceção na extração in-process: {e}", True


def run_extraction(pdf_path: Path, pdf_passwords: list[str] | None = None) -> tuple[str | None, str | None]:
    """Executa extract_pdf in-process e retorna (csv_path, motivo).

    Em sucesso: (caminho_do_csv, None) — ou (caminho_do_csv, detalhe) quando a extração foi
    PARCIAL (o CSV existe, mas parte do documento falhou). Em falha: (None, motivo). Repete
    falhas transitórias com backoff — um blip de I/O/runtime não perde o PDF. O motivo
    final é gravado em email_processing_errors (observável em /erros), em vez de
    só no console do Flask.
    """
    if not EXTRACT_SCRIPT.exists():
        msg = f"extract_pdf.py não encontrado: {EXTRACT_SCRIPT}"
        log.warning(msg)
        return None, msg

    reason = None
    for attempt in range(1, EXTRACTION_MAX_ATTEMPTS + 1):
        csv_path, reason, transient = _run_extraction_once(pdf_path, pdf_passwords)
        if csv_path:
            return csv_path, reason
        if not transient or attempt == EXTRACTION_MAX_ATTEMPTS:
            break
        wait = EXTRACTION_RETRY_BACKOFF[min(attempt - 1, len(EXTRACTION_RETRY_BACKOFF) - 1)]
        log.warning(
            f"    extração falhou (tentativa {attempt}/{EXTRACTION_MAX_ATTEMPTS}): "
            f"{reason} — repetindo em {wait}s"
        )
        time.sleep(wait)

    log.error(f"    extração falhou definitivamente: {reason}")
    return None, reason


# ---------------------------------------------------------------------------
# Guia federal com boleto de banco — RETIDA (decisao do usuario, 30/11/2026)
# ---------------------------------------------------------------------------
# Nao gera conta, nao resolve fornecedor (a RPC gravaria o e-mail do golpista no cadastro da
# Receita Federal) e nao cai no corpo do e-mail. Fica visivel em /erros e o e-mail em 'falha'.
SUSPECT_GUIDE_ERROR_TYPE = "guia_suspeita"
# Chave efemera do rec do e-mail: presente = houve retencao; o valor diz se /erros foi gravado.
_SUSPECT_GUIDE_KEY = "_suspect_guide"
SUSPECT_GUIDE_NOTE = ("Guia federal com boleto de banco — suspeita de fraude; conta não gerada. "
                      "Não pague sem conferir no PGDAS-D ou no e-CAC")
# Tipos do extrator que deixam o ASSUNTO decidir que o documento e uma guia federal. Um
# 'boleto' (ex.: honorarios) reclassificado so pelo assunto NAO e retido.
_UNDECIDED_DOC_TYPES = frozenset({"", "outro", "tributo"})


def _is_suspect_federal_guide(document_type, barcode, extracted_type=None) -> bool:
    """A guia deve ser retida? `extracted_type` e o tipo lido do PROPRIO documento (anexo):
    quando informado, ele decide, e o tipo final (`document_type`) so vale se o documento nao
    se declarou outra coisa. Sem o modulo `febraban` (deploy parcial) nada e retido, com aviso."""
    check = _febraban_fn("is_bank_slip_on_federal_guide")
    if check is None:
        return False
    if extracted_type is None:
        return check(document_type, barcode)
    own = str(extracted_type).strip().lower()
    return check(own, barcode) or (own in _UNDECIDED_DOC_TYPES and check(document_type, barcode))


# Boleto de honorarios/mensalidade no CORPO: ali nao ha tipo lido do documento, so o assunto e
# o texto, e a contabilidade cita o tributo no assunto da propria cobranca.
_FEE_SLIP_HINT_RE = re.compile(r"\b(?:honorarios?|mensalidades?)\b")


def _body_suspect_guide(payload: dict, body_text: str) -> bool:
    """Retencao no caminho do CORPO: olha o codigo do payload e o de cada linha de parcela ou
    fatura. FONTE UNICA do modo real e do dry-run de `reprocess_body_emails.py`."""
    if _FEE_SLIP_HINT_RE.search(_strip_accents_lower(f"{payload.get('subject') or ''} {body_text}")):
        return False
    rows = _extract_body_installments(body_text) or _extract_body_invoice_table(body_text)
    return any(_is_suspect_federal_guide(payload.get("document_type"), code)
               for code in [payload.get("barcode"), *(row.get("barcode") for row in rows)])


def held_suspect_guide(email_rec: "dict | None") -> bool:
    """Algum documento deste e-mail foi retido nesta leitura? (Para os reprocessadores.)"""
    return _SUSPECT_GUIDE_KEY in (email_rec or {})


def _held_before(ctrl, message_id: "str | None") -> bool:
    """O e-mail ja teve guia retida numa leitura anterior (linha em /erros)?"""
    has_error = getattr(ctrl, "has_error", None)
    return bool(has_error) and has_error(message_id, SUSPECT_GUIDE_ERROR_TYPE) is True


def _febraban_const(name: str) -> frozenset:
    """Conjunto canonico de `febraban`; vazio em deploy parcial (o aviso sai por `_febraban_fn`)."""
    return getattr(_febraban(), name, frozenset())


def _is_held_attachment_row(row: dict, payload: dict, held_earlier: bool) -> bool:
    """A linha de ANEXO e retida? FONTE UNICA do calculo dos boletos reais e da gravacao: com
    duas decisoes, a guia que so o assunto identifica era retida E ainda descartava a fatura de
    mesmo valor. `payload` e o de `build_financial_payload` (tipo ja reclassificado)."""
    extracted = (row.get("document_type") or "").strip().lower()
    if _is_suspect_federal_guide(payload.get("document_type"), payload.get("barcode"),
                                 extracted_type=extracted):
        return True
    return (held_earlier and not payload.get("barcode")
            and extracted in _febraban_const("FEDERAL_GUIDE_TYPES"))


def _hold_suspect_guide(ctrl, ctx: dict, email_rec: "dict | None", raw: dict) -> None:
    """Registra a retencao em /erros e marca o e-mail."""
    origin = raw.get("source_file") or "corpo do e-mail"
    written = ctrl.register_error(ctx, SUSPECT_GUIDE_ERROR_TYPE,
                                  f"{SUSPECT_GUIDE_NOTE} — {origin}", raw_payload=raw)
    log.warning(f"    [GUIA-SUSPEITA] boleto de banco em guia federal — conta NAO gerada ({origin})")
    if email_rec is not None:
        # Uma gravacao que falhou mantem o log generico de 'falha' como rede.
        email_rec[_SUSPECT_GUIDE_KEY] = (email_rec.get(_SUSPECT_GUIDE_KEY, True)
                                         and written is not False)


def _email_has_real_boleto(rows: list) -> bool:
    """True quando ALGUMA linha extraida do e-mail traz um BOLETO REAL (linha
    digitavel valida). Base da regra fatura+boleto: havendo boleto, as linhas sem
    boleto (fatura/relatorio do mesmo debito) sao ignoradas. Usa o CODIGO DE BARRAS
    (nao o document_type — o extrator rotula relatorio e boleto ambos como 'boleto')."""
    return any(_is_boleto_barcode(r.get("barcode")) for r in rows)


def _amount_key(value) -> float | None:
    """Normaliza um valor monetario para comparacao (float 2 casas) ou None."""
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _real_boleto_amounts(rows: list) -> set:
    """Conjunto dos VALORES dos boletos REAIS (linha digitavel valida) do e-mail.
    A regra fatura+boleto so descarta uma linha SEM boleto proprio quando ela tem o
    MESMO valor de um boleto real — a fatura/relatorio do MESMO debito. Uma linha de
    valor DISTINTO e outra divida e deve ser mantida mesmo sem barcode (ex.: 2o boleto
    ESCANEADO cujo Vision nao leu a linha digitavel — caso LMED 2937 R$2476,55 +
    1748 R$1166,67). Sem isso, o 2o boleto era descartado silenciosamente."""
    return {
        _amount_key(r.get("amount"))
        for r in rows
        if _is_boleto_barcode(r.get("barcode"))
    } - {None}


def _real_boleto_nosso_numeros(rows: list) -> set:
    """Nossos numeros (so digitos) dos boletos REAIS do e-mail — contraparte de
    `_real_boleto_amounts` para a guarda de IDENTIDADE."""
    return {
        re.sub(r"\D", "", str(r.get("nosso_numero") or ""))
        for r in rows
        if _is_boleto_barcode(r.get("barcode")) and _is_real_nosso_numero(r.get("nosso_numero"))
    } - {""}


def _has_own_bank_title(row: dict, boleto_nossos: set) -> bool:
    """A linha e um TITULO PROPRIO no banco, distinto dos boletos reais do e-mail?

    🔴 E o que separa uma PARCELA DE CARNE de uma FATURA do mesmo debito — distincao que a
    guarda de VALOR nao consegue fazer, porque num carne TODAS as parcelas tem o mesmo valor.
    O discriminador e o NOSSO NUMERO: ele identifica um titulo registrado no banco, e
    fatura/extrato/relatorio nao tem um (e um campo da ficha de compensacao). Parcela cuja
    linha digitavel o Vision nao entregou integra continua sendo um pagavel — com numero
    proprio, valor proprio e vencimento proprio.

    Custou 6 boletos da NF 1724 (R$ 150.552,00, RAINHA MARIA, 22/09/2026): o Vision leu os
    nove corretamente, o codigo de barras de seis deles saiu corrompido e foi descartado, e
    ai cada um casou o valor do boleto real do mesmo e-mail e virou "fatura". Sem erro, sem
    status distinto, sem linha em /erros — o e-mail ficou 'extraído' com 9 dos 15 anexos.

    Conservador nos dois sentidos: exige nosso numero REAL (>= 8 digitos, nao-zero) e
    DIFERENTE de todos os boletos reais. Uma fatura que repita o nosso numero do boleto que a
    acompanha NAO e isentada — continua descartada, como antes.

    🔴 SEGUNDO SINAL, igualmente forte: o codigo de barras foi DESCARTADO. A linha TINHA um
    instrumento de pagamento e o extrator o recusou por nao ser confiavel — fatura, extrato e
    relatorio nunca tem um para descartar. Sem este sinal a parcela de carne escaneada cujo
    Vision corrompeu o codigo E cujo nosso numero o modelo nao leu continuava caindo na regra
    de valor: era metade da perda da NF 1724 (6 boletos, R$ 150.552,00). PREVENIR e melhor do
    que reportar — uma linha a mais para conferir custa menos que um boleto que ninguem paga."""
    if _barcode_was_discarded(row.get("processing_notes")):
        return True
    if not _is_real_nosso_numero(row.get("nosso_numero")):
        return False
    return re.sub(r"\D", "", str(row.get("nosso_numero"))) not in boleto_nossos


def _warn_discarded_payable(ctrl, ctx: dict, row: dict, boleto_nossos: set,
                            regra: str) -> None:
    """DEAD-MAN SWITCH da unica regra de descarte que NAO isenta pagavel: a de SEGURADORA.

    🔴 Um descarte e uma decisao de NAO gravar dinheiro, e as regras eram TOTALMENTE mudas: so
    um log.info local, e-mail 'extraído', nenhuma linha em /erros. Foi assim que 6 boletos
    sumiram por dias sem que nada acusasse — e a unica forma de descobrir foi comparar o PDF
    com o banco, a mao.

    🔴 NAO e chamado nas regras de VALOR nem de EXTRATO, e a ausencia e deliberada: nas duas a
    condicao de entrada no descarte ja e a NEGACAO EXATA de `_has_own_bank_title`, entao o
    switch seria inalcancavel — codigo que nunca roda passa a parecer protecao sem ser. La o
    pagavel e PRESERVADO, que e melhor que reportado.

    Aqui, nao: a regra da seguradora exige LINHA DIGITAVEL VALIDA por decisao de negocio (o kit
    digital traz fatura e boleto com valores diferentes, e so o boleto e pagavel), e isentar por
    titulo proprio reabriria a conta duplicada que ela existe para impedir. Como o descarte se
    mantem, o que resta e torna-lo VISIVEL: carne ESCANEADO de seguradora, cujo codigo o Vision
    corrompeu, vira linha em /erros em vez de sumir.

    Best-effort por construcao: o `register_error` do ctrl ja trata a propria falha."""
    if not _has_own_bank_title(row, boleto_nossos):
        return
    ctrl.register_error(
        ctx, "pagavel_descartado",
        f"Documento com sinal de pagável (nosso número {row.get('nosso_numero')!r}, "
        f"R$ {row.get('amount')}) descartado pela regra '{regra}' — {row.get('source_file')}",
        raw_payload=row,
    )


# EXTRATO/DEMONSTRATIVO/RELATORIO que acompanha um BOLETO no mesmo e-mail: descreve
# o MESMO debito de forma agregada (nao e um instrumento de pagamento), mas seu valor
# pode DIFERIR do boleto (bruto x liquido), escapando da guarda de valor
# (real_boleto_amounts). Sinal: termo de extrato/relatorio no NOME DO ARQUIVO ou na
# DESCRICAO. Palavra inteira (\b) p/ nao casar substring acidental. NAO inclui 'fatura'
# (comum em boleto legitimo) nem 'boleto' — um 2o boleto ESCANEADO cujo Vision nao leu
# a linha digitavel (caso LMED) e uma VIA DE PAGAMENTO, nunca um 'extrato', entao a
# regra abaixo nao o descarta. Caso de origem: Correios id 605
# (Extrato_sintetico_07.pdf, R$5295,58) coexistindo com o boleto id 606 (R$5158,34).
_STATEMENT_DOC_RE = re.compile(r"\b(extrato|extratos|demonstrativo|relatorio)\b")


def _is_statement_document(row: dict) -> bool:
    """True quando a linha e um EXTRATO/DEMONSTRATIVO/RELATORIO (documento que descreve
    um debito de forma agregada, nao um instrumento de pagamento) SEM codigo de barras
    proprio. Usado na regra fatura+boleto para descartar o extrato que acompanha o
    boleto mesmo quando o valor DIFERE (bruto x liquido) — o que a guarda de valor
    (real_boleto_amounts) nao pega. Comparacao sem acento sobre nome do arquivo +
    descricao. NAO casa boleto real (tem barcode) nem 2o boleto escaneado (nao e
    'extrato'), preservando o caso LMED."""
    if _is_boleto_barcode(row.get("barcode")):
        return False
    blob = _strip_accents_lower(
        f"{row.get('source_file') or ''} {row.get('description') or ''}"
    )
    # Normaliza separadores (inclui '_' do nome de arquivo, que e char de palavra e
    # anularia o \b): "Extrato_sintetico_07.pdf" -> "extrato sintetico 07 pdf".
    blob = re.sub(r"[\W_]+", " ", blob)
    return bool(_STATEMENT_DOC_RE.search(blob))


# Baixa/cancelamento de RECEBIVEL proprio — e-mail sobre titulos que a EMPRESA
# EMITIU (relatorio de baixa/cancelamento), nao um documento que ela deve pagar.
# Sinais: conversa da cobranca propria (_is_own_collection_subject) ou o proprio relatorio
# de baixa na descricao. NAO e conta a pagar → ignorado (nao 'sem_fornecedor').
_RECEIVABLE_DESC_RE = re.compile(
    r"cancelamento \(baixa\)|titulos? baixad|boletos? baixad"
)

# Assuntos que a rotina de cobranca ENVIA (cobranca-vencidos: db_firebird.EMAIL_SUBJECT e
# failure_notify.build_subject; paridade travada por teste). O aviso interno e inconfundivel; o
# titulo exige prefixo de resposta, porque um fornecedor pode mesmo cobrar com "COBRANCA OTIMOTEX".
_OWN_COLLECTION_NOTICE_RE = re.compile(r"cobrancas nao enviadas\b")
_OWN_COLLECTION_TITLE_RE = re.compile(r"cobranca (?:lebianco|otimotex tecido)\b")
# Frase do modelo da cobranca, citada no corpo quando o assunto da resposta foi reescrito.
_OWN_COLLECTION_BODY_RE = re.compile(r"consta\(m\) em aberto em nosso sistema")
_HONORARIOS_TERM = "honorari"
_OWN_THREAD_CLEARED_KEY = "_own_thread_cleared"


def _is_own_collection_subject(subject: str | None) -> bool:
    """O assunto e de uma conversa iniciada pela nossa rotina de cobranca? Sem acento.

    🔴 Colapsa espacos: decode_str devolve "RES:  COBRANCA  OTIMOTEX" quando so a palavra acentuada
    vem codificada, que e o formato real do cabecalho, e a regra nao casaria nunca."""
    subj = re.sub(r"\s+", " ", _strip_accents_lower(subject or "")).strip()
    had_prefix = False
    while True:
        stripped = _SUBJECT_FWD_PREFIX_RE.sub("", subj, count=1)
        if stripped == subj:
            break
        subj, had_prefix = stripped, True
    if _OWN_COLLECTION_NOTICE_RE.match(subj):
        return True
    return had_prefix and bool(_OWN_COLLECTION_TITLE_RE.match(subj))


def _is_internal_sender(sender_email: str | None) -> bool:
    """Remetente de dominio interno, por IGUALDADE: substring aceitaria "x@naootimotex.com.br"."""
    domain = (sender_email or "").rpartition("@")[2].strip().lower()
    return domain in _INTERNAL_EMAIL_DOMAINS


def _own_sender_addresses() -> frozenset:
    """Endereços de onde o PRÓPRIO sistema envia: o mailbox lido e o From da cobrança/alerta.

    `SMTP_FROM_ADDR` (`financeiro@envio…`) precisa estar aqui por extenso: o subdomínio de
    Return Path NÃO é domínio interno para `_is_internal_sender`, que compara por igualdade.
    Lido do ambiente a cada chamada — é barato, e um teste que troca o `.env` enxerga a troca.
    """
    return frozenset(
        value.strip().lower()
        for value in (os.getenv("IMAP_USER"), os.getenv("SMTP_FROM_ADDR"))
        if value and value.strip())


def _is_reader_alert_thread(subject: str | None, sender_email: str | None) -> bool:
    """O e-mail é o alerta do leitor, ou uma resposta/encaminhamento dele?

    DUAS condições, e as duas são necessárias:
      - o marcador `READER_ALERT_SUBJECT_MARKER` em QUALQUER posição do assunto — "RES:", "ENC:"
        e "Re:" ficam na frente dele;
      - remetente PRÓPRIO (`_own_sender_addresses`) ou de domínio interno.
    🔴 Sem a 2ª, qualquer remetente externo esconderia um e-mail do leitor só escrevendo o
    marcador no assunto — um boleto de verdade viraria `ignorado` por texto que o remetente
    controla. Externo com o marcador segue o fluxo normal.
    """
    if READER_ALERT_SUBJECT_MARKER.lower() not in (subject or "").lower():
        return False
    sender = (sender_email or "").strip().lower()
    return bool(sender) and (sender in _own_sender_addresses() or _is_internal_sender(sender))


def _body_quotes_own_collection(body_text: str | None) -> bool:
    """O corpo cita o modelo da cobranca? Normaliza '>' e quebras, que o cliente de e-mail insere."""
    flat = re.sub(r"[\s>]+", " ", _strip_accents_lower(body_text or ""))
    return bool(_OWN_COLLECTION_BODY_RE.search(flat))


def _cites_honorarios(*texts: "str | None") -> bool:
    """Algum texto cita honorarios? 🔴 Fonte unica da regra: citar no assunto ou no corpo gera
    conta, inclusive na cadeia encaminhada (decisao do usuario, 2026-11-05)."""
    return any(_HONORARIOS_TERM in _strip_accents_lower(text or "") for text in texts)


def _forces_account(subject: "str | None", sender_email: "str | None",
                    body_text: "str | None") -> bool:
    """E-mail que SEMPRE gera conta: cita honorarios, ou vem da cadeia de reembolso (decisoes do
    usuario, 2026-11-05). 🔴 Fonte unica: os filtros de "nao e pagavel" nao se aplicam a ele, e sem
    conta nem duplicata ele vira 'falha' em /erros, nunca 'ignorado'."""
    return (_cites_honorarios(subject, body_text)
            or _fixed_chain_sender(sender_email, body_text) is not None)


def own_collection_ignore_reason(subject: str | None, sender_email: str | None,
                                 body_text: str | None, attachments=()) -> str | None:
    """Motivo para IGNORAR um e-mail da conversa da nossa cobranca; None se ele deve seguir.

    O que chega ali trata de um titulo que a empresa RECEBE: a resposta cita o valor e virava
    conta a pagar falsa (17 contas, canceladas a mao). 🔴 Excecao decidida pelo usuario: citar
    honorarios no assunto ou no corpo gera conta, de qualquer remetente; no TEXTO do anexo, so em
    resposta interna (sem API: anexo-imagem conta como ausente). As contas 161, 166 e 182 sao
    honorarios confirmados, mas seus e-mails NAO citam: um reprocesso os ignoraria."""
    if not (_is_own_collection_subject(subject) or _body_quotes_own_collection(body_text)):
        return None
    if _forces_account(subject, sender_email, body_text):
        return None
    if not _is_internal_sender(sender_email):
        return "Resposta de cliente à cobrança — não é conta a pagar"
    if any(_cites_honorarios(_attachment_text(path)) for path in attachments):
        return None
    return "Conversa interna sobre a cobrança, sem honorários — não é conta a pagar"


def _is_receivable_notice(subject: str | None, description: str | None) -> bool:
    """True se o e-mail e um AVISO/relatorio de baixa de RECEBIVEL proprio (titulo
    que a empresa emitiu), nunca conta a pagar. Comparacao sem acento."""
    if _is_own_collection_subject(subject):
        return True
    return bool(_RECEIVABLE_DESC_RE.search(_strip_accents_lower(description or "")))


# Pedido de pagamento interno em que o anexo so comprova: o corpo responde pela conta.
_BODY_ROUTE_ATTACHMENTS_KEY = "_body_route_attachments"
_BODY_ROUTE_LEBIANCO_KEY = "_body_route_lebianco"
_BODY_ROUTE_LE_BLANC_KEY = "_body_route_le_blanc"
_BODY_ACCOUNT_IDS_KEY = "_body_account_ids"
# Tipos que um comprovante pode receber do extrator. Allowlist: tipo novo fica no caminho do anexo.
_NO_INSTRUMENT_DOC_TYPES = frozenset({"outro", "recibo", "nfe", "nfse"})


def _row_has_payment_instrument(row: dict, pix_instruction_files) -> bool:
    """A linha extraida traz meio proprio de pagamento? 🔴 `nosso_numero` nao entra: na conta 2227
    o extrator gravou ali o rastreio dos Correios."""
    return bool(str(row.get("barcode") or "").strip()
                or _barcode_was_discarded(row.get("processing_notes"))
                or str(row.get("payment_method") or "").strip().lower() == "boleto"
                or _is_tax_document(row.get("document_type"))
                or str(row.get("document_type") or "").strip().lower() not in _NO_INSTRUMENT_DOC_TYPES
                or row.get("source_file") in pix_instruction_files)


def _body_wins_over_attachments(rows: list, body_text: str | None, email_ctx: dict,
                                pix_instruction_files) -> bool:
    """PEDIDO DE PAGAMENTO interno com anexo que so comprova: o corpo vence e gera UMA conta.

    Casos 2215 e 2227: o anexo era pedido de compra ou recibo, o vencimento caia na data da
    extracao e o fornecedor era quem aparecia na pagina, enquanto o corpo trazia tudo certo. O
    mesmo modelo SEM anexo acerta ha meses. 🔴 Frase e valor valem so no texto ESCRITO pelo
    remetente, ACIMA da cadeia encaminhada: a conta 1242 traz o pedido da Estela sobre a conversa
    com o fornecedor, enquanto "por gentileza" citado la embaixo nao e pedido nenhum."""
    sender = email_ctx.get("sender_email")
    own_text = _text_above_forward_chain(body_text)
    if not (_is_internal_sender(sender)
            and _BODY_PAYMENT_REQUEST_RE.search(own_text)
            and _REQUEST_LABELED_AMOUNT_RE.search(own_text)
            and _extract_body_amount(own_text)):
        return False
    if any(_row_has_payment_instrument(row, pix_instruction_files) for row in rows):
        return False
    # O corpo precisa responder de fato: sem isto o desvio trocaria uma conta do anexo por nada.
    if (body_forwards_payment_confirmation(body_text)
            and not _forces_account(email_ctx.get("subject"), sender, body_text)):
        return False
    body = extract_from_email_body(body_text, email_ctx.get("received_at"), "", sender,
                                   subject=email_ctx.get("subject"))
    subject = email_ctx.get("subject")
    return bool(body and body.get("amount")
                and (body.get("document_type") or "").strip().lower() not in SKIP_ACCOUNT_TYPES
                and not _is_insurance_context(subject)
                and not _is_transport_context(subject, body.get("supplier_name"),
                                              body.get("document_type")))


# 'Documento' visual que NAO e conta a pagar: imagem de assinatura/logo de e-mail
# (image001.png colada no corpo) ou apresentacao/proposta de marketing — lidos via
# Vision, sem valor. So dispara quando amount<=0 E sem codigo de barras: um recibo/
# boleto legitimo (inclusive inline) tem valor e/ou linha digitavel, entao nao cai aqui.
_SIGNATURE_DESC_RE = re.compile(
    r"assinatura de e-?mail|assinatura comercial|assinatura de rodape|"
    r"logotipo|logomarca|rodape de e-?mail|cabecalho de e-?mail"
)
_MARKETING_DESC_RE = re.compile(
    r"apresentac[ao]{2} (institucional|comercial|de servicos|da empresa)|"
    r"proposta comercial|material (de )?marketing|institucional da|catalogo de produtos"
)


# Bloco de CONTATO (assinatura/rodape de e-mail) descrito pelo CONTEUDO. O Vision
# quase sempre descreve a image001.png colada no corpo pelo que ela MOSTRA — "Rua
# do Horto, 940 | CEP: 35681-779 | (37) 3249-4200 | www.peripan.com.br" — em vez de
# chama-la de "assinatura de e-mail". Por isso o _SIGNATURE_DESC_RE nao casava e a
# assinatura virava 'sem_valor', culpando o documento por um valor que ele nunca
# teve e poluindo /erros (5 das 13 linhas 'sem_valor' medidas em 07/08/2026).
_CONTACT_SIGNAL_RES = (
    re.compile(r"\b\d{5}-?\d{3}\b"),                                  # CEP
    re.compile(r"\(?\d{2}\)?\s?9?\d{4}[-\s]?\d{4}\b"),                # telefone
    re.compile(r"www\.|\.com\.br|\bsite:"),                           # site
    re.compile(r"\b(rua|avenida|av|alameda|rodovia|distrito industrial)\b"),
)
# Qualquer sinal de documento financeiro DESQUALIFICA o descarte: preferimos uma
# linha a revisar em /erros a perder um recibo em silencio.
_FINANCIAL_TERM_RE = re.compile(
    r"\bvalor\b|r\$|\bvencimento\b|\bboleto\b|\bpagamento\b|\bpagar\b|\bfatura\b|"
    r"\bnota fiscal\b|\brecibo\b|\bpix\b|\bcodigo de barras\b|\blinha digitavel\b|"
    r"\bnosso numero\b|\bbeneficiario\b|\bcedente\b|\btotal\b"
)


def _is_contact_block(description: str | None) -> bool:
    """True se a descricao e um bloco de contato (assinatura/rodape), nao um documento.

    Exige >=2 sinais de contato E nenhum termo financeiro — conservador de proposito.
    """
    desc = _strip_accents_lower(description or "")
    if not desc or _FINANCIAL_TERM_RE.search(desc):
        return False
    return sum(bool(r.search(desc)) for r in _CONTACT_SIGNAL_RES) >= 2


def _nonpayable_visual_amount(value) -> float:
    """Converte o amount (string do CSV, decimal com ponto) em float; 0.0 se invalido."""
    try:
        return float(str(value or "0").replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _is_nonpayable_visual(row: dict) -> bool:
    """True para conteudo visual sem valor que nao e conta a pagar (assinatura/logo
    de e-mail ou apresentacao/proposta de marketing). Conservador: exige amount<=0 e
    ausencia de codigo de barras para nao afetar recibo/boleto legitimo."""
    if _nonpayable_visual_amount(row.get("amount")) > 0:
        return False
    if _is_boleto_barcode(row.get("barcode")):
        return False
    desc = _strip_accents_lower(row.get("description") or "")
    if _SIGNATURE_DESC_RE.search(desc) or _MARKETING_DESC_RE.search(desc):
        return True
    return _is_contact_block(row.get("description"))


# --- Imagem DECORATIVA ao lado de um pagável (assinatura, banner) ---------------------------
# Medido em 24/11/2026: 19 das 25 linhas `sem_valor` do banco eram imagens lidas pelo Vision
# sem valor e sem código de barras. As recorrentes: o banner da ALKO (`banner_cat_dekorama-.gif`,
# 1,9 MB, em TODO e-mail de boleto dela) e a assinatura da Sevenlog (13 KB, "Contato WhatsApp:
# (11)94759-4855" — um sinal de contato só, e `_is_contact_block` exige dois). Nos dois casos
# OUTRO anexo do mesmo e-mail respondeu pelo pagável, e a linha em /erros culpava a imagem por
# um valor que ela nunca teve. Tamanho não separa decoração de documento (13 KB a 1,9 MB).
#
# Tipos que o modelo devolve quando NÃO reconhece documento financeiro na imagem.
_UNCLASSIFIED_DOC_TYPES = frozenset({"", "outro"})
# Campos do `row` cru cuja presença prova que o Vision leu ALGO de um documento.
_IMAGE_IDENTITY_FIELDS = ("barcode", "supplier_cnpj", "supplier_cpf", "nosso_numero")
# Nota deixada no e-mail (coluna "Observações" de /emails) quando a imagem é tratada como
# decoração: a supressão do erro não pode ser silenciosa.
DECORATIVE_IMAGE_NOTE = "Imagem sem dado financeiro ignorada"
_DECORATIVE_IMAGE_NOTE_MAX_FILES = 3


def _is_empty_image_row(row: dict) -> bool:
    """A linha veio de uma IMAGEM e não traz NENHUM dado financeiro — candidata a decoração.

    Testa o `row` CRU (o que o Vision devolveu), nunca o payload: este já vem enriquecido com
    remetente, assunto e corpo do e-mail. TODAS as condições são exigidas:
      - fonte `image_vision` (PDF sem valor é outro problema e segue em /erros);
      - sem valor, código de barras, CNPJ/CPF e nosso número;
      - tipo vazio ou `outro` — 'boleto' é também o retrato da foto ILEGÍVEL de um boleto real,
        e essa tem de continuar visível (por isso o banner que o modelo chama de boleto segue
        gerando `sem_valor`, de propósito);
      - vencimento NÃO lido e nº de documento ausente ou sintético;
      - descrição vazia, ou com sinal de contato e sem termo financeiro. Lista POSITIVA: "sem
        termo financeiro" sozinho aceitaria "foto desfocada de um documento".
    Resposta do Vision que nem virou JSON não tem a nota de vencimento ausente e fica de fora.
    """
    if str(row.get("extraction_source") or "").strip().lower() != "image_vision":
        return False
    if _nonpayable_visual_amount(row.get("amount")) > 0:
        return False
    if any(str(row.get(campo) or "").strip() for campo in _IMAGE_IDENTITY_FIELDS):
        return False
    if str(row.get("document_type") or "").strip().lower() not in _UNCLASSIFIED_DOC_TYPES:
        return False
    if _DUE_DATE_ABSENT_PREFIX not in str(row.get("processing_notes") or ""):
        return False
    invoice = str(row.get("invoice_number") or "").strip()
    if invoice and not _is_synthetic_invoice_number(invoice):
        return False
    desc = _strip_accents_lower(str(row.get("description") or ""))
    if not desc:
        return True
    if _FINANCIAL_TERM_RE.search(desc):
        return False
    return any(signal.search(desc) for signal in _CONTACT_SIGNAL_RES)


def _settle_empty_images(ctrl, email_rec: dict, deferred: list, attachment_answered: bool) -> None:
    """Decide, DEPOIS do laço do Passo 2, o destino das imagens vazias adiadas.

    Só então se sabe se outro anexo do e-mail respondeu por um pagável (conta nova ou dedup):
      - respondeu ⇒ a imagem era decoração: nenhum erro, e uma NOTA no e-mail (acrescentada,
        nunca atribuída — `notes` pode já trazer "PDF baixado de link…");
      - não respondeu ⇒ `sem_valor` idêntico ao de antes: a imagem pode ser o único documento
        do e-mail, e é a linha em /erros que chama alguém para olhar.
    """
    if not deferred:
        return
    if not attachment_answered:
        for ctx, row in deferred:
            ctrl.register_error(
                ctx, "sem_valor",
                f"Valor ausente ou zero — {row.get('source_file')}",
                raw_payload=row
            )
        return
    names = [str(row.get("source_file") or "?") for _ctx, row in deferred]
    shown = ", ".join(names[:_DECORATIVE_IMAGE_NOTE_MAX_FILES])
    extra = len(names) - _DECORATIVE_IMAGE_NOTE_MAX_FILES
    note = f"{DECORATIVE_IMAGE_NOTE}: {shown}" + (f" (+{extra})" if extra > 0 else "")
    log.info(f"    {note} — outro anexo do e-mail respondeu pelo pagável")
    email_rec["notes"] = _NOTES_SEPARATOR.join(n for n in (email_rec.get("notes"), note) if n)


def _publish_attachments(ctrl, saved_pdfs: list, email_rec: "dict | None") -> None:
    """Publica TODOS os anexos antes de qualquer extracao, atualizando lista e nomes.

    🔴 Depois daqui, nenhum nome de `saved_pdfs` ou `email_rec["attachment_names"]` aponta
    para o objeto de OUTRO documento — uma excecao mais adiante grava o `email_control` com
    eles. O nome e o publicado (conteudo conferido) ou, com o Storage fora, o nome com hash,
    que fica ausente do bucket. Anexo que nao pode ser lido ou copiado sai das duas listas e
    vira erro dele — os demais seguem."""
    published, final_names = [], {}
    for path in saved_pdfs:
        try:
            new_path = ctrl.upload_attachment(path)
        except OSError as e:
            log.exception(f"  Anexo não publicado: {path.name}")
            final_names[path.name] = None
            ctrl.register_error(
                {**(email_rec or {}), "source_file": path.name}, "extracao_falhou",
                f"Anexo não publicado e não extraído ({path.name}) — reprocessar o e-mail: {e}",
                raw_payload={"source_file": path.name, "detalhe": str(e)},
            )
            continue
        published.append(new_path)
        final_names[path.name] = new_path.name
    saved_pdfs[:] = published
    names = (email_rec or {}).get("attachment_names")
    if names:
        kept = (final_names.get(n, n) for n in names.split(" | "))
        email_rec["attachment_names"] = " | ".join(n for n in kept if n) or None


def extract_and_store_accounts(saved_pdfs: list, message_id: str,
                               ctrl: "SupabaseControl",
                               email_rec: dict = None,
                               body_text: str = "",
                               route_body_when_no_instrument: bool = False,
                               *, tolerate_api_failure: bool = False,
                               note_decorative_images: bool = False) -> tuple:
    """Extrai cada PDF e grava as contas resultantes em financial_account_control.

    `route_body_when_no_instrument` (so process_message liga): em pedido interno cujo anexo so
    comprova, nao grava nada e deixa a conta para o caminho do corpo (_body_wins_over_attachments).
    🔴 Opt-in: os scripts de reprocesso nao tem fallback de corpo e perderiam a conta.

    `tolerate_api_failure` (so a QUARENTENA do run_reader liga): a falha de API de um anexo vira
    erro DAQUELE anexo (`extracao_falhou`) em vez de `ApiUnavailableError` para o e-mail inteiro.
    🔴 Opt-in e default False: fora da quarentena, erro de API tem de adiar o e-mail — tolerar
    numa parada real registraria como falha todo documento que a API nao chegou a ler.

    `note_decorative_images` (so process_message liga): imagem VAZIA de dado financeiro ao lado
    de um anexo que respondeu pelo pagavel deixa de gerar `sem_valor` e vira uma nota em
    `email_rec["notes"]` (ver `_is_empty_image_row` / `_settle_empty_images`).
    🔴 Opt-in: so o process_message PERSISTE essa nota (`ctrl.register`). Num script de
    reprocesso a supressao ficaria sem rastro nenhum — ali o `sem_valor` segue como sempre.

    🔴 `saved_pdfs` e `email_rec["attachment_names"]` sao ATUALIZADOS quando um anexo e
    publicado com outro nome (ver `upload_attachment`).

    Liga cada conta ao e-mail por gmail_message_id; multiplos PDFs no mesmo
    e-mail recebem sufixo (#1, #2, ...) para nao colidir na chave unica.
    Emails defeituosos sao logados em email_processing_errors e pulados.
    Retorna (lista de CSVs gerados, total de contas gravadas, nonpayable_only,
    attachment_account).

    `nonpayable_only` = True quando TODO registro extraido foi pulado como
    NAO-PAGAVEL (NF-e/NFS-e ou CT-e/transporte sem boleto) e NENHUM registro pagavel
    foi tentado — sinaliza o chamador a marcar o e-mail 'ignorado' (nao 'falha'). Se
    houve um boleto que falhou por sem_valor/sem_fornecedor, NAO e nonpayable_only
    (segue 'falha' para revisao).

    `attachment_account` = True quando um PDF anexado produziu uma conta pagavel que
    foi EFETIVAMENTE tratada — gravada como nova OU casada/atualizada por dedup contra
    uma conta ja existente (mesmo documento chegado por outro e-mail). "O boleto sempre
    vence o corpo": quando isto e True o chamador NAO deve rodar o fallback do corpo,
    pois o anexo ja respondeu pelo(s) pagavel(is) do e-mail. Antes o gate usava so
    accounts_saved (contas NOVAS), entao um boleto deduplicado (accounts_saved==0)
    deixava o corpo criar uma conta espuria com dados divergentes (ex.: vencimento
    lido do texto do corpo, sem o barcode) — id 510 (OBER): corpo gravou venc. 11/07
    duplicando o boleto id 159 (venc. 18/07 pelo fator do codigo de barras).
    """
    csvs_ok, accounts_saved, acc_index = [], 0, 0
    skipped_nonpayable, payable_attempts, dup_matches = 0, 0, 0
    err_ctx = email_rec or {}

    # ROBUSTEZ (cedente do boleto vence o emitente do CT-e): em fatura SSW de transporte,
    # o extrator pode gravar o EMITENTE do CT-e agregado (transportadora SUBCONTRATADA)
    # como fornecedor. O CEDENTE do boleto (quem EMITE a fatura e recebe) é nomeado no
    # corpo de forma determinística — computado uma vez e aplicado por boleto abaixo.
    _own_cnpj = ctrl.company_cnpj() if hasattr(ctrl, "company_cnpj") else None
    ssw_cedente_name, ssw_cedente_cnpj = _ssw_cedente_from_body(
        err_ctx.get("sender_email"), body_text, _own_cnpj)

    # ROBUSTEZ (fornecedor ROTULADO no corpo vence o nome lido do ANEXO sem identificador
    # forte): o nome que o Vision/LLM le de um pedido/recibo e so "alguma razao social
    # impressa na pagina" — tipicamente a TRANSPORTADORA. Quando o corpo nomeia o
    # fornecedor com CNPJ/CPF ao lado, ele e a fonte melhor. Computado uma vez por
    # e-mail; aplicado por linha abaixo, so nas que nao trazem CNPJ/CPF proprios.
    body_sup_name, body_sup_cnpj, body_sup_cpf = _body_supplier_identity(body_text, _own_cnpj)

    # Senhas candidatas (prefixos e CNPJ completo das pagadoras) para boletos protegidos —
    # computadas uma vez por e-mail; vazias quando o CNPJ não está disponível.
    pdf_passwords = pdf_password_candidates(_payer_cnpjs(ctrl))

    # ------------------------------------------------------------------
    # Passo 1 — extrai TODOS os anexos e coleta as linhas. Upload no Storage
    # + extracao acontecem aqui; a decisao de gravar cada conta fica para o
    # passo 2, que precisa enxergar o e-mail INTEIRO (regra fatura+boleto).
    # ------------------------------------------------------------------
    pending = []  # linhas extraidas de todos os PDFs do e-mail, na ordem de chegada
    # Imagens vazias de dado financeiro cuja decisao (decoracao x `sem_valor`) fica para
    # depois do laco do Passo 2 — ver `_settle_empty_images`.
    empty_images = []
    # Tamanho de cada anexo, colhido AQUI (no passo 2 o arquivo pode nao estar mais em
    # disco) — vai para financial_account_attachment.size_bytes.
    attachment_sizes = {}
    # Anexos cujo TEXTO CRU traz instrucao de pagamento PIX (ver _nfse_payment_instruction).
    # Colhido AQUI pelo mesmo motivo do tamanho: o CSV nao carrega o texto do PDF ao passo 2.
    pix_instruction_files = set()
    # Regra LEBIANCO — parte "anexo do email": o texto CRU do PDF nao chega ao passo 2 (o CSV
    # so traz description/source_file) e o arquivo pode nao estar mais em disco la, entao a
    # varredura acontece AQUI, uma vez por e-mail (flag no nivel da MENSAGEM: qualquer anexo
    # que mencione lebianco marca o e-mail inteiro). Best-effort — nunca levanta.
    # Otimizacao: se remetente/assunto/corpo JA decidiram que e LEBIANCO, nao ha o que provar —
    # pula a leitura dos PDFs (I/O e superficie de falha a toa).
    pdf_lebianco = (_is_lebianco_sender(err_ctx.get("sender_email"))
                    or _subject_has_lebianco(err_ctx.get("subject"))
                    or _has_lebianco_reference(body_text))
    # Regra LE BLANC — mesma semantica de MENSAGEM da flag acima: mencao no assunto, corpo,
    # remetente ou em QUALQUER anexo (texto cru e nome do arquivo, somados no laco abaixo)
    # marca todas as contas do e-mail. O fornecedor LE BLANC e somado POR LINHA, adiante.
    le_blanc_ref = _has_le_blanc_reference(err_ctx.get("subject"), body_text,
                                           err_ctx.get("sender_email"))
    # Publica no Storage SEMPRE e ANTES de tudo — o anexo fica disponivel para revisao mesmo
    # quando a extracao falha, e o nome publicado e o que vale daqui em diante.
    _publish_attachments(ctrl, saved_pdfs, email_rec)
    for pdf_path in saved_pdfs:
        try:
            attachment_sizes[pdf_path.name] = pdf_path.stat().st_size
        except OSError:
            attachment_sizes[pdf_path.name] = 0

        # Texto CRU do anexo, lido UMA vez e servido a dois consumidores independentes: a
        # regra LEBIANCO (abaixo) e o registro de documento fiscal (Onda 3). A leitura antes
        # era exclusiva da LEBIANCO e era PULADA quando remetente/assunto/corpo ja tinham
        # decidido; agora e sempre feita, porque a chave de acesso precisa do texto de TODO
        # anexo. Best-effort: "" quando o PDF e imagem, e cifrado ou o pdfplumber falha.
        # `_attachment_text` (e nao `_pdf_text`) porque o anexo tambem pode ser .docx, que o
        # pdfplumber so faria falhar em silencio.
        pdf_raw_text = _attachment_text(pdf_path)
        if _nfse_payment_instruction(pdf_raw_text):
            pix_instruction_files.add(pdf_path.name)

        if not pdf_lebianco and _has_lebianco_reference(pdf_raw_text):
            pdf_lebianco = True   # curto-circuito da FLAG (a leitura acima ja aconteceu)
        if not le_blanc_ref and _has_le_blanc_reference(pdf_raw_text, pdf_path.name):
            le_blanc_ref = True   # reusa o texto ja lido — sem I/O extra

        # ONDA 3 — documento fiscal (CT-e/NF-e/CF-e/NFC-e) pela chave de acesso.
        # AQUI, no Passo 1, e nao nos 7 pontos de `skipped_nonpayable` do Passo 2: e um ponto
        # UNICO, cobre o documento mesmo quando a linha VIRA conta (o boleto de transporte que
        # traz junto a chave do CT-e, hoje perdida) e nao depende da regra de negocio, que pode
        # mudar sem que o registro fiscal deixe de ser desejavel.
        # ANTES do run_extraction de proposito: assim a chave e capturada mesmo quando a
        # extracao falha por indisponibilidade da Claude API.
        _register_fiscal_documents(ctrl, pdf_raw_text, pdf_path.name, err_ctx)

        csv_path, extract_err = run_extraction(pdf_path, pdf_passwords)
        if not csv_path:
            # O MOTIVO vai na mensagem (é o que /erros mostra na linha), não só no payload:
            # "não gerou CSV" é igual para PDF ilegível, resposta truncada e documento
            # recusado pela API, e é o motivo que diz o que fazer.
            ctrl.register_error(
                {**err_ctx, "source_file": pdf_path.name},
                "extracao_falhou",
                f"extract_pdf nao gerou CSV para {pdf_path.name}"
                + (f" — {extract_err}" if extract_err else ""),
                raw_payload={"source_file": pdf_path.name, "detalhe": extract_err},
            )
            continue
        if extract_err:
            # Extração PARCIAL: o CSV existe, mas parte do documento falhou (ex.: uma página
            # do carnê). As contas lidas seguem; a parte perdida deixa de ser silenciosa.
            ctrl.register_error(
                {**err_ctx, "source_file": pdf_path.name},
                "extracao_falhou",
                f"Extração parcial de {pdf_path.name} — {extract_err}",
                raw_payload={"source_file": pdf_path.name, "detalhe": extract_err,
                             "parcial": True},
            )

        rows = read_extracted_rows(csv_path)
        tolerated = 0
        for row in rows:
            # Falha de API na extracao: registra erro_api e interrompe o run com
            # seguranca (sem gravar conta, sem fallback regex silencioso).
            if (row.get("extraction_source") or "").strip().lower() == "erro_api":
                if tolerate_api_failure:
                    # QUARENTENA: este e-mail falhou repetidas vezes com a API SAUDÁVEL — a
                    # falha é DESTE anexo. Vira erro do anexo e o laço segue para os demais,
                    # em vez de o e-mail inteiro ficar preso (e o boleto ao lado, sem conta).
                    ctrl.register_error(
                        {**err_ctx, "source_file": row.get("source_file")},
                        "extracao_falhou",
                        f"API recusou {row.get('source_file') or pdf_path.name} repetidas vezes "
                        f"com a API saudável — anexo não extraído. "
                        f"{row.get('processing_notes') or ''}".strip(),
                        raw_payload=row,
                    )
                    tolerated += 1
                    continue
                # Uma linha por e-mail, não uma por run: o mesmo e-mail volta a cada 5 min
                # enquanto a API estiver fora (83 linhas idênticas em 2026-09-29).
                if not ctrl.has_error(err_ctx.get("message_id"), API_ERROR_TYPE):
                    ctrl.register_error(
                        {**err_ctx, "source_file": row.get("source_file")},
                        API_ERROR_TYPE,
                        row.get("processing_notes")
                        or "API Anthropic indisponível (crédito/auth/limite)",
                        raw_payload=row,
                    )
                raise ApiUnavailableError(
                    row.get("processing_notes") or "API Anthropic indisponível"
                )
            pending.append(row)
        # 🔴 CSV que só trouxe falha de API tolerada NÃO conta como extraído: senão o e-mail
        # sairia `extraído` com zero contas (`status_for_result` lê `csv_generated`).
        if not (tolerated and tolerated == len(rows)):
            csvs_ok.append(csv_path)

    # Regra FATURA + BOLETO (multi-anexo): quando ALGUM anexo do e-mail traz um
    # BOLETO REAL (linha digitavel valida), a fatura/relatorio do MESMO debito e
    # ignorada ("o boleto sempre vence"). Sozinha (sem boleto), a fatura e extraida.
    # O sinal e o CODIGO DE BARRAS + o VALOR: o descarte so vale para a linha SEM
    # boleto proprio cujo valor COINCIDE com um boleto real (mesmo debito). Uma linha
    # de valor DISTINTO e outra divida e e mantida mesmo sem barcode — cobre o 2o
    # boleto ESCANEADO cujo Vision nao leu a linha digitavel (caso LMED, valores
    # 2476,55 x 1166,67). Antes, bastava existir 1 boleto real p/ descartar QUALQUER
    # linha sem barcode, perdendo o 2o boleto silenciosamente.
    # Releitura de um e-mail ja retido: uma guia federal que volte SEM codigo (leitura visual
    # que nao o transcreveu) nao pode nascer conta.
    held_earlier = _held_before(ctrl, message_id)
    # Guia federal retida nao conta como boleto real: ela nao pode fazer descartar a fatura
    # ou o extrato que a acompanhe.
    trusted = [r for r in pending if not _is_held_attachment_row(
        r, build_financial_payload(r, message_id, subject=err_ctx.get("subject")), held_earlier)]
    has_real_boleto = _email_has_real_boleto(trusted)
    real_boleto_amounts = _real_boleto_amounts(trusted) if has_real_boleto else set()
    # Identidade bancaria dos boletos reais — base da isencao de CARNE (ver _has_own_bank_title).
    real_boleto_nossos = _real_boleto_nosso_numeros(trusted) if has_real_boleto else set()

    # Seguradora (assunto com seguro/seguradora/apolice): so o boleto com linha digitavel
    # valida vira conta. Calculado uma vez — o assunto e o mesmo para todas as linhas.
    insurance_ctx = _is_insurance_context(email_rec.get("subject") if email_rec else None)
    # 🔴 E-mail que sempre gera conta: as regras de "documento nao pagavel" nao descartam a linha.
    forced_account = _forces_account(err_ctx.get("subject"), err_ctx.get("sender_email"), body_text)

    if (route_body_when_no_instrument and email_rec is not None
            and attachment_sizes
            and _body_wins_over_attachments(pending, body_text, email_rec, pix_instruction_files)):
        log.info("    [PEDIDO-INTERNO] anexo sem meio de pagamento — a conta sai do corpo")
        # Do Passo 1 para o caminho do corpo. Chaves efemeras: register() so grava colunas nomeadas.
        email_rec[_BODY_ROUTE_ATTACHMENTS_KEY] = dict(attachment_sizes)
        email_rec[_BODY_ROUTE_LEBIANCO_KEY] = pdf_lebianco
        email_rec[_BODY_ROUTE_LE_BLANC_KEY] = le_blanc_ref
        return csvs_ok, 0, False, False

    # ------------------------------------------------------------------
    # Passo 2 — grava as contas
    # ------------------------------------------------------------------
    for row in pending:
        dtype = (row.get("document_type") or "").strip().lower()
        if dtype in SKIP_ACCOUNT_TYPES:
            # NF-e/NFS-e sao documentos FISCAIS que, sozinhos, nao geram conta a pagar
            # (SKIP_ACCOUNT_TYPES). EXCECAO — documento COMBINADO na MESMA linha: alguns
            # prestadores (planos de saude, telecom) emitem NFS-e + BOLETO no MESMO PDF
            # (ex.: Amil "e-Faturamento" — cabecalho NFS-e no topo + ficha de compensacao
            # com linha digitavel abaixo). O extrator ve o cabecalho fiscal e rotula 'nfse',
            # mas a linha traz um BOLETO PAGAVEL (linha digitavel valida) — o pagavel
            # vence. Re-rotula 'boleto' e NAO pula, senao a conta a pagar era descartada
            # silenciosamente e o e-mail virava 'ignorado' (caso real: contas 1045/1046,
            # Amil R$ 7.217,91). NAO afeta a NF-e/NFS-e PURA (sem barcode), que segue
            # pulada; nem o caso multi-anexo com uma NFS-e separada sem boleto proprio.
            if _is_boleto_barcode(row.get("barcode")):
                log.info("    NF-e/NFS-e COM boleto pagavel — re-rotulado 'boleto' "
                         "(documento fiscal + ficha de compensacao no mesmo arquivo)")
                row["document_type"] = "boleto"
                dtype = "boleto"
            elif _nfse_is_own_charge(row, pix_instruction_files, has_real_boleto):
                # 2a EXCECAO — NFS-e que E a cobranca (instrucao PIX no proprio documento, sem
                # boleto no e-mail). Mantem o tipo 'nfse' (convencao das contas manuais 559,
                # 1134, 1402, 1668) e segue o fluxo normal: valor, fornecedor e dedup.
                log.info("    NFS-e com instrucao de pagamento PIX e sem boleto no e-mail — "
                         f"gera conta ({row.get('source_file')})")
                _mark_nfse_own_charge(row)
            elif forced_account:
                log.info(f"    {dtype.upper()} em e-mail que sempre gera conta — mantido "
                         f"({row.get('source_file')})")
            else:
                log.info(f"    {dtype.upper()} ignorado — nao gera conta a pagar")
                skipped_nonpayable += 1
                continue

        gmid    = message_id if acc_index == 0 else f"{message_id}#{acc_index}"
        payload = build_financial_payload(row, gmid, received_at=err_ctx.get("received_at"),
                                          subject=err_ctx.get("subject"))
        # Remetente do e-mail: a RPC de fornecedor o usa e anexa ao cadastro que resolveu.
        payload["sender_email"] = err_ctx.get("sender_email")
        payload["subject"]      = err_ctx.get("subject")  # exibido/buscado em /consulta (migration 025)
        ctx     = {**err_ctx, "source_file": row.get("source_file")}

        # Cedente do boleto (fatura SSW de transporte): sobrepõe o fornecedor extraído
        # SÓ quando a linha É um boleto real (linha digitável válida) — o cedente do corpo
        # é o credor autoritativo; o emitente do CT-e agregado é a transportadora
        # subcontratada. Degrada sozinho quando o corpo não nomeia o cedente (None/None).
        ssw_aplicado = False
        if (ssw_cedente_cnpj or ssw_cedente_name) and _is_boleto_barcode(payload.get("barcode")):
            if ssw_cedente_cnpj:
                payload["supplier_cnpj"] = ssw_cedente_cnpj
            if ssw_cedente_name:
                payload["supplier_name"] = ssw_cedente_name
            payload.pop("supplier_cpf", None)  # cedente PJ — descarta CPF do emitente
            ssw_aplicado = True
            log.info("    [CEDENTE-SSW] fornecedor do boleto pelo cedente do corpo: "
                     f"{ssw_cedente_name!r} / {ssw_cedente_cnpj}")

        # Fornecedor ROTULADO no corpo (nome + CNPJ/CPF juntos) sobrepoe o nome que o
        # anexo trouxe SEM identificador forte. A condicao e o coracao da regra: com
        # CNPJ/CPF proprios, o ANEXO manda (nao regride boleto/nota, que sempre os traz);
        # sem eles, o nome do anexo e um palpite e o par rotulado do corpo e melhor.
        #
        # `not ssw_aplicado` NAO e redundante (achado da autorrevisao): quando o unico CNPJ
        # do corpo SSW e o da PROPRIA empresa, _ssw_cedente_from_body devolve o cedente
        # so com NOME — e a linha fica sem identificador forte, deixando este override
        # sobrepor o cedente que a guarda SSW acabou de gravar. O CEDENTE do boleto e o
        # credor autoritativo daquela fatura; nada no corpo o supera.
        if ((body_sup_cnpj or body_sup_cpf)
                and not ssw_aplicado
                and not _payload_has_strong_supplier_id(payload)):
            payload["supplier_name"] = body_sup_name
            # Exclusivos: gravar os dois faria a RPC casar por CNPJ e deixar um CPF
            # orfao no cadastro. Prioriza o CNPJ (PJ), como no override SSW.
            if body_sup_cnpj:
                payload["supplier_cnpj"] = body_sup_cnpj
                payload.pop("supplier_cpf", None)
            else:
                payload["supplier_cpf"] = body_sup_cpf
                payload.pop("supplier_cnpj", None)
            log.info("    [FORNECEDOR-CORPO] anexo sem CNPJ/CPF — fornecedor pelo rotulo "
                     f"do corpo: {body_sup_name!r} / {body_sup_cnpj or body_sup_cpf}")

        # CT-e / transporte SEM boleto NAO gera conta a pagar (regra 1): o CT-e e
        # documento fiscal; so o boleto de frete e pagavel. supplier_name ainda
        # existe no payload aqui (removido so em _finalize_supplier). Um boleto de
        # transporte ja foi rotulado 'cte' em build_financial_payload e TEM barcode
        # de boleto — logo NAO cai aqui.
        if (not forced_account
                and _is_transport_context(err_ctx.get("subject"), payload.get("supplier_name"),
                                          payload.get("document_type"))
                and not _is_boleto_barcode(payload.get("barcode"))):
            log.info("    CT-e/transporte sem boleto ignorado — nao gera conta a pagar")
            skipped_nonpayable += 1
            continue

        # Fatura/relatorio acompanhando um BOLETO no mesmo e-mail → ignorado (regra
        # fatura+boleto). So descarta a linha SEM boleto proprio cujo VALOR coincide
        # com um boleto real do e-mail (mesmo debito). Linha de valor DISTINTO e outra
        # divida → mantida mesmo sem barcode (2o boleto escaneado sem linha digitavel).
        # 🔴 ISENCAO DE CARNE: linha com NOSSO NUMERO proprio e distinto e um TITULO, nao a
        # fatura do mesmo debito (ver _has_own_bank_title). Num carne as parcelas tem valor
        # IDENTICO, entao a guarda de valor sozinha as apagava — 6 boletos, R$ 150.552,00.
        if (not _is_boleto_barcode(payload.get("barcode"))
                and _amount_key(payload.get("amount")) in real_boleto_amounts
                and not _has_own_bank_title(row, real_boleto_nossos)):
            log.info(
                f"    Fatura/relatorio ignorado — mesmo valor de um boleto no e-mail "
                f"({row.get('source_file')})"
            )
            # Sem dead-man switch AQUI, de propósito: o que chega a este ponto já foi filtrado
            # por `_has_own_bank_title`, então o switch seria inalcançável — ver a docstring de
            # `_warn_discarded_payable`. Nesta regra o pagável é PRESERVADO, não reportado.
            skipped_nonpayable += 1
            continue

        # Extrato/demonstrativo/relatorio acompanhando um BOLETO no mesmo e-mail →
        # ignorado. Complementa a guarda de valor acima: o extrato descreve o MESMO
        # debito de forma agregada e seu valor pode DIFERIR do boleto (bruto x liquido),
        # escapando de real_boleto_amounts. So dispara com boleto real presente e para a
        # linha SEM barcode reconhecida como extrato/relatorio; um 2o boleto ESCANEADO
        # (caso LMED) nao casa esses termos e e mantido. Origem: Correios id 605
        # (Extrato_sintetico) x boleto id 606, valores 5295,58 x 5158,34.
        # 🔴 MESMA ISENCAO DA REGRA DE VALOR, e aqui ela e ainda mais necessaria:
        # `_is_statement_document` so olha NOME DE ARQUIVO e DESCRICAO, e se protege sozinha
        # apenas enquanto a linha tem barcode (`if _is_boleto_barcode(...): return False`).
        # Desde que o caminho visual passou a DESCARTAR o codigo refutado pelo DV, essa
        # protecao caiu justamente para o boleto escaneado: um PDF chamado
        # "relatorio_cobranca.pdf" ou descrito como "demonstrativo" perderia o codigo e, sem a
        # isencao, seria tratado como extrato — pagavel real apagado por causa do NOME do
        # arquivo. Titulo proprio (nosso numero distinto ou codigo descartado) prova que a
        # linha e um pagavel; extrato de verdade nao tem nenhum dos dois (caso Correios id
        # 605: sem nosso numero, sem codigo — segue descartado).
        if (has_real_boleto and _is_statement_document(row)
                and not _has_own_bank_title(row, real_boleto_nossos)):
            log.info(
                f"    Extrato/relatorio ignorado — acompanha um boleto no e-mail "
                f"({row.get('source_file')})"
            )
            skipped_nonpayable += 1
            continue

        # SEGURADORA: so pagavel com linha digitavel valida vira conta. Uma condicao
        # cobre as DUAS metades da regra:
        #   - e-mail COM boleto (kit digital SURA = boleto + "conjunto faturamento"):
        #     o boleto grava e a FATURA que vem junto cai aqui — sem conta duplicada.
        #     A guarda de valor acima nao a pegaria: fatura e boleto tem valores
        #     diferentes (premio total x parcela).
        #   - e-mail SEM boleto nenhum: todas as linhas caem aqui, payable_attempts
        #     fica 0 → nonpayable_only=True → status 'ignorado' (nao 'falha').
        # Fica ACIMA de payable_attempts += 1 justamente para nao contar como tentativa
        # de pagavel (e o que diferencia 'ignorado' de 'falha' em status_for_result).
        if insurance_ctx and not forced_account and not _is_boleto_barcode(payload.get("barcode")):
            log.info(
                f"    Documento de seguradora sem boleto valido ignorado "
                f"({row.get('source_file')})"
            )
            _warn_discarded_payable(ctrl, ctx, row, real_boleto_nossos,
                                    "seguradora sem linha digitavel valida")
            skipped_nonpayable += 1
            continue

        # Baixa/cancelamento de RECEBIVEL proprio (relatorio de titulos que a empresa
        # EMITIU, ex.: "RES: COBRANCA OTIMOTEX TECIDO") NAO e conta a pagar → ignorado, sem logar
        # 'sem_fornecedor'. Roda antes das validacoes (o documento nao tem fornecedor
        # justamente por nao ser uma conta a pagar).
        # 🔴 Com a marca, process_message ja liberou a conversa (honorarios): o assunto nao pode
        # descartar aqui a linha que ela liberou. A descricao continua valendo.
        thread_cleared = bool(email_rec and email_rec.get(_OWN_THREAD_CLEARED_KEY))
        if _is_receivable_notice(None if (thread_cleared or forced_account)
                                 else err_ctx.get("subject"),
                                 row.get("description")):
            log.info("    Baixa/cobranca de recebivel proprio ignorada — nao gera conta a pagar")
            skipped_nonpayable += 1
            continue

        # Conteudo visual sem valor que nao e conta a pagar: imagem de assinatura/logo
        # de e-mail (image001.png) ou apresentacao/proposta de marketing (Vision) →
        # ignorado, sem logar 'sem_valor'.
        if _is_nonpayable_visual(row):
            log.info(f"    Conteudo nao-pagavel (assinatura/marketing) ignorado — {row.get('source_file')}")
            skipped_nonpayable += 1
            continue

        payable_attempts += 1

        # 🔴 ANTES de resolver o fornecedor: a RPC anexaria o remetente ao cadastro. Conta como
        # tentativa de pagavel e consome o sufixo #N, que e posicional.
        if _is_held_attachment_row(row, payload, held_earlier):
            _hold_suspect_guide(ctrl, ctx, email_rec, row)
            acc_index += 1
            continue

        # Validacao 1: valor ausente ou zero
        if not payload.get("amount"):
            if note_decorative_images and email_rec is not None and _is_empty_image_row(row):
                # Imagem vazia de dado financeiro: decoração (assinatura/banner) SE outro anexo
                # responder pelo pagável — o que só se sabe depois do laço. Decisão adiada.
                # 🔴 `payable_attempts` e `acc_index` seguem EXATAMENTE como antes: o sufixo
                # `#N` do gmail_message_id é posicional, e pular este incremento deslocaria o
                # id das contas seguintes do mesmo e-mail.
                empty_images.append((ctx, row))
            else:
                ctrl.register_error(
                    ctx, "sem_valor",
                    f"Valor ausente ou zero — {row.get('source_file')}",
                    raw_payload=row
                )
            acc_index += 1
            continue

        # Validacao 2: fornecedor nao identificado por NENHUMA chave.
        # Alem de CNPJ/CPF/nome extraidos do PDF, sao chaves validas: o e-mail
        # do remetente (a RPC casa por email/2/3/4 ou cria o fornecedor), o
        # ASSUNTO (favorecido de e-mail interno de pagamento) e, em ultimo
        # recurso, o PAGADOR (payer_name/payer_cnpj). So rejeita quando NAO ha
        # identificador algum — _finalize_supplier tenta todas essas formas.
        # Guia de IMPOSTO tambem passa: mesmo sem nome/CNPJ/CPF/e-mail/assunto/
        # pagador, _finalize_supplier lanca a conta sob a OTIMOTEX (sk=1).
        if not any([payload.get("supplier_cnpj"),
                    payload.get("supplier_cpf"),
                    payload.get("supplier_name"),
                    payload.get("sender_email"),
                    _supplier_name_from_subject(payload.get("subject")),
                    payload.get("payer_name"),
                    payload.get("payer_cnpj"),
                    _is_tax_document(payload.get("document_type"))]):
            ctrl.register_error(
                ctx, "sem_fornecedor",
                f"CNPJ, CPF, nome e e-mail do fornecedor ausentes — {row.get('source_file')}",
                raw_payload=row
            )
            acc_index += 1
            continue

        # Resolve o fornecedor (RPC) → grava sk_supplier e remove as colunas
        # denormalizadas do payload. Roda APOS a validacao sem_fornecedor (que
        # usa os campos brutos) e ANTES da dedup (que casa por sk_supplier).
        # 🔴 `body_text` E' OBRIGATORIO AQUI — e' o que habilita o fallback 1b
        # (e-mail do remetente original encaminhado) no caminho de ANEXO. Sem ele a
        # chamada COMPILA e o fallback fica MORTO em producao, sem sintoma nenhum.
        # 🔴 Fornecedor LE BLANC capturado AQUI, antes do finalize (que remove
        # supplier_name/supplier_cnpj) e depois dos overrides SSW/corpo acima.
        row_le_blanc = le_blanc_ref or _le_blanc_supplier_signal(payload)
        if not _finalize_supplier(ctrl, payload, body_text):
            motivo = payload.get(SUPPLIER_ERROR_KEY)
            ctrl.register_error(
                ctx, "db_erro",
                f"Falha ao resolver fornecedor — {row.get('source_file')}"
                + (f" — {motivo}" if motivo else ""),
                raw_payload=row
            )
            acc_index += 1
            continue

        # Classificacao contabil FORCADA por tipo de documento (IRRF/DUIMP/ICMS Importacao/
        # transporte) — sobrepoe o default do fornecedor e, quando a regra pede, faz write-back
        # no supplier (exceto OTIMOTEX). Roda apos finalize (sk/cc/ca ja setados), antes da dedup.
        apply_forced_classification(ctrl, payload)

        # Empresa pagadora (LE BLANC -> ester -> LEBIANCO -> OTIMOTEX). Aqui (e nao so na
        # rede do register_financial) porque este e o unico ponto com body_text + as flags do
        # anexo em escopo. Roda DEPOIS de _finalize_supplier, que ja removeu supplier_name/cnpj
        # do payload — por isso o fornecedor LE BLANC chega pela flag row_le_blanc; o
        # fornecedor LEBIANCO segue sem classificar (pode haver conta da OTIMOTEX cujo
        # fornecedor e a LEBIANCO).
        apply_sk_company(payload, body_text=body_text, pdf_lebianco=pdf_lebianco,
                         le_blanc=row_le_blanc)

        # Write-back de contato (chave PIX / telefone / WhatsApp) detectado no texto
        # do e-mail para o cadastro do fornecedor. Best-effort, nao toca no payload.
        apply_contact_writeback(ctrl, payload)

        # Dedup de conteudo: o mesmo documento ja gravado por outro e-mail
        # (remetente reenvia o mesmo boleto/guia, com Message-ID diferente).
        # Reemissao com vencimento mais novo (mesma guia) → ATUALIZA a conta
        # existente para o vencimento/boleto atual, em vez de duplicar ou
        # manter dados de pagamento vencidos. Roda ANTES da uniquificacao do
        # invoice_number para nao gravar duplicata.
        dup = ctrl.find_financial_duplicate(payload)
        # 🔴 Conta QUITADA + vencimento posterior = divida SEGUINTE, nunca reemissao — senao a
        # reemissao abaixo reescreveria a conta paga e o boleto novo nasceria "pago" (conta 417).
        # A busca e REFEITA com o veto, nao abandonada: a conta legitima da mesma divida (ex.:
        # a do corpo, sem barcode) so aparece nas impressoes seguintes.
        if dup and _dup_is_settled_earlier_debt(dup, payload):
            settled = dup
            dup = ctrl.find_financial_duplicate(payload, skip_settled=True)
            log.warning(
                f"    [DEDUP-QUITADA] conta {settled.get('id')} esta quitada (venc. "
                f"{settled.get('due_date')}) e o documento vence em {payload.get('due_date')} — "
                + (f"casa a conta {dup.get('id')} da mesma divida" if dup
                   else "divida nova, grava conta propria")
                + f" ({row.get('source_file')})"
            )
            if not dup:
                note = SETTLED_DUP_NOTE.format(dup_id=settled.get("id"),
                                               old_due=settled.get("due_date"))
                prev = payload.get("processing_notes")
                payload["processing_notes"] = f"{prev} | {note}" if prev else note
        if dup:
            new_due = payload.get("due_date")
            old_due = dup.get("due_date")
            new_barcode = (payload.get("barcode") or "").strip() or None
            # 🔴 Os dois patches abaixo gravam a data/boleto do DOCUMENTO: a marca de vencimento
            # presumido da conta do corpo sai junto, senao um lembrete posterior moveria um
            # vencimento lido (apply_due_date_reminder). Nota sem a marca nao e tocada.
            dup_notes = dup.get("processing_notes")
            unpresumed = ({"processing_notes": _without_due_date_markers(dup_notes)}
                          if _has_presumed_due_marker(dup_notes) else {})
            # 🔴 Vencimento fixado e o dia em que o e-mail chegou, nao uma data do documento:
            # reencaminhar o mesmo boleto nao e reemissao e reescreveria ate conta paga.
            same_fixed_doc = (payload.get(DUE_DATE_FIXED_KEY)
                              and (not new_barcode
                                   or new_barcode == (dup.get("barcode") or "").strip()))
            # ISO 'YYYY-MM-DD' compara corretamente como string.
            if (new_due and not same_fixed_doc and not _is_factor_echo(dup, payload)
                    and (not old_due or str(new_due) > str(old_due))):
                ctrl.update_financial(dup["id"], {
                    "due_date":       new_due,
                    "barcode":        new_barcode,
                    "amount_charged": payload.get("amount_charged"),
                    "fine_interest":  payload.get("fine_interest"),
                    "other_additions": payload.get("other_additions"),
                    **unpresumed,
                }, nullable=tuple(unpresumed))
                log.info(
                    f"    [REEMISSAO] mesma guia — conta atualizada p/ vencimento "
                    f"{new_due} ({row.get('source_file')})"
                )
            elif new_barcode and not (dup.get("barcode") or "").strip():
                # A conta existente (corpo/notificacao) NAO tem linha digitavel e o
                # novo documento e um BOLETO da MESMA divida: grava o barcode/boleto
                # na conta sobrevivente, mesmo com vencimento igual/mais antigo — o
                # boleto sempre vence o corpo. Fecha o gap cross-e-mail sem duplicar.
                ctrl.update_financial(dup["id"], {
                    "barcode":        new_barcode,
                    "amount_charged": payload.get("amount_charged"),
                    "fine_interest":  payload.get("fine_interest"),
                    "other_additions": payload.get("other_additions"),
                    **unpresumed,
                }, nullable=tuple(unpresumed))
                log.info(
                    f"    [DUP-DOC] boleto enriquece conta existente com código de "
                    f"barras ({row.get('source_file')})"
                )
            else:
                log.info(
                    f"    [DUP-DOC] reemissão igual/mais antiga — mantido "
                    f"({row.get('source_file')})"
                )
            # Vincula o anexo deduplicado a conta EXISTENTE (migration 079) — sem isto o
            # boleto recem-chegado fica so no Storage (upload do Passo 1), sem linha em
            # financial_account_attachment, e a conta que ele deduplicou (ex.: lancada
            # manualmente antes do e-mail chegar) segue sem nenhum comprovante anexado,
            # em silencio: nenhum erro, nenhum status distinto — so um anexo ausente que
            # ninguem nota ate precisar dele. Mesma chamada do caminho de conta NOVA
            # (idempotente por on_conflict=account_id,storage_key); nao usar
            # payload.get("created_by") sozinho pelo mesmo motivo de la — o dict aqui
            # nunca o recebe, quem resolve de fato e' resolve_user.
            src = row.get("source_file")
            if src:
                ctrl.register_attachment(
                    dup["id"], src,
                    size_bytes=attachment_sizes.get(src, 0),
                    uploaded_by=payload.get("created_by") or ctrl.resolve_user(payload.get("sender_email")),
                )
            # O boleto anexado casou uma conta ja existente: o pagavel foi tratado.
            # Conta como conta do anexo → suprime o fallback do corpo (nao regredir:
            # sem isto o corpo criava conta espuria, ex.: id 510).
            dup_matches += 1
            acc_index += 1
            continue

        if payload.get("invoice_number"):
            payload["invoice_number"] = ctrl.unique_invoice_number(payload["invoice_number"])

        new_id = ctrl.register_financial(payload)
        if new_id:
            accounts_saved += 1
            # Vincula o anexo a conta recem-criada (migration 079) — so aqui ha id. O
            # upload ja ocorreu no passo 1; registrar mesmo se ele falhou mantem a tabela
            # espelhando o source_file (padrao unico com os anexos manuais). Nao-fatal.
            src = row.get("source_file")
            if src:
                # O anexo herda o DONO da conta (igual ao backfill da 079, que usou
                # created_by). NAO usar payload.get("created_by"): register_financial
                # resolve o dono numa COPIA local do payload, entao o dict daqui nunca o
                # recebe e o anexo cairia sempre no sentinela. resolve_user e cacheado,
                # entao esta chamada nao custa uma RPC extra.
                ctrl.register_attachment(
                    new_id, src,
                    size_bytes=attachment_sizes.get(src, 0),
                    uploaded_by=payload.get("created_by") or ctrl.resolve_user(payload.get("sender_email")),
                )
        else:
            ctrl.register_error(
                ctx, "db_erro",
                f"Falha ao gravar em financial_account_control — {row.get('source_file')}",
                raw_payload=row
            )
        acc_index += 1

    nonpayable_only = skipped_nonpayable > 0 and payable_attempts == 0
    # Anexo respondeu por um pagavel (conta nova OU dedup contra conta existente).
    attachment_account = accounts_saved > 0 or dup_matches > 0
    _settle_empty_images(ctrl, email_rec, empty_images, attachment_account)
    return csvs_ok, accounts_saved, nonpayable_only, attachment_account


# Resultado da extração pelo corpo (try_extract_from_body) — orienta o status do
# e-mail. Distinguir DUPLICATE de NONE é a regra de negócio que evita marcar como
# 'falha' um e-mail cujo pagável já foi registrado por outro e-mail (ex.: a
# mensagem original e seu RES:/encaminhamento).
BODY_CREATED   = "created"    # conta nova gravada            → 'recebido'
BODY_DUPLICATE = "duplicate"  # pagável duplica conta existente → 'ignorado'
BODY_NONE      = "none"       # sem pagável utilizável         → falha/notificação
BODY_IGNORED   = "ignored"    # CT-e/transporte sem boleto     → 'ignorado' (não pagável)


def try_extract_from_body(email_rec: dict, body_text: str, received_at: str,
                          message_id: str, ctrl: "SupabaseControl",
                          sender_email: str | None = None) -> str:
    """Tenta gravar uma conta extraida do corpo do e-mail (sem PDF valido).

    Retorna um de:
      BODY_CREATED   — conta NOVA gravada (chamador marca 'recebido');
      BODY_DUPLICATE — o pagavel do corpo DUPLICA uma conta ja registrada: nao
                       grava de novo, anota a referencia em email_rec['duplicate_of']
                       e o chamador marca 'ignorado' (nao e falha — a conta existe);
      BODY_NONE      — sem pagavel utilizavel (chamador segue p/ falha/notificacao);
      BODY_IGNORED   — CT-e/transporte SEM boleto: nao e conta a pagar (chamador
                       marca 'ignorado', nao 'falha').
    Anota o motivo em email_rec['notes']. O log em email_processing_errors e feito
    de forma centralizada no chamador (process_message), para TODA falha.
    """
    # Reencaminhamento interno de CONFIRMACAO DE PAGAMENTO com assunto REESCRITO: as
    # guardas do run_reader olham so o assunto RECEBIDO, entao um "pagamento Sua Fatura"
    # que encapsula um "Assunto: Confirmacao de pagamento ..." no corpo escapa e gera
    # conta. Reavalia o assunto ORIGINAL encaminhado; sendo confirmacao, nao gera conta
    # (→ 'ignorado', nao 'falha') — um comprovante de algo ja pago nunca e um pagavel.
    # So no caminho do CORPO (este e' o fallback sem anexo pagavel): um boleto real
    # anexado a uma confirmacao encaminhada nunca chega aqui e segue sendo pago.
    # NAO bloqueia 'lembrete' encaminhado (ver docstring de body_forwards_payment_
    # confirmation) — segue para a extracao normal + dedup de conteudo abaixo.
    # 🔴 E-mail com guia retida (nesta leitura ou numa anterior) nao gera conta pelo corpo: o
    # texto do mesmo golpe traz valor e vencimento. Vale tambem para os reprocessadores.
    if _held_before(ctrl, message_id):
        email_rec["notes"] = SUSPECT_GUIDE_NOTE
        return BODY_NONE

    # 🔴 E-mail que sempre gera conta: as guardas de "nao e pagavel" deste caminho nao se aplicam.
    forced_account = _forces_account(email_rec.get("subject"), sender_email, body_text)
    fwd_reason = body_forwards_payment_confirmation(body_text)
    if fwd_reason and not forced_account:
        log.info(f"    Confirmacao de pagamento encaminhada no corpo — ignorado ({fwd_reason})")
        email_rec["notes"] = fwd_reason
        return BODY_IGNORED

    # Conversa da nossa cobranca. process_message ja decidiu vendo os anexos, e a marca evita
    # refazer a decisao sem eles: honorarios citados so no PDF seriam ignorados aqui. O guard
    # continua para quem entra direto nesta funcao (scripts/reprocess_body_emails.py).
    if not email_rec.get(_OWN_THREAD_CLEARED_KEY):
        own_reason = own_collection_ignore_reason(email_rec.get("subject"), sender_email, body_text)
        if own_reason:
            log.info(f"    Conversa da cobranca propria — ignorado ({own_reason})")
            email_rec["notes"] = own_reason
            return BODY_IGNORED

    # SEGURADORA: so boleto com linha digitavel valida vira conta (regra de negocio).
    # Detectado so pelo ASSUNTO — ver o bloco de _INSURANCE_TERMS: casar pelo remetente
    # descartaria a conta 58 (Porto Seguro "Rastreador"), que hoje nasce deste caminho.
    insurance_ctx = _is_insurance_context(email_rec.get("subject"))

    payload = extract_from_email_body(body_text, received_at, message_id, sender_email,
                                      subject=email_rec.get("subject"))
    if payload is None:
        # Seguradora sem sinal financeiro no corpo → 'ignorado', nao 'falha'. E o
        # desfecho do e-mail da SURA quando o boleto por link nao pode ser baixado
        # (rede/portal fora do ar): o corpo so anuncia "Clique aqui para baixar o
        # documento", sem valor nem numero — nao ha o que revisar em /erros.
        if insurance_ctx:
            log.info("    E-mail de seguradora sem boleto valido — ignorado (nao e conta a pagar)")
            email_rec["notes"] = "E-mail de seguradora sem boleto valido em anexo/link"
            return BODY_IGNORED
        # Sem sinal financeiro (sem valor nem documento) no corpo.
        email_rec["notes"] = "Corpo sem sinal financeiro (sem valor nem documento)"
        return BODY_NONE

    # Remetente do e-mail: a RPC de fornecedor o usa e anexa ao cadastro que resolveu.
    payload["sender_email"] = sender_email
    payload["subject"]      = email_rec.get("subject")  # exibido/buscado em /consulta (migration 025)
    routed_files = email_rec.get(_BODY_ROUTE_ATTACHMENTS_KEY)
    if routed_files:
        payload["source_file"] = next(iter(routed_files))
    # 🔴 O desvio foi autorizado pelo valor do texto proprio: um "Valor total" da cadeia
    # encaminhada nao pode ser o valor gravado.
    if routed_files is not None:
        own_amount = _extract_body_amount(_text_above_forward_chain(body_text))
        if own_amount:
            payload["amount"] = payload["amount_charged"] = own_amount

    # Mesma trava do caminho de PDF: NF-e/NFS-e nao geram conta a pagar.
    # Sem isso, notificacoes de nota fiscal (ex.: NFe da Editora Globo) vazavam
    # para financial_account_control como document_type='outro'.
    dtype = (payload.get("document_type") or "").strip().lower()
    if dtype in SKIP_ACCOUNT_TYPES and not forced_account:
        log.info(f"    {dtype.upper()} (corpo do e-mail) ignorado — nao gera conta a pagar")
        email_rec["notes"] = f"{dtype.upper()} (corpo do e-mail) — nao gera conta a pagar"
        return BODY_NONE

    # CT-e / transporte SEM boleto (corpo) NAO gera conta a pagar (regra 1). O corpo
    # raramente traz linha digitavel; um boleto de transporte ja teria sido rotulado
    # 'cte' com barcode valido em extract_from_email_body → nao cai aqui.
    if (not forced_account
            and _is_transport_context(email_rec.get("subject"), payload.get("supplier_name"),
                                      payload.get("document_type"))
            and not _is_boleto_barcode(payload.get("barcode"))):
        log.info("    CT-e/transporte sem boleto (corpo) ignorado — nao gera conta a pagar")
        email_rec["notes"] = "CT-e/transporte sem boleto (corpo) — nao gera conta a pagar"
        return BODY_IGNORED

    # SEGURADORA sem boleto valido (mesma forma da guarda de transporte acima): o corpo
    # tem sinal financeiro, mas sem linha digitavel nao e um pagavel pela regra. Fica
    # DEPOIS do payload, e nao no topo da funcao, para nao descartar o caso legitimo em
    # que a propria seguradora escreve a linha digitavel no corpo — ai ha boleto valido
    # e a conta e criada normalmente.
    if insurance_ctx and not forced_account and not _is_boleto_barcode(payload.get("barcode")):
        log.info("    Seguradora sem boleto valido (corpo) ignorado — nao gera conta a pagar")
        email_rec["notes"] = "E-mail de seguradora sem boleto valido em anexo/link"
        return BODY_IGNORED

    # Mesma validacao de valor do caminho de PDF (extract_and_store_accounts):
    # sem valor nao ha conta a pagar.
    if not payload.get("amount"):
        email_rec["notes"] = "Valor ausente ou zero no corpo do e-mail"
        return BODY_NONE

    if _body_suspect_guide(payload, body_text):
        _hold_suspect_guide(ctrl, {**email_rec, "message_id": message_id}, email_rec,
                            dict(payload))
        email_rec["notes"] = SUSPECT_GUIDE_NOTE
        return BODY_NONE

    # Resolve o fornecedor (RPC) → grava sk_supplier e remove as colunas
    # denormalizadas. ANTES da dedup (que casa por sk_supplier). Falha de
    # resolucao → trata como sem pagavel utilizavel (chamador segue p/ falha).
    # 🔴 Fornecedor LE BLANC capturado ANTES do finalize, que remove supplier_name/cnpj.
    body_le_blanc = _le_blanc_supplier_signal(payload)
    if not _finalize_supplier(ctrl, payload, body_text):
        motivo = payload.get(SUPPLIER_ERROR_KEY)
        email_rec["notes"] = ("Falha ao resolver fornecedor do corpo do e-mail"
                              + (f" — {motivo}" if motivo else ""))
        return BODY_NONE

    # Classificacao contabil FORCADA por tipo de documento (IRRF/DUIMP/ICMS Importacao/
    # transporte). Passa o corpo (body_text) como texto extra alem de assunto/descricao.
    # Roda no payload base, ANTES do bloco de parcelas — os clones herdam cost_center_id/
    # chart_account_id.
    apply_forced_classification(ctrl, payload, extra_text=body_text)

    # Empresa pagadora (LE BLANC -> ester -> LEBIANCO -> OTIMOTEX) pelo assunto/corpo/
    # remetente + fornecedor LE BLANC capturado acima. No payload BASE, antes do bloco de
    # parcelas — os clones herdam sk_company via dict(payload). As flags do anexo so existem
    # no pedido interno desviado: sem elas, a mencao que so o anexo faz mudaria a empresa.
    apply_sk_company(payload, body_text=body_text,
                     pdf_lebianco=bool(email_rec.get(_BODY_ROUTE_LEBIANCO_KEY)),
                     le_blanc=body_le_blanc or bool(email_rec.get(_BODY_ROUTE_LE_BLANC_KEY)))

    # Write-back de contato (chave PIX / telefone / WhatsApp) do corpo do e-mail para
    # o cadastro do fornecedor. Best-effort, nao toca no payload. Roda no payload base,
    # antes do bloco de parcelas (o fornecedor ja esta resolvido e e o mesmo dos clones).
    apply_contact_writeback(ctrl, payload, extra_text=body_text)

    # MÚLTIPLOS boletos no corpo (tabela de parcelas com documentos/vencimentos
    # diferentes): cria UMA conta por boleto — NUNCA uma conta somada com o total
    # (regra de negócio). Reusa o fornecedor já resolvido (payload base) e sobrescreve
    # nº do documento (doc/parcela), valor, vencimento e emissão por linha. Cada linha
    # passa pela mesma dedup de conteúdo. Sem barcode (o corpo não traz a linha
    # digitável — só o PDF; por isso o caminho de PDF descriptografado é preferível).
    # Dois layouts de tabela alimentam o MESMO caminho: com parcela/dias (OBER) e sem
    # parcela (MOVVI, tabela de faturas). O de parcelas tem precedencia — o layout de
    # 6 campos e mais especifico e ja e o coberto historicamente.
    installments = _extract_body_installments(body_text) or _extract_body_invoice_table(body_text)
    if len(installments) >= 2:
        created = dups = 0
        for inst in installments:
            row = dict(payload)
            num = f"{inst['doc']}/{inst['parcela']}" if inst.get("parcela") else inst["doc"]
            row["invoice_number"] = num
            row["amount"]   = inst["amount"]
            if inst["due_date"] and not row.get(DUE_DATE_FIXED_KEY):
                row["due_date"] = inst["due_date"]
                # A linha declara o proprio vencimento: deixa de ser presumido.
                row["processing_notes"] = _without_due_date_markers(row.get("processing_notes"))
            if inst.get("issue_date"):
                row["issue_date"] = inst["issue_date"]
            # Barcode POR LINHA (so a tabela de faturas o traz — a chave nem existe
            # nas parcelas, que ficam com o do payload base). Sem isto todas as
            # linhas herdariam o boleto da PRIMEIRA e colidiriam na dedup por codigo
            # de barras (impressao 1), perdendo titulos em silencio.
            if "barcode" in inst:
                row["barcode"] = inst["barcode"]
            if ctrl.find_financial_duplicate(row):
                dups += 1
                continue
            row["invoice_number"] = ctrl.unique_invoice_number(num)
            new_id = ctrl.register_financial(row)
            if new_id:
                created += 1
                email_rec.setdefault(_BODY_ACCOUNT_IDS_KEY, []).append(new_id)
        if created:
            email_rec["notes"] = f"{created} conta(s) (parcelas) extraída(s) do corpo do e-mail"
            return BODY_CREATED
        if dups:
            email_rec["notes"] = "Parcelas do corpo já registradas (duplicata)"
            return BODY_DUPLICATE
        # Nenhuma criada nem duplicada → cai para o caminho de conta única abaixo.

    # Dedup de conteudo: o MESMO pagavel ja registrado por outro e-mail (a
    # mensagem original e seu RES:/encaminhamento, p.ex.). NAO e falha — a conta
    # existe; sinaliza para o e-mail virar 'ignorado' (duplicata), nao 'falha'.
    dup = ctrl.find_financial_duplicate(payload)
    if dup:
        dup_id = dup.get("id")
        log.info(f"    [DUP-DOC] conta do corpo já registrada (id {dup_id}) — e-mail será 'ignorado'")
        email_rec["notes"] = f"Duplicata — conta já registrada (id {dup_id})"
        email_rec["duplicate_of"] = dup_id
        return BODY_DUPLICATE

    if payload.get("invoice_number"):
        payload["invoice_number"] = ctrl.unique_invoice_number(payload["invoice_number"])

    new_id = ctrl.register_financial(payload)
    if new_id:
        email_rec.setdefault(_BODY_ACCOUNT_IDS_KEY, []).append(new_id)
        log.info("    Conta extraída do corpo do e-mail e gravada em financial_account_control")
        return BODY_CREATED

    email_rec["notes"] = "Falha ao gravar conta extraida do corpo do e-mail"
    return BODY_NONE


def _link_routed_attachments(ctrl, rec: dict, sender_email: "str | None") -> None:
    """Vincula TODOS os arquivos do pedido interno desviado a conta criada (ou a que ele
    duplicou). 🔴 Parte dos arquivos, nao das linhas: na 2227 uma das duas fotos nao gerou linha e
    ficou no Storage sem vinculo. Nao-fatal como os demais vinculos: a conta ja esta gravada."""
    account_ids = rec.get(_BODY_ACCOUNT_IDS_KEY) or (
        [rec["duplicate_of"]] if rec.get("duplicate_of") else [])
    for account_id in account_ids:
        for file_name, size_bytes in rec[_BODY_ROUTE_ATTACHMENTS_KEY].items():
            ctrl.register_attachment(account_id, file_name, size_bytes=size_bytes,
                                     uploaded_by=ctrl.resolve_user(sender_email))


# ---------------------------------------------------------------------------
# Regra ALURA — e-mail mensal com NF de produto (DANFE) + NF de servico (NFS-e)
# ---------------------------------------------------------------------------
# Caso real: e-mails 3791/3792 (o MESMO e-mail enviado 2x em 2 s). Cada nota vira UMA conta, ja
# PAGA, no cadastro da Alura. O pipeline normal as descarta (SKIP_ACCOUNT_TYPES) e o e-mail ia a
# 'ignorado'; por isso esta regra e um FALLBACK: so roda quando as regras normais NAO geraram conta
# nem duplicata (ver o gate em process_message). Nao toca em `_forces_account`.
#
# 🔴 Nada e inventado: cada valor vem do TEXTO do documento e e conferido contra uma 2a fonte (ver
# `alura_fiscal`). A NFS-e nao vem anexada — o e-mail so cita um link, e o PDF e buscado na
# prefeitura. Sem ele a conta da NFS-e NAO nasce (a da NF de produto nasce) e o motivo vai a /erros.
ALURA_NONE    = "none"      # a regra nao se aplica a este e-mail (nao e da Alura / remetente nao autorizado)
ALURA_HANDLED = "handled"   # >= 1 conta gravada OU todas as notas lidas ja existiam
ALURA_FAILED  = "failed"    # a regra se aplicava e nada foi gravado (motivo em /erros)
ALURA_ERROR_TYPE = "falha_processamento"
ALURA_FETCH_ATTEMPTS = 3
ALURA_FETCH_BACKOFF  = 2.0   # segundos * tentativa
ALURA_NFSE_ID_SUFFIX = 1     # NF de produto: message_id; NF de servico: message_id#1 (posicao FIXA por tipo)


def _alura_ref_date(received_at: "str | None"):
    """Dia do e-mail (date) ou None — usado so para recusar emissao futura."""
    try:
        return datetime.strptime((received_at or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _alura_read_danfe(mod, saved_pdfs: list, info: dict, ref_date):
    """(dados, pdf) do DANFE entre os anexos/links baixados; (None, None) se nenhum confere."""
    for pdf_path in saved_pdfs:
        parsed = mod.parse_danfe(_attachment_text(pdf_path), ref_date)
        if parsed and mod.same_number(parsed["invoice_number"], info["nfe_number"]):
            return parsed, pdf_path
    return None, None


def _alura_fetch_nfse(mod, info: dict, ref_date):
    """(dados, pdf) da NFS-e buscada na prefeitura; (None, motivo) quando nao foi possivel.

    Retry/backoff porque o portal da prefeitura oscila; `_fetch_url` ja barra SSRF, limita o
    tamanho e loga a falha. O arquivo local tem nome DETERMINISTICO (por numero da nota); se o
    bucket ja tiver outro conteudo nesse nome, a publicacao usa um nome com hash (nunca
    sobrescreve)."""
    pdf_url = mod.nfse_pdf_url(info.get("nfse_url"))
    if not pdf_url:
        return None, "link da NFS-e ausente ou fora do padrão da prefeitura de São Paulo"
    data = None
    for attempt in range(1, ALURA_FETCH_ATTEMPTS + 1):
        result = _fetch_url(pdf_url, timeout=30)
        if result and b"%PDF" in result[0][:32]:
            data = result[0]
            break
        if attempt < ALURA_FETCH_ATTEMPTS:
            time.sleep(ALURA_FETCH_BACKOFF * attempt)
    if data is None:
        return None, "a prefeitura não devolveu o PDF da NFS-e"
    PDF_INBOX.mkdir(parents=True, exist_ok=True)
    dest = PDF_INBOX / f"alura_nfse_{re.sub(r'[^0-9]', '', info['nfse_number'])}.pdf"
    if not _is_within_inbox(dest):
        return None, "caminho do PDF da NFS-e fora de PDF_INBOX"
    dest.write_bytes(data)
    parsed = mod.parse_nfse(_attachment_text(dest), info["nfse_number"], ref_date)
    if not parsed:
        return None, "o PDF da NFS-e não confere (prestador, número, valor ou emissão)"
    return parsed, dest


def _alura_account_payload(ctrl, sk_supplier: int, kind: dict, doc: dict, pdf_path,
                           message_id: str, received_at, subject, sender_email) -> dict:
    """Payload da conta de UMA nota: fornecedor fixo, classificacao padrao do cadastro, PAGA."""
    row = {
        "source_file": pdf_path.name, "document_type": kind["document_type"],
        "extraction_source": "pdf_text", "invoice_number": doc["invoice_number"],
        "issue_date": doc["issue_date"], "due_date": doc["issue_date"], "amount": doc["amount"],
        "payer_cnpj": doc.get("payer_cnpj"), "description": doc.get("description"),
        "processing_notes": _alura_fiscal().RULE_NOTE, "status": "pago",
    }
    gmid = message_id if kind["index"] == 0 else f"{message_id}#{kind['index']}"
    payload = build_financial_payload(row, gmid, received_at=received_at, subject=subject)
    # build_financial_payload reclassifica por assunto/fornecedor; aqui o tipo e o do DOCUMENTO.
    payload["document_type"] = kind["document_type"]
    for col in ("supplier_name", "supplier_cnpj", "supplier_cpf"):   # colunas denormalizadas
        payload.pop(col, None)
    payload.update({"sk_supplier": sk_supplier, "sender_email": sender_email, "subject": subject,
                    "status": "pago", "payment_date": doc["issue_date"]})
    cost_center_id, chart_account_id = ctrl.supplier_defaults(sk_supplier)
    if cost_center_id:
        payload["cost_center_id"] = cost_center_id
    if chart_account_id:
        payload["chart_account_id"] = chart_account_id
    return payload


def _alura_register_error(ctrl, rec: dict, message: str) -> None:
    """Falha da regra visivel em /erros e nas notas do e-mail — nunca silenciosa."""
    rec["notes"] = f"Regra ALURA: {message}"
    ctrl.register_error(rec, ALURA_ERROR_TYPE, rec["notes"],
                        raw_payload={"subject": rec.get("subject"), "regra": "alura"})


ALURA_STORED    = "stored"      # conta nova gravada
ALURA_DUPLICATE = "duplicate"   # a nota ja tinha conta


def _alura_store_document(ctrl, rec: dict, sk_supplier: int, kind: dict, doc: dict, pdf_path,
                          message_id: str, received_at, sender_email) -> str:
    """Grava a conta de UMA nota (ou reconhece que ja existe). Devolve ALURA_STORED/ALURA_DUPLICATE;
    levanta RuntimeError quando a gravacao falha (o chamador isola a nota)."""
    printed = doc["invoice_number"]
    digits = re.sub(r"\D", "", printed)
    existing = ctrl.find_account_by_document(
        sk_supplier, kind["document_type"], [printed, digits, digits.lstrip("0")])
    if existing:
        rec["duplicate_of"] = existing.get("id")
        log.info(f"    [ALURA] {kind['label']} {printed} ja registrada (conta {existing.get('id')})")
        return ALURA_DUPLICATE
    if kind["document_type"] == "nfse":
        # A NFS-e nao passou pelo Passo 1 de anexos. ANTES do payload: o nome pode mudar.
        pdf_path = ctrl.upload_attachment(pdf_path)
    payload = _alura_account_payload(ctrl, sk_supplier, kind, doc, pdf_path, message_id,
                                     received_at, rec.get("subject"), sender_email)
    new_id = ctrl.register_financial(payload)
    if not new_id:
        raise RuntimeError("falha ao gravar a conta")
    ctrl.register_attachment(new_id, pdf_path.name, size_bytes=pdf_path.stat().st_size,
                             uploaded_by=ctrl.resolve_user(sender_email))
    rec.setdefault(_BODY_ACCOUNT_IDS_KEY, []).append(new_id)
    log.info(f"    [ALURA] {kind['label']} {printed} gravada (conta {new_id}, paga)")
    return ALURA_STORED


def _alura_close(ctrl, rec: dict, created: int, duplicates: int, problems: "list[str]"):
    """Notas do e-mail + /erros + desfecho. A pendencia vai a /erros mesmo com a outra nota gravada."""
    summary = f"{created} conta(s) gerada(s)" + (f", {duplicates} já registrada(s)" if duplicates else "")
    handled = bool(created or duplicates)
    if problems:
        detail = "; ".join(problems)
        _alura_register_error(ctrl, rec, f"{summary}; pendente — {detail}" if handled else detail)
    elif handled:
        rec["notes"] = f"Regra ALURA: {summary}"
    return (ALURA_HANDLED, created, duplicates) if handled else (ALURA_FAILED, 0, 0)


def try_extract_alura_fiscal(rec: dict, body_text: str, sender_email: "str | None",
                             received_at: "str | None", message_id: str, ctrl,
                             saved_pdfs: list) -> "tuple[str, int, int]":
    """Regra ALURA. Devolve (desfecho, contas_criadas, notas_ja_existentes).

    NAO-FATAL para o e-mail: qualquer excecao e logada com traceback e vira ALURA_FAILED — o
    pipeline segue e o e-mail aparece em /erros em vez de derrubar o run."""
    mod = _alura_fiscal()
    info = mod.parse_email(body_text) if mod else None
    if not info:
        return ALURA_NONE, 0, 0
    try:
        supplier = ctrl.find_supplier_by_cnpj(mod.ALURA_CNPJ)
        if not supplier:
            # None = não cadastrado OU consulta indisponível (o método não distingue): a mensagem
            # declara as duas causas para o operador não procurar só um cadastro que existe.
            _alura_register_error(
                ctrl, rec, "fornecedor ALURA não confirmado no cadastro (por CNPJ): "
                           "não cadastrado ou consulta indisponível")
            return ALURA_FAILED, 0, 0
        # Quem encaminha precisa ser da Alura ou um e-mail do cadastro — o texto do corpo e forjavel.
        if not mod.sender_is_authorized(sender_email, supplier["emails"]):
            log.info("    [ALURA] remetente fora do cadastro do fornecedor — regra nao aplicada")
            return ALURA_NONE, 0, 0

        ref_date = _alura_ref_date(received_at)
        danfe, danfe_pdf = _alura_read_danfe(mod, saved_pdfs, info, ref_date)
        nfse, nfse_pdf = _alura_fetch_nfse(mod, info, ref_date)
        # (tipo, dados, arquivo, motivo-se-faltou). Em falha da NFS-e, `nfse_pdf` carrega o MOTIVO.
        documents = (
            ({"document_type": "nfe", "index": 0, "label": "NF de produto"}, danfe, danfe_pdf,
             "o DANFE não foi encontrado nos anexos/links ou não confere"),
            ({"document_type": "nfse", "index": ALURA_NFSE_ID_SUFFIX, "label": "NF de serviço"},
             nfse, nfse_pdf, nfse_pdf),
        )
        counts = {ALURA_STORED: 0, ALURA_DUPLICATE: 0}
        problems: list[str] = []
        for kind, doc, pdf_path, why in documents:
            if not doc:
                problems.append(f"{kind['label']}: {why}")
                continue
            # Por nota: a falha de UMA nao pode descartar a conta que a OUTRA ja gravou.
            try:
                counts[_alura_store_document(ctrl, rec, supplier["sk_supplier"], kind, doc, pdf_path,
                                             message_id, received_at, sender_email)] += 1
            except Exception as e:  # noqa: BLE001 — isola a nota; traceback no log
                log.exception(f"    [ALURA] erro inesperado em {kind['label']}")
                problems.append(f"{kind['label']}: {e}" if isinstance(e, RuntimeError)
                                else f"{kind['label']}: erro inesperado ({type(e).__name__})")
    except Exception as e:  # noqa: BLE001 — fronteira da regra: o e-mail nunca deve cair por ela
        log.exception("    [ALURA] erro inesperado na regra")
        _alura_register_error(ctrl, rec, f"erro inesperado ({type(e).__name__})")
        return ALURA_FAILED, 0, 0
    return _alura_close(ctrl, rec, counts[ALURA_STORED], counts[ALURA_DUPLICATE], problems)


# ---------------------------------------------------------------------------
# Lembrete de vencimento — corrige o vencimento PRESUMIDO de uma conta existente
# ---------------------------------------------------------------------------
# Caso real (Leadster, contas 1020 e 1474): o e-mail da fatura NAO traz a data ("Confira a
# data do vencimento clicando no link"), o link leva a uma pagina (nao a um PDF) e a conta
# nascia com vencimento = emissao. A data so chega nos LEMBRETES seguintes ("Sua fatura vence
# em 10 dias na data de 27/08/2026", "Sua fatura vence hoje"), que nao geram conta. Decisao do
# usuario (2026-09-14): o lembrete ATUALIZA o vencimento da conta ja existente do fornecedor.
#
# 🔴 So conta com MARCA de vencimento presumido (ou ja confirmado por lembrete) e elegivel:
# vencimento lido do documento (rotulo, tabela, codigo de barras) nunca e sobrescrito por um
# e-mail de aviso. A marca e texto legivel porque `processing_notes` aparece como
# "Observacoes" em /consulta — o operador ve que a data e presumida.
# 🔴 Os lembretes reais NAO trazem valor: o valor filtra quando o lembrete o informa; sem ele,
# a garantia e o candidato UNICO dentro da janela da emissao. Em duvida, nada e atualizado.
DUE_DATE_PRESUMED_NOTE = "Vencimento presumido: o e-mail não informava a data"
DUE_DATE_REMINDER_NOTE = "Vencimento confirmado por lembrete do fornecedor"
_DUE_DATE_MARKERS = (DUE_DATE_PRESUMED_NOTE, DUE_DATE_REMINDER_NOTE)
_NOTES_SEPARATOR = " | "

# "vence em 10 dias na data de 27/08/2026" / "vence em 27/08/2026" / "vencera no dia ...".
# 'venceu'/'vencido' NAO casam (a fronteira apos "vence") — atraso nao anuncia vencimento.
_REMINDER_EXPLICIT_DUE_RE = re.compile(
    r"\bvence(?:ra)?\s+(?:em\s+\d{1,3}\s+dias?\s+)?(?:na\s+data\s+de|no\s+dia|em)\s+"
    r"(\d{2}/\d{2}/\d{4})\b")
# "Sua fatura vence hoje" / "vence amanha" — ancorado no DOCUMENTO para nao casar prosa solta.
_REMINDER_RELATIVE_DUE_RE = re.compile(
    r"\b(?:fatura|boleto|cobranca|titulo|mensalidade)\s+vence\s+(hoje|amanha)\b")

# Offset fixo de Brasilia: sem horario de verao desde 2019, e zoneinfo exigiria o pacote tzdata
# no Windows de producao — dependencia nova sem ganho.
_BRT = timezone(timedelta(hours=-3))
REMINDER_MAX_DAYS_AHEAD = 60        # lembrete anuncia vencimento PROXIMO; alem disso e outro assunto
REMINDER_MAX_DAYS_AFTER_ISSUE = 62  # a conta corrigida foi emitida no ciclo do vencimento anunciado
REMINDER_AMOUNT_TOLERANCE = 0.01
REMINDER_CANDIDATES_LIMIT = 200

REMINDER_UPDATE = "update"
REMINDER_ALREADY = "already"
REMINDER_NO_MATCH = "no_match"
REMINDER_AMBIGUOUS = "ambiguous"


def _notes_segments(notes) -> list[str]:
    """Segmentos de `processing_notes` (o pipeline os concatena com ' | ')."""
    return [seg.strip() for seg in str(notes or "").split(_NOTES_SEPARATOR) if seg.strip()]


def _has_presumed_due_marker(notes) -> bool:
    """True quando as notas marcam o vencimento como PRESUMIDO (ainda nao confirmado)."""
    return any(seg.startswith(DUE_DATE_PRESUMED_NOTE) for seg in _notes_segments(notes))


def _without_due_date_markers(notes) -> "str | None":
    """Notas sem os segmentos de marca de vencimento; None quando nao sobra nada."""
    kept = [seg for seg in _notes_segments(notes) if not seg.startswith(_DUE_DATE_MARKERS)]
    return _NOTES_SEPARATOR.join(kept) or None


def _notes_with_reminder_marker(notes, new_due_iso: str) -> str:
    """Troca a marca de vencimento pela de confirmacao por lembrete, preservando as demais notas.
    A marca de confirmacao so reconhece lembretes REPETIDOS da mesma data — nao autoriza nova
    mudanca (ver `select_reminder_target`); data renegociada depois disso e ajuste manual."""
    new_due_br = datetime.strptime(new_due_iso, "%Y-%m-%d").strftime("%d/%m/%Y")
    kept = _without_due_date_markers(notes)
    note = f"{DUE_DATE_REMINDER_NOTE}: {new_due_br}"
    return f"{kept}{_NOTES_SEPARATOR}{note}" if kept else note


def _iso_to_date(value):
    """'AAAA-MM-DD[...]' -> date; None quando ausente ou invalido."""
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _received_date_brt(received_at):
    """Dia de CHEGADA do e-mail em Brasilia (received_at e ISO; sem fuso = UTC, como grava
    `_received_at_from`). None quando invalido."""
    try:
        dt = datetime.fromisoformat(str(received_at or ""))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_BRT).date()


def parse_due_date_reminder(subject: str | None, body_text: str | None,
                            received_at: str | None) -> "str | None":
    """Vencimento ANUNCIADO por um lembrete, em ISO; None quando o e-mail nao anuncia um.

    Confirmacao de pagamento nunca e lembrete. Data relativa ('hoje'/'amanha') usa o dia de
    chegada em Brasilia — um e-mail das 22h30 de 26/08 (01h30 UTC de 27/08) que diz "vence
    hoje" fala de 26/08. Data fora de [chegada, chegada + REMINDER_MAX_DAYS_AHEAD] e recusada:
    lembrete anuncia vencimento FUTURO; data passada ou distante e leitura errada ou outro
    assunto, e atualizar com ela moveria o vencimento para uma data sem sentido."""
    text = _strip_accents_lower(f"{subject or ''}\n{body_text or ''}")
    if not text.strip():
        return None
    if subject_is_payment_confirmation(subject or "") or _BODY_RECEIPT_RE.search(body_text or ""):
        return None
    received = _received_date_brt(received_at)
    if received is None:
        return None
    explicit = _REMINDER_EXPLICIT_DUE_RE.search(text)
    if explicit:
        due = _iso_to_date(_br_date_to_iso(explicit.group(1)))
        if due is None:
            return None
    else:
        relative = _REMINDER_RELATIVE_DUE_RE.search(text)
        if not relative:
            return None
        due = received + timedelta(days=0 if relative.group(1) == "hoje" else 1)
    if not received <= due <= received + timedelta(days=REMINDER_MAX_DAYS_AHEAD):
        log.info(f"    [LEMBRETE] vencimento anunciado {due.isoformat()} fora da janela "
                 f"plausivel a partir de {received.isoformat()} — ignorado")
        return None
    return due.isoformat()


def _reminder_amount_matches(candidate: dict, amount) -> bool:
    """O valor do lembrete bate o cobrado OU o valor do documento (tolerancia de 1 centavo)."""
    for key in ("amount_charged", "amount"):
        try:
            if abs(float(candidate.get(key)) - float(amount)) <= REMINDER_AMOUNT_TOLERANCE:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _is_reminder_eligible(cand, new_due_d, amount) -> bool:
    """A conta PODE ser a do lembrete: a emissao cabe na janela do vencimento anunciado e, quando o
    lembrete traz valor, o valor bate.

    🔴 NAO exige marca, de proposito: uma conta com data LIDA do documento que ja vence na data
    anunciada e a prova de que o lembrete fala DELA (ALREADY) — e e isso que impede a data de ser
    aplicada a OUTRA conta, presumida, do mesmo fornecedor. Quem pode ser MOVIDA e decidido depois,
    em `select_reminder_target` (so a presumida)."""
    if not isinstance(cand, dict):
        return False
    issue = _iso_to_date(cand.get("issue_date"))
    window = timedelta(days=REMINDER_MAX_DAYS_AFTER_ISSUE)
    if issue is None or not issue <= new_due_d <= issue + window:
        return False
    return amount is None or _reminder_amount_matches(cand, amount)


def select_reminder_target(candidates, new_due: str, amount=None) -> "tuple[str, dict | None]":
    """Decide QUAL conta um lembrete corrige. Funcao pura.

    Elegivel = conta em aberto com emissao <= vencimento anunciado <= emissao +
    REMINDER_MAX_DAYS_AFTER_ISSUE e mesmo valor, quando o lembrete o traz — com OU sem marca.

      ALREADY   — alguma elegivel ja vence na data anunciada: lembrete REPETIDO da mesma fatura
                  ("vence em 5 dias", "amanha", "hoje") ou conta de data LIDA do documento
      UPDATE    — exatamente UMA elegivel com data PRESUMIDA (a confirmada nunca e movida)
      NO_MATCH  — nenhuma presumida
      AMBIGUOUS — mais de uma presumida: NAO adivinha, porque atualizar a conta errada moveria
                  um vencimento sem erro nenhum"""
    new_due_d = _iso_to_date(new_due)
    if new_due_d is None:
        return (REMINDER_NO_MATCH, None)
    eligible = [c for c in (candidates or []) if _is_reminder_eligible(c, new_due_d, amount)]
    already = next((c for c in eligible if _iso_to_date(c.get("due_date")) == new_due_d), None)
    if already is not None:
        return (REMINDER_ALREADY, already)
    # 🔴 So a data PRESUMIDA e corrigida. A ja confirmada por lembrete serve apenas para
    # reconhecer o lembrete REPETIDO (acima): com a fatura seguinte ainda sem conta e a anterior
    # em aberto, o lembrete novo casaria a anterior como candidata unica e moveria um vencimento
    # JA CONFIRMADO para a data da OUTRA fatura, sem erro nenhum.
    presumed = [c for c in eligible if _has_presumed_due_marker(c.get("processing_notes"))]
    if len(presumed) == 1:
        return (REMINDER_UPDATE, presumed[0])
    return (REMINDER_AMBIGUOUS if presumed else REMINDER_NO_MATCH, None)


def apply_due_date_reminder(ctrl, email_rec: dict, subject: str | None, body_text: str | None,
                            sender_email: str | None, received_at: str | None) -> "int | None":
    """Aplica um LEMBRETE DE VENCIMENTO a conta existente do fornecedor. Retorna o id da conta
    atualizada, ou None quando nada foi atualizado.

    🔴 NUNCA cria conta e NUNCA cria fornecedor: o remetente e resolvido por
    `find_supplier_by_email` (consulta pura, migration 134 — e-mail interno e de plataforma ja
    barrados na RPC). Trocar por `resolve_supplier` compilaria e faria todo remetente de aviso
    virar fornecedor pelo auto-insert.
    🔴 Nao-fatal: e uma correcao de dado JA gravado; uma falha aqui nao pode derrubar o
    processamento do e-mail. A falha e logada com traceback, nunca engolida."""
    try:
        new_due = parse_due_date_reminder(subject, body_text, received_at)
        if not new_due:
            return None
        lookup = getattr(ctrl, "find_supplier_by_email", None)
        sk_supplier = lookup(sender_email) if (lookup and sender_email) else None
        if not sk_supplier:
            log.info(f"    [LEMBRETE] vencimento {new_due} anunciado, mas o remetente "
                     f"{sender_email!r} nao identifica fornecedor cadastrado — nada a atualizar")
            return None
        reader = getattr(ctrl, "open_accounts_for_reminder", None)
        candidates = reader(sk_supplier) if reader else None
        if candidates is None:
            return None
        amount = _extract_body_amount(body_text or "") or None
        action, target = select_reminder_target(candidates, new_due, amount)
        # 🔴 ALREADY sobre conta PRESUMIDA nao e "nada a fazer": a data nao muda, mas passa a
        # CONFIRMADA (segue para a escrita abaixo). Sem isto a marca continuaria presumido e o
        # lembrete de OUTRA fatura moveria a data ja anunciada (conta 1474, migration 136).
        if (action == REMINDER_ALREADY
                and not _has_presumed_due_marker(target.get("processing_notes"))):
            log.info(f"    [LEMBRETE] conta {target.get('id')} ja vence em {new_due} — nada a fazer")
            return None
        if action == REMINDER_AMBIGUOUS:
            log.warning(f"    [LEMBRETE] mais de uma conta do fornecedor sk={sk_supplier} pode "
                        f"vencer em {new_due} — nenhuma atualizada (revisar manualmente)")
            return None
        if action not in (REMINDER_UPDATE, REMINDER_ALREADY):
            log.info(f"    [LEMBRETE] nenhuma conta com vencimento presumido do fornecedor "
                     f"sk={sk_supplier} corresponde a {new_due}")
            return None
        account_id, old_due = target.get("id"), target.get("due_date")
        notes = _notes_with_reminder_marker(target.get("processing_notes"), new_due)
        if not ctrl.update_due_date_from_reminder(account_id, old_due, new_due, notes):
            log.warning(f"    [LEMBRETE] conta {account_id} NAO atualizada — editada entre a "
                        "leitura e a escrita, ou falha de gravacao")
            return None
        verb = "confirmado" if action == REMINDER_ALREADY else "atualizado"
        note = f"Vencimento da conta {account_id} {verb} por lembrete: {old_due} -> {new_due}"
        log.info(f"    [LEMBRETE] {note}")
        email_rec["notes"] = (f"{email_rec['notes']}{_NOTES_SEPARATOR}{note}"
                              if email_rec.get("notes") else note)
        return account_id
    except Exception:
        log.exception("    [LEMBRETE] falha ao aplicar lembrete de vencimento — "
                      "o e-mail segue o fluxo normal")
        return None


# ---------------------------------------------------------------------------
# Processar um e-mail
# ---------------------------------------------------------------------------
def _parse_internaldate(fetch_meta: bytes | None) -> str | None:
    """Converte o INTERNALDATE do IMAP para ISO-8601 UTC.

    INTERNALDATE e a hora em que a mensagem chegou na caixa postal — definida
    pelo servidor, imune ao relogio (ou a header Date adulterado) do remetente.
    Usa imaplib.Internaldate2tuple (independente de locale) em vez de strptime
    com %b, que falharia sob locale pt-BR. Retorna None se ausente/invalido.
    """
    if not fetch_meta:
        return None
    try:
        tt = imaplib.Internaldate2tuple(fetch_meta)  # struct_time em horario local
        if not tt:
            return None
        epoch = time.mktime(tt)
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat()
    except Exception:
        return None


def _received_at_from(meta: bytes | None, date_header: str) -> str:
    """received_at canonico: INTERNALDATE (chegada na caixa postal) e a fonte
    primaria — confiavel mesmo com o header Date do remetente adulterado ou com
    fuso errado. O header Date e fallback; nunca grava data futura. Usada tanto no
    process_message quanto no registro de e-mails 'ignorado', para que /emails
    fique na MESMA ordem da caixa postal (o grid ordena por received_at desc)."""
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    internal_iso = _parse_internaldate(meta)
    try:
        header_dt = parsedate_to_datetime(date_header).astimezone(timezone.utc)
    except Exception:
        header_dt = None

    if internal_iso:
        received_at = internal_iso
    elif header_dt is not None and header_dt <= now_dt:
        received_at = header_dt.isoformat()
    else:
        received_at = now

    # Rede de seguranca: jamais gravar received_at no futuro.
    try:
        if datetime.fromisoformat(received_at) > now_dt:
            received_at = now
    except Exception:
        received_at = now
    return received_at


def email_sem_conteudo_extraivel(has_attachment: bool, pdf_links, body_text) -> bool:
    """O e-mail nao tinha NADA de onde extrair: sem anexo, sem link e sem corpo util.

    Isso NAO e uma falha do pipeline — e um e-mail que nunca poderia virar conta: thread de
    resposta vazia ("RES: boleto e nf em anexo favor confirmar"), encaminhamento sem corpo,
    aviso cujo conteudo estava so no assunto. Marcar como 'falha' os coloca em /erros, onde
    competem por atencao com extracao que REALMENTE quebrou — e nenhum deles e acionavel.

    🔴 A presenca de LINK importa: com link, o e-mail TINHA de onde extrair e o download
    fracassou — isso e falha de verdade e precisa continuar visivel em /erros. Sem esta
    condicao, a guarda mascararia justamente o caso que mais merece investigacao (portal que
    mudou, SSRF bloqueando destino legitimo, PDF que sumiu).

    Medido nos 21 e-mails em 'falha' de 2026-08-04: 11 tinham corpo VAZIO, sem anexo e sem
    link — nenhum recuperavel por `reprocess_link_emails` nem por `reprocess_body_emails`."""
    if has_attachment or pdf_links:
        return False
    # AUSENCIA de conteudo, NUNCA "corpo curto": corpo curto legitimo e a NORMA aqui —
    # "FORNECEDOR X R$ 250,00 venc 10/08" cabe em 33 chars e E um pagavel. Por isso o
    # criterio e nao sobrar UM caractere alfanumerico depois de remover espaco e
    # pontuacao. Medido: os 11 casos reais tinham o corpo literalmente vazio.
    return not re.sub(r"[\W_]+", "", str(body_text or ""), flags=re.UNICODE)


def _pdf_only_deduplicated(attachment_account: bool, accounts_saved: int) -> bool:
    """O ANEXO respondeu por um pagavel que JA existia — dedup — sem gravar conta nova.

    `attachment_account` e True quando o anexo gerou conta NOVA **ou** casou uma existente
    (`accounts_saved > 0 or dup_matches > 0`). Com `accounts_saved == 0` so resta a segunda
    hipotese, entao a informacao ja estava disponivel: nao foi preciso mudar a assinatura de
    `extract_and_store_accounts`, que 38 testes desempacotam com 4 valores.

    Existe como funcao (e nao inline no call site) para poder ser testada e para que a
    guarda de WIRING em tests/test_status_for_result.py tenha um nome a procurar."""
    return bool(attachment_account) and accounts_saved == 0


def status_for_result(has_attachment: bool, csv_generated: bool,
                       body_created: bool, pure_nfe: bool = False,
                       accounts_saved: int = 0, notification: bool = False,
                       duplicate: bool = False, nonpayable: bool = False) -> str:
    """Deriva email_control.status a partir do resultado real do processamento.

    🔴 INVARIANTE QUE GOVERNA A ORDEM — **conta gravada ⇒ status que DECLARA conta**
    ('extraído' quando veio do PDF, 'recebido' quando veio do corpo). Nenhum sinal que
    descreve o DOCUMENTO ('pure_nfe', 'nonpayable') ou a AUSENCIA de resultado
    ('duplicate', 'has_attachment', 'notification') pode ser avaliado antes dos dois
    sinais de conta, porque nenhum deles refuta uma conta que existe no banco.

    Prioridade: conta do PDF > conta do corpo > NF-e pura sem conta > nao-pagavel >
    CSV sem conta nova > duplicidade > anexo sem conta > notificacao > falha.

      - accounts_saved -> 'extraído'  (conta(s) a pagar gravada(s) do PDF)
      - body_created   -> 'recebido'  (conta extraida do corpo do e-mail)
      - pure_nfe       -> 'ignorado'  (assunto NF-e/NFS-e puro, sem pagavel e sem
                                       conta: notificacao fiscal, nao e conta a pagar.
                                       O CHAMADOR so o informa quando o anexo nao respondeu
                                       por pagavel — ver o call site em process_message)
      - nonpayable     -> 'ignorado'  (CT-e/transporte sem boleto — documento fiscal,
                                       nao e conta a pagar; vem ANTES de csv_generated
                                       porque o PDF do CT-e gera CSV sem conta)
      - csv_generated  -> 'extraído'  (PDF lido — conta nova ou reemissao deduplicada)
      - duplicate      -> 'duplicidade'  (pagavel do corpo duplica conta ja registrada)
      - has_attachment -> 'pendente'  (PDF salvo, aguardando reprocessamento)
      - notification   -> 'ignorado'  (sem anexo/conta: notificacao/aviso, nao pagavel)
      - nenhum         -> 'falha'     (casou keyword, mas nada foi gerado)

    'accounts_saved' vem primeiro para nao esconder conta real de um e-mail cujo
    assunto parece NF-e pura mas que de fato gerou conta (NF-e + boleto). NF-e/
    NFS-e estao em SKIP_ACCOUNT_TYPES (nunca viram conta), entao 'pure_nfe' vem
    antes do 'csv_generated' que o PDF de NF-e sempre produz.
    'notification' fica no lugar do antigo 'falha' (sem anexo, sem CSV, sem conta):
    avisos/confirmacoes/informes sem pagavel viram 'ignorado' em vez de 'falha'.

    🔴 'body_created' SUBIU para o 2o lugar em 2026-08-17 (antes ficava abaixo de
    'pure_nfe'/'nonpayable'/'csv_generated'). Esses tres descrevem o **ANEXO**; o corpo
    e outra metade do e-mail, e barrar um com o outro escondia conta REAL. Caso de
    origem — e-mail 1517 (<000601dd2e4a$9cae5030$d60af090$@lebianco.com.br>): anexo
    'NF_22020.pdf' pulado por SKIP_ACCOUNT_TYPES (nonpayable_only=True) e a conta 1059
    (R$ 8.250,00) gravada pelo CORPO; o e-mail foi para 'ignorado', que em /emails
    significa "nao-financeiro, nada a fazer". Medido: **13 e-mails** no mesmo estado,
    ~R$ 80 mil em contas escondidas atras do card "Ignorados" (backfill: migration 130).
    Corrigir so o ramo 'nonpayable' seria remendo — 'pure_nfe' reproduz o MESMO bug pela
    outra porta (assunto de NF-e + pagavel no corpo). O invariante acima e o que fecha a
    classe inteira, e ele e travado exaustivamente (2^8 combinacoes) em
    tests/test_status_for_result.py::InvarianteContaGravadaTest.

    Efeito colateral deliberado: com o PDF gerando CSV **sem nenhuma conta** e o corpo
    gravando a conta, o status passa de 'extraído' para 'recebido' — mais preciso, porque
    'extraído' significa "o PDF gerou conta" e ali ele nao gerou (o gate
    `if not attachment_account` de process_message garante que o corpo so roda quando o
    anexo nao respondeu por pagavel nenhum). NAO ha perda da precedencia "o boleto sempre
    vence o corpo": ela vive naquele gate, nao nesta ordem.
    """
    if accounts_saved > 0:
        return "extraído"
    if body_created:
        return "recebido"
    if pure_nfe:
        return "ignorado"
    # CT-e/transporte sem boleto (ou NF-e/NFS-e pulada): documento nao-pagavel — vem
    # ANTES de csv_generated, pois o PDF do CT-e gera CSV mas nenhuma conta (seria
    # 'extraído', errado). Ver regra 1 do CTe.
    if nonpayable:
        return "ignorado"
    if csv_generated:
        # O PDF foi lido e gerou CSV, mas nenhuma conta NOVA saiu dele (accounts_saved==0
        # — o primeiro `if` ja retornou quando houve). Se TODAS as linhas foram
        # deduplicadas contra contas existentes, o resultado honesto e 'duplicidade':
        # antes isso caia em 'extraído', indistinguivel de "gravou conta", e foi assim que
        # a perda do boleto T.R.T (conta 847) ficou INVISIVEL — e-mail verde, sem conta e
        # sem erro em /erros. Com o status proprio, 'extraído' volta a significar "gerou
        # conta" e o caso aparece no card "Duplicidades" de /emails.
        # (A guarda `not body_created` que existia aqui virou codigo morto quando
        # 'body_created' subiu para o 2o lugar: a conta nova do corpo ja retornou acima.)
        if duplicate:
            return "duplicidade"
        return "extraído"
    # Pagável do corpo duplica conta já registrada por outro e-mail: a conta
    # existe, então NÃO é falha — vira 'duplicidade' (status próprio). Vem antes
    # de 'has_attachment' porque "já registrada" descreve melhor que "pendente".
    if duplicate:
        return "duplicidade"
    if has_attachment:
        return "pendente"
    if notification:
        return "ignorado"
    return "falha"


def _rfc822_from_fetch(data: list) -> "tuple[bytes | None, bytes]":
    """Extrai (meta, raw) do retorno de um FETCH '(INTERNALDATE RFC822)'.

    O imaplib pode INTERCALAR respostas (ex.: um FLAGS/UID isolado como item
    `bytes`) no meio do resultado. Quando o primeiro item nao e a tupla
    (meta, raw), `data[0][1]` indexa um `bytes` e devolve um INT — e
    `email.message_from_bytes(int)` chama `.decode()` internamente, quebrando com
    "'int' object has no attribute 'decode'". Por isso pegamos o primeiro item
    que seja uma tupla cujo segundo elemento sejam bytes (o conteudo RFC822)."""
    for item in data or []:
        if (isinstance(item, tuple) and len(item) >= 2
                and isinstance(item[1], (bytes, bytearray))):
            return item[0], bytes(item[1])
    raise ValueError("FETCH nao retornou conteudo RFC822")


def _effective_body_text(msg) -> str:
    """Texto do corpo, com o HTML no lugar de corpo vazio ou de placeholder.

    E-mail SO-HTML (ex.: Correios): sem texto plano, extrai do HTML para que o fallback de
    corpo (try_extract_from_body) encontre valor/fatura/etc.

    O 2o caso — texto plano de PLACEHOLDER — foi descoberto em 2026-08-03: a plataforma SSW
    manda um text/plain de 55 chars dizendo que o conteudo esta em HTML. Como ele NAO e vazio, o
    fallback antigo (`if not body_text`) nunca disparava: 29 e-mails gravaram esse aviso como se
    fosse o corpo, a guarda do cedente (_ssw_cedente_from_body) nunca teve texto para ler e o
    `body_full` da Onda 2 ficou inutil para a busca do chat de IA.

    So substitui quando o HTML rende algo — senao um HTML vazio/ilegivel apagaria ate o pouco
    que havia."""
    body_text = get_body_text(msg)
    if not body_text or _plain_body_is_placeholder(body_text):
        html_text = _html_to_text(get_body_html(msg))
        if html_text:
            body_text = html_text
    return body_text


def _message_forces_account(mail, uid: bytes, subject: "str | None",
                            sender_email: "str | None") -> bool:
    """O e-mail sempre gera conta? Baixa o corpo com PEEK so se assunto e remetente nao bastarem,
    para nao marcar como lido um e-mail que pode acabar ignorado. Falha de IMAP SOBE ao chamador."""
    if _forces_account(subject, sender_email, None):
        return True
    _, data = mail.uid("fetch", uid, "(BODY.PEEK[])")
    _, raw = _rfc822_from_fetch(data)
    return _forces_account(subject, sender_email, _effective_body_text(email.message_from_bytes(raw)))


def process_message(mail, uid: bytes, keywords: list,
                    dry_run: bool, mark_seen: bool,
                    ctrl: SupabaseControl, *,
                    tolerate_api_failure: bool = False) -> dict | None:
    # `tolerate_api_failure`: só a QUARENTENA do run_reader liga (ver extract_and_store_accounts).
    now = datetime.now(timezone.utc).isoformat()
    rec = {c: None for c in LOG_COLUMNS}
    rec["processed_at"] = now

    try:
        _, data = mail.uid("fetch", uid, "(INTERNALDATE RFC822)")
        meta, raw = _rfc822_from_fetch(data)
        msg = email.message_from_bytes(raw)

        uid_str      = uid.decode() if isinstance(uid, (bytes, bytearray)) else str(uid)
        message_id   = msg.get("Message-ID", f"no-id-{uid_str}").strip()
        subject      = decode_str(msg.get("Subject", "(sem assunto)"))
        from_raw     = msg.get("From", "")
        sender_name, sender_email = parseaddr(from_raw)
        sender_name  = decode_str(sender_name) or sender_email
        date_header  = msg.get("Date", "")

        # received_at canonico (INTERNALDATE -> header Date -> agora; nunca futuro).
        received_at = _received_at_from(meta, date_header)

        body_text    = _effective_body_text(msg)
        forced_account = _forces_account(subject, sender_email, body_text)
        keyword_hit  = match_keyword(subject, keywords)
        if forced_account and not keyword_hit:
            keyword_hit = (HONORARIOS_KEYWORD if _cites_honorarios(subject, body_text)
                           else REEMBOLSO_KEYWORD)

        rec.update({
            "message_id":     message_id,
            "received_at":    received_at,
            "sender_name":    sender_name,
            "sender_email":   sender_email,
            "subject":        subject,
            # body_preview segue truncado — e o preview que a tela /emails mostra.
            # body_full guarda o texto INTEIRO (migration 105): ate a Onda 2, 53% dos corpos eram
            # perdidos aqui, e o texto so existia no IMAP.
            "body_preview":   body_text[:500].replace("\n", " "),
            "body_full":      _body_full_for_storage(body_text),
            "keyword_matched": keyword_hit,
        })

        if dry_run:
            rec["notes"] = "dry-run"
            return rec

        # Baixar PDFs e acionar extração
        saved_pdfs = save_attachments(msg, sender_email, subject, received_at)

        # Conversa da nossa cobranca: decide ANTES de upload e extracao, sem gastar API.
        own_reason = own_collection_ignore_reason(subject, sender_email, body_text, saved_pdfs)
        if own_reason:
            log.info(f"    Conversa da cobranca propria — ignorado ({own_reason})")
            # 🔴 Nada foi publicado, entao os nomes NAO entram em `attachment_names`: a tela
            # /emails abriria um arquivo inexistente ou o de OUTRO documento com o mesmo nome.
            unpublished = ", ".join(p.name for p in saved_pdfs)
            rec.update({
                "status":           "ignorado",
                "notes":            _NOTES_SEPARATOR.join(n for n in (
                    own_reason, unpublished and f"Anexos não publicados: {unpublished}") if n),
                "has_attachment":   bool(saved_pdfs),
                "attachment_names": None,
            })
            if mark_seen:
                mail.uid("store", uid, "+FLAGS", "\\Seen")
            ctrl.register(rec)
            ctrl.delete_errors(message_id, API_ERROR_TYPE)
            append_log_csv(rec)
            return rec
        rec[_OWN_THREAD_CLEARED_KEY] = True

        # Sem anexo direto: tentar baixar PDF de links no corpo do e-mail.
        # `pdf_links` PRECISA nascer aqui, fora do `if`: ele é lido incondicionalmente
        # lá embaixo, por `email_sem_conteudo_extraivel(has_att, pdf_links, body_text)`.
        # Atribuído só dentro do ramo, o e-mail COM ANEXO (o caminho principal do
        # pipeline!) levantava UnboundLocalError depois de a conta já estar gravada —
        # a conta existia, mas o e-mail virava 'falha' e ia para /erros. A guarda de
        # wiring de tests/test_email_sem_pagavel.py não pegava: ela lê o TEXTO de
        # process_message e prova que a chamada existe, não que ela executa.
        pdf_links: list[str] = []
        link_downloaded = False
        if not saved_pdfs:
            body_html = get_body_html(msg)
            pdf_links = extract_pdf_links(body_text, body_html)
            if pdf_links:
                log.info(f"    {len(pdf_links)} link(s) candidato(s) encontrado(s) no corpo")
            else:
                log.info("    Sem links candidatos no corpo do e-mail")
            for url in pdf_links:
                log.info(f"    Tentando link: {url[:80]}")
                pdf_path = download_pdf_from_url(url, sender_email, subject, received_at)
                if pdf_path:
                    saved_pdfs.append(pdf_path)
                    link_downloaded = True

        # Sem PDF (anexo nem link): tenta a MAIOR imagem INLINE do corpo (recibo/
        # comprovante colado), lida via Claude Vision. Prioridade: anexo → link →
        # imagem inline → corpo. Fora desse fallback, imagens inline (logos de
        # assinatura) nunca são processadas — evita chamadas Vision desnecessárias.
        inline_image = False
        if not saved_pdfs:
            inline_imgs = save_inline_images(msg, sender_email, subject, received_at)
            if inline_imgs:
                saved_pdfs.extend(inline_imgs)
                inline_image = True

        att_names = [p.name for p in saved_pdfs]
        has_att   = len(saved_pdfs) > 0

        rec["has_attachment"]   = has_att
        rec["attachment_names"] = " | ".join(att_names) if att_names else None
        rec["attachment_saved"] = has_att
        if link_downloaded:
            rec["notes"] = "PDF baixado de link no corpo do e-mail"
        elif inline_image:
            rec["notes"] = "Imagem inline do corpo lida via Vision"

        csvs_ok, accounts_saved, nonpayable_only, attachment_account = extract_and_store_accounts(
            saved_pdfs, message_id, ctrl, email_rec=rec, body_text=body_text,
            route_body_when_no_instrument=True, tolerate_api_failure=tolerate_api_failure,
            note_decorative_images=True)

        csv_generated = len(csvs_ok) > 0
        rec["pdf_extracted"]  = csv_generated
        rec["extraction_csv"] = " | ".join(csvs_ok) if csvs_ok else None
        if accounts_saved:
            log.info(f"    {accounts_saved} conta(s) gravada(s) em financial_account_control")

        if not has_att:
            rec["notes"] = "Sem anexo PDF — registrado para revisão"

        # Corpo é fallback SOMENTE quando o anexo NÃO respondeu por nenhum pagável.
        # "O boleto sempre vence o corpo": `attachment_account` cobre tanto a conta
        # NOVA gravada quanto o boleto DEDUPLICADO contra uma conta já existente
        # (mesmo documento por outro e-mail). Antes o gate usava só accounts_saved,
        # então um boleto deduplicado (accounts_saved==0) deixava o corpo criar uma
        # conta espúria com vencimento divergente — ex.: id 510 (OBER) duplicou o
        # boleto id 159 com data errada. try_extract_from_body valida fornecedor+valor.
        # Guia federal retida no anexo: nenhum fallback abaixo (corpo, ALURA, lembrete) roda.
        held_attachment = _SUSPECT_GUIDE_KEY in rec
        body_outcome = BODY_NONE
        if not attachment_account and not held_attachment:
            body_outcome = try_extract_from_body(rec, body_text, received_at, message_id, ctrl,
                                                 sender_email=sender_email)
            if body_outcome == BODY_CREATED:
                rec["pdf_extracted"] = True
                rec["notes"]         = "Conta extraída do corpo do e-mail"
        body_created = body_outcome == BODY_CREATED

        # REGRA ALURA (fallback): e-mail mensal com NF de produto + NF de servico. So roda quando
        # NENHUMA regra anterior gerou conta nem casou duplicata — os documentos fiscais puros sao
        # descartados la em cima e o e-mail ia a 'ignorado'. Nao-fatal; ver try_extract_alura_fiscal.
        alura_outcome, alura_created, alura_dups = ALURA_NONE, 0, 0
        if not (attachment_account or accounts_saved or _SUSPECT_GUIDE_KEY in rec) \
                and body_outcome not in (BODY_CREATED, BODY_DUPLICATE):
            alura_outcome, alura_created, alura_dups = try_extract_alura_fiscal(
                rec, body_text, sender_email, received_at, message_id, ctrl, saved_pdfs)
            accounts_saved += alura_created
        alura_handled = alura_outcome == ALURA_HANDLED

        # Pedido interno desviado para o corpo. 🔴 Se o corpo nao respondeu, o CSV do anexo nao
        # gerou conta nenhuma: sem isto o status seria 'extraído', sem conta e sem erro.
        if rec.get(_BODY_ROUTE_ATTACHMENTS_KEY) is not None:
            _link_routed_attachments(ctrl, rec, sender_email)
            if body_outcome == BODY_NONE:
                csv_generated = False
                rec["pdf_extracted"] = False
                # Com conta obrigatoria, o dead-man switch abaixo registra este mesmo desfecho.
                if not forced_account:
                    ctrl.register_error(
                        rec, "falha_processamento",
                        "Pedido de pagamento com anexo: conta não gerada pelo corpo — "
                        + (rec.get("notes") or "motivo não informado"),
                        raw_payload={"subject": rec.get("subject"),
                                     "attachment_names": rec.get("attachment_names")},
                    )

        # LEMBRETE DE VENCIMENTO: e-mail que NAO gerou conta (nem casou uma por dedup) pode
        # anunciar a data de uma conta ja registrada com vencimento PRESUMIDO. Nao-fatal; nunca
        # cria conta nem fornecedor. Aplicado, o e-mail cumpriu seu papel e nao vai a /erros.
        reminder_applied = False
        if (not attachment_account and not alura_handled and _SUSPECT_GUIDE_KEY not in rec
                and body_outcome not in (BODY_CREATED, BODY_DUPLICATE)):
            reminder_applied = apply_due_date_reminder(
                ctrl, rec, subject, body_text, sender_email, received_at) is not None

        # Status (CHECK migration 022) — a ordem e as razoes estao em `status_for_result`.
        # 🔴 `pure_nfe` e `nonpayable` descrevem o e-mail SO enquanto o anexo nao respondeu por
        # pagavel nenhum. O assunto dizer "nota fiscal" nao descreve um e-mail cujo ANEXO era um
        # boleto que casou conta existente: avaliados antes de `duplicate`, os dois mandavam
        # esse e-mail para 'ignorado' sem nota, em vez de 'duplicidade' (e-mail 3865, "ENVIO DE
        # NOTA FISCAL (00021851/1)" da 4R Ambiental, boleto da conta 2594). Mesmo corte que a
        # regra ALURA ja fazia com `alura_handled`.
        rec["status"] = status_for_result(
            has_att, csv_generated, body_created,
            pure_nfe=(subject_is_pure_nfe(subject) and not alura_handled
                      and not attachment_account),
            accounts_saved=accounts_saved,
            # 'notification' produz 'ignorado' quando nao houve anexo/CSV/conta. Alem do
            # assunto de aviso, entram aqui: remetente de subdominio descartavel
            # (phishing que IMITA cobranca) e e-mail sem nada de onde extrair.
            notification=(subject_is_ignorable_notification(subject)
                          or reminder_applied
                          or is_disposable_sender(sender_email)
                          or email_sem_conteudo_extraivel(has_att, pdf_links, body_text)),
            duplicate=(body_outcome == BODY_DUPLICATE
                       or _pdf_only_deduplicated(attachment_account, accounts_saved)
                       or (alura_handled and not alura_created)),
            # 🔴 Regra ALURA tratada: as NFs puras que o Passo 2 pulou NAO descrevem mais o e-mail
            # — ele tem conta (ou a duplica), e 'nonpayable' venceria 'duplicate' e esconderia isso.
            # `not attachment_account` fecha a mesma porta para o anexo comum: hoje os dois
            # sinais nao coexistem, mas so por ORDEM de incremento em extract_and_store_accounts.
            nonpayable=((nonpayable_only or body_outcome == BODY_IGNORED)
                        and not alura_handled and not attachment_account))

        # A regra se aplicava e nada foi gravado: 'falha' (o motivo ja foi a /erros pela propria
        # regra) — nenhum sinal de 'ignorado' pode esconder uma conta PAGA que deveria existir.
        if alura_outcome == ALURA_FAILED:
            rec["status"] = "falha"

        # 🔴 DEAD-MAN SWITCH: conta obrigatoria e nao ha conta nem duplicata ⇒ 'falha', com linha em
        # /erros. Nenhum sinal de 'ignorado' pode esconder esse desfecho (e-mail 1720).
        if forced_account and not (accounts_saved or body_created or attachment_account
                                   or body_outcome == BODY_DUPLICATE):
            rec["status"] = "falha"
            rec["notes"] = ("Honorários ou reembolso sem conta gerada — "
                            + (rec.get("notes") or "motivo não informado"))

        # Guia retida sem outra conta: 'falha', qualquer que seja o sinal de 'ignorado'.
        if _SUSPECT_GUIDE_KEY in rec and not (accounts_saved or body_created or attachment_account):
            rec["status"] = "falha"
            rec["notes"] = SUSPECT_GUIDE_NOTE

        # Regra: TODA falha gera log em email_processing_errors para revisão —
        # inclusive o corpo sem sinal financeiro, que antes saía silencioso.
        # try_extract_from_body anota o motivo em rec["notes"]. O caminho de
        # exceção tem seu próprio log abaixo (não passa por aqui).
        if (rec["status"] == "falha" and alura_outcome != ALURA_FAILED   # a regra ja registrou o seu
                and not rec.get(_SUSPECT_GUIDE_KEY)):                    # idem a guia retida
            ctrl.register_error(
                rec, "falha_processamento",
                rec.get("notes") or "E-mail casou keyword mas nenhuma conta foi gerada",
                raw_payload={
                    "subject":         rec.get("subject"),
                    "keyword_matched": rec.get("keyword_matched"),
                    "has_attachment":  rec.get("has_attachment"),
                    "body_preview":    rec.get("body_preview"),
                },
            )

        if mark_seen:
            mail.uid("store", uid, "+FLAGS", "\\Seen")

    except ApiUnavailableError:
        # Erro de API ja registrado em email_processing_errors. Propaga para
        # interromper o run com seguranca: NAO grava em email_control nem no CSV,
        # entao o e-mail sera reprocessado quando a API voltar.
        raise
    except Exception as e:
        rec["notes"] = f"Erro: {str(e)[:200]}"
        log.exception(f"  Erro UID {uid}: {e}")
        ctrl.register_error(rec, "processamento_erro", str(e))

    # O status já foi definido em process_message (extraído/recebido/pendente/falha).
    # No caminho de exceção fica a cargo de _derive_status (→ 'falha').
    ctrl.register(rec)
    # A leitura concluiu (a API respondeu): o erro_api de runs anteriores deste e-mail
    # deixou de ser verdade e sairia de /erros só à mão.
    ctrl.delete_errors(rec.get("message_id"), API_ERROR_TYPE)
    append_log_csv(rec)
    return rec


# ---------------------------------------------------------------------------
# Execução reutilizável (CLI + API)
# ---------------------------------------------------------------------------

# Timeout de socket do IMAP (segundos). SEM ele, um fetch que estanca (mensagem
# muito grande, hiccup do servidor) bloqueia o run inteiro indefinidamente — foi
# o que travou um run no e-mail de 3 faturas + XMLs. Com timeout, a operação
# levanta socket.timeout, o e-mail é pulado/erra e o run segue em vez de congelar.
IMAP_TIMEOUT_SECONDS = int(os.getenv("IMAP_TIMEOUT", "120"))

# Retry/backoff para falhas TRANSITÓRIAS do IMAP (timeout de socket, conexão
# derrubada). Sem isso, um hiccup de rede no connect/select/search derrubava o
# run inteiro; com retry, a sequência é refeita com espera crescente.
IMAP_MAX_ATTEMPTS  = int(os.getenv("IMAP_MAX_ATTEMPTS", "3"))
IMAP_RETRY_BACKOFF = float(os.getenv("IMAP_RETRY_BACKOFF", "5"))

# Falhas transitórias: socket.timeout é subclasse de OSError/TimeoutError;
# imaplib.IMAP4.abort sinaliza conexão abortada pelo servidor. NÃO inclui
# imaplib.IMAP4.error puro (login/mailbox inválidos) — retry ali é inútil.
_IMAP_TRANSIENT = (socket.timeout, OSError, imaplib.IMAP4.abort)


def _connect_imap() -> imaplib.IMAP4_SSL:
    """Conecta/autentica no IMAP com timeout de socket e seleciona a caixa."""
    mail = imaplib.IMAP4_SSL(
        os.getenv("IMAP_HOST"),
        int(os.getenv("IMAP_PORT", 993)),
        timeout=IMAP_TIMEOUT_SECONDS,
    )
    mail.login(os.getenv("IMAP_USER"), os.getenv("IMAP_PASS"))
    mail.select(os.getenv("IMAP_MAILBOX", "INBOX"))
    return mail


def _safe_logout(mail) -> None:
    """Fecha a conexão IMAP ignorando erros (usado entre tentativas de retry)."""
    if mail is None:
        return
    try:
        mail.logout()
    except Exception:
        pass


def _connect_and_search(criteria: str):
    """Conecta no IMAP e roda o `search`, com retry/backoff em falha transitória.

    Cobre connect + select + search numa única unidade resiliente: um timeout ou
    queda em qualquer dessas etapas refaz a sequência (nova conexão) até
    IMAP_MAX_ATTEMPTS, com espera de IMAP_RETRY_BACKOFF * tentativa. Erro de
    protocolo/login (imaplib.IMAP4.error) NÃO é repetido. Retorna (mail, uids);
    levanta RuntimeError ao esgotar (o chamador HTTP devolve 502)."""
    last_err = None
    for attempt in range(1, IMAP_MAX_ATTEMPTS + 1):
        mail = None
        try:
            mail = _connect_imap()
            _, uids_data = mail.uid("search", None, criteria)
            uids = uids_data[0].split() if uids_data and uids_data[0] else []
            log.info(f"IMAP conectado (tentativa {attempt}/{IMAP_MAX_ATTEMPTS})")
            return mail, uids
        except _IMAP_TRANSIENT as ex:
            # Transitório (timeout/queda/abort) — refaz a sequência abaixo.
            # _IMAP_TRANSIENT inclui IMAP4.abort, por isso vem ANTES de IMAP4.error.
            last_err = ex
        except imaplib.IMAP4.error as ex:
            # Protocolo/login (credenciais, mailbox inválida): retry é inútil.
            _safe_logout(mail)
            raise RuntimeError(f"Falha na conexão IMAP: {ex}") from ex

        _safe_logout(mail)
        if attempt < IMAP_MAX_ATTEMPTS:
            wait = IMAP_RETRY_BACKOFF * attempt
            log.warning(
                f"  IMAP transitório (tentativa {attempt}/{IMAP_MAX_ATTEMPTS}): "
                f"{last_err} — novo try em {wait:.0f}s"
            )
            time.sleep(wait)

    log.error(f"Falha IMAP após {IMAP_MAX_ATTEMPTS} tentativas: {last_err}")
    raise RuntimeError(
        f"Falha na conexão IMAP após {IMAP_MAX_ATTEMPTS} tentativas: {last_err}"
    ) from last_err


def _register_ignored(ctrl, msg_id, subject, sender_name, sender_email,
                      received_at, notes):
    """Registra um e-mail como 'ignorado' (sem baixar/extrair). Compartilhado pelo
    filtro de remetente de sistema (postmaster@) e pelo filtro de assunto."""
    ctrl.register({
        "message_id":      msg_id,
        "subject":         subject,
        "sender_name":     decode_str(sender_name) or sender_email,
        "sender_email":    sender_email,
        "received_at":     received_at,
        "keyword_matched": None,
        "has_attachment":  None,   # desconhecido — não baixamos o corpo
        "status":          "ignorado",
        "notes":           notes,
        "processed_at":    datetime.now(timezone.utc).isoformat(),
    })


def _api_is_healthy() -> tuple[bool, str | None]:
    """Sonda a API Anthropic (`extract_pdf.api_health_probe`). Devolve `(ok, motivo)`.

    É a pergunta que separa "a API caiu" de "só este e-mail falha": com ela saudável, o
    e-mail que acabou de falhar é isolado e a fila segue; sem ela, um único e-mail capturava
    todos os financeiros a cada run (18 a 21/11/2026).

    NUNCA levanta, e toda impossibilidade de sondar — módulo ou função ausente (deploy
    parcial), exceção inesperada — conta como NÃO saudável: é o comportamento de antes da
    sonda (adia e sai com exit 3), o lado seguro.
    """
    try:
        # Import lazy, como em `_run_extraction_once`: mantém o import do reader leve.
        if str(EXTRACT_SCRIPT.parent) not in sys.path:
            sys.path.insert(0, str(EXTRACT_SCRIPT.parent))
        import extract_pdf  # noqa: E402
        probe = getattr(extract_pdf, "api_health_probe", None)
        if probe is None:
            log.warning("  extract_pdf sem `api_health_probe` — Deploy parcial? "
                        "Tratando a API como indisponível.")
            return False, "sonda indisponível (extract_pdf desatualizado)"
        ok, reason = probe()
        return bool(ok), reason
    except Exception as e:  # noqa: BLE001
        # A sonda nunca derruba o run (ver docstring): falha inesperada = "não saudável".
        log.exception(f"  Sonda da API falhou de forma inesperada: {e}")
        return False, f"sonda falhou: {e}"


def _imap_date(day) -> str:
    """Data no formato do critério IMAP (`17-Nov-2026`), sem depender do locale."""
    return f"{day.day:02d}-{_IMAP_MONTHS[day.month - 1]}-{day.year}"


def _local_day(iso_value):
    """Data LOCAL de um instante ISO; None se ausente ou ilegível.

    Local, e não UTC: o `SINCE` compara a data do INTERNALDATE no fuso do servidor, e um
    e-mail das 22:30 de ontem é "hoje" em UTC — usar a data UTC o deixaria fora da janela.
    """
    try:
        parsed = datetime.fromisoformat(str(iso_value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().date()


def _search_since(days: int, pending_api: dict, known_ids: set, watermark, today=None):
    """Data inicial do critério `SINCE` — nunca MENOR do que o que ainda está pendente.

    🔴 A janela fixa (`--days 1`) era o último elo do incidente de 18 a 21/11/2026: um e-mail
    adiado que saía dela nunca mais era lido, e nada avisava. A janela agora é o MAIS ANTIGO de:
      - `hoje − days` (a cadência normal);
      - a pendência de API mais antiga cujo e-mail AINDA NÃO foi registrado (`known_ids`
        neutraliza a linha órfã, de e-mail que já concluiu por outro caminho);
      - a última leitura registrada (`watermark`): máquina parada por dias não deixa buraco.

    Só AMPLIA, e até `MAX_LOOKBACK_DAYS`: candidato mais antigo que o piso é DESCARTADO, não
    limitado ao piso — senão uma linha irrecuperável prenderia a janela larga para sempre. Um
    `--days` maior que o piso, pedido à mão, é respeitado.
    """
    today = today or datetime.now().date()
    base = today - timedelta(days=days)
    floor = min(base, today - timedelta(days=MAX_LOOKBACK_DAYS))
    margin = timedelta(days=SINCE_MARGIN_DAYS)

    candidates = []
    for message_id, entry in pending_api.items():
        if message_id in known_ids or not isinstance(entry, dict):
            continue
        day = _local_day(entry.get("received_at"))
        if day is not None:
            candidates.append(day - margin)
    watermark_day = _local_day(watermark)
    if watermark_day is not None:
        candidates.append(watermark_day - margin)

    return min([base] + [day for day in candidates if day >= floor])


def _mark_deferred(ctrl, pending_api: dict, email_ctx: dict, reason: str | None) -> None:
    """Deixa UMA linha `erro_api` para o e-mail adiado (se ele ainda não tem).

    🔴 Antes só o e-mail TENTADO ganhava linha; os adiados atrás dele não deixavam rastro
    nenhum. Sem a linha, (a) `/erros` não mostrava o que estava parado e (b) a janela de
    leitura não tinha como saber que precisava alcançá-los — numa recuperação interrompida, o
    resto saía do `SINCE` em silêncio. A linha some sozinha quando o e-mail conclui.
    """
    message_id = email_ctx.get("message_id")
    if not message_id or message_id in pending_api:
        return
    ctrl.register_error(
        email_ctx, API_ERROR_TYPE,
        f"Adiado — API indisponível: {reason or 'motivo não informado'}",
        raw_payload={"adiado": True},
    )
    # `logged_at` de AGORA: a linha acabou de nascer. É o que faz o alerta ativo não tratar
    # como "parado há tempos" um e-mail adiado pela 1ª vez neste run.
    pending_api[message_id] = {"id": None, "received_at": email_ctx.get("received_at"),
                               "logged_at": datetime.now(timezone.utc).isoformat(),
                               ISOLATED_FAILURES_KEY: 0, ALERTED_AT_KEY: None}


@dataclass
class _ApiRunState:
    """O que o run já sabe sobre a API Anthropic — decide se o próximo financeiro é tentado."""
    aborted: bool = False        # a API caiu: os financeiros seguintes são adiados sem tentar
    error: str | None = None     # motivo da 1ª recusa do run (crédito, auth, 529, 500...)
    deferred: int = 0            # e-mails financeiros que ficaram sem registro neste run
    isolated: int = 0            # adiados SOZINHOS (API saudável, só eles falharam)
    quarantined: int = 0         # lidos em modo tolerante (no máximo 1 por run)
    # QUAIS e-mails ficaram adiados neste run: `{message_id: {subject, sender_email,
    # received_at}}`, do cabeçalho lido AGORA. É a base do alerta ativo — ele só avisa de e-mail
    # que este run tentou e não conseguiu ler, nunca de linha antiga que já saiu da janela.
    deferred_emails: dict = field(default_factory=dict)

    def defer(self, message_id: str | None, *, subject: str | None = None,
              sender_email: str | None = None, received_at: str | None = None) -> None:
        """Conta um e-mail adiado e guarda quem ele é (sem Message-ID, só conta)."""
        self.deferred += 1
        if message_id:
            self.deferred_emails[message_id] = {
                "subject": subject, "sender_email": sender_email, "received_at": received_at}


def _quarantine_due(state: _ApiRunState, pending_entry, subject: str) -> bool:
    """O e-mail deve ser lido em modo TOLERANTE? Pode abrir o breaker (`state.aborted`).

    Decidido ANTES de processar — reprocessar depois salvaria e subiria os anexos duas vezes.
    Condições: o e-mail já falhou `POISON_ISOLATED_FAILURES` vezes com a API saudável, ainda
    não houve quarentena neste run e a sonda confirma a saúde AGORA. Uma por run limita o
    estrago de uma parada só do Vision, que passaria na sonda. Sonda falhou ⇒ a API caiu:
    devolve False com `state.aborted` ligado, e o chamador adia.
    """
    failures = _isolated_failures(pending_entry)
    if state.quarantined or failures < POISON_ISOLATED_FAILURES:
        return False
    healthy, probe_reason = _api_is_healthy()
    if not healthy:
        log.error(f"  API Anthropic indisponível (sonda): {probe_reason}")
        state.aborted = True
        state.error = (probe_reason or "sonda da API falhou")[:160]
        return False
    state.quarantined += 1
    log.warning(f"  [QUARENTENA] {subject[:55]} — {failures} falhas com a API saudável; "
                "lendo em modo tolerante")
    return True


def _on_api_failure(state: _ApiRunState, ctrl, message_id: str, subject: str,
                    error: Exception, *, sender_email: str | None = None,
                    received_at: str | None = None) -> None:
    """Um e-mail falhou com erro de API: a API caiu, ou só ESTE e-mail falha?

    Até `MAX_ISOLATED_PER_RUN` por run a sonda decide. Saudável ⇒ só este e-mail é adiado
    (e a falha é CONTADA para a quarentena). Não saudável, ou teto atingido ⇒ o breaker abre e
    os financeiros seguintes são adiados sem nova tentativa — o comportamento de 2026-09-29.
    """
    reason = str(error)[:160]
    state.defer(message_id, subject=subject, sender_email=sender_email, received_at=received_at)
    healthy = False
    if state.isolated < MAX_ISOLATED_PER_RUN:
        healthy, _probe_reason = _api_is_healthy()
    if healthy:
        state.isolated += 1
        state.error = state.error or reason
        failures = ctrl.bump_isolated_failures(message_id)
        log.warning(f"  [ISOLADO] {subject[:55]} — a API está saudável; só este e-mail é "
                    f"adiado (falha isolada nº {failures or '?'} de {POISON_ISOLATED_FAILURES}). "
                    f"Motivo: {reason}")
        return
    log.error("=" * 58)
    log.error("  API Anthropic indisponível — e-mails financeiros ADIADOS.")
    log.error(f"  Motivo: {reason}", exc_info=error)
    log.error("  Nenhuma conta gravada para eles; voltam no próximo run. Os "
              "não-financeiros seguem sendo registrados.")
    log.error("=" * 58)
    state.aborted = True
    state.error = reason


@dataclass
class _ReaderRun:
    """Estado de UM run do leitor: o que `_read_one` consulta e o que ele conta."""
    mail: object
    ctrl: object
    keywords: list
    known_ids: set
    pending_api: dict
    dry_run: bool
    mark_seen: bool
    api: _ApiRunState = field(default_factory=_ApiRunState)
    processed: int = 0
    skipped_kw: int = 0
    skipped_dup: int = 0
    crashed: int = 0             # e-mails cujo tratamento levantou exceção inesperada
    new_subjects: list = field(default_factory=list)


def _header_ignore_reason(subject: str | None, sender_email: str | None) -> tuple[str, str] | None:
    """`(rótulo do log, nota do registro)` quando o e-mail é ignorado SÓ pelo cabeçalho; senão None.

    Duas regras, as únicas que valem mesmo com keyword financeira no assunto:
      - remetente de SISTEMA (postmaster@ etc.): NDR/bounce/aviso não é conta a pagar;
      - o alerta do PRÓPRIO leitor e as respostas a ele (`_is_reader_alert_thread`).
    🔴 São decididas antes de qualquer leitura do corpo: o corpo do alerta LISTA assuntos de
    terceiros, e um deles citar "honorários" faria `_message_forces_account` transformar o
    aviso em conta a pagar.
    """
    if is_ignored_sender(sender_email):
        return "remetente", f"Remetente de sistema ignorado ({sender_email})"
    if _is_reader_alert_thread(subject, sender_email):
        return ("alerta do leitor",
                "Alerta do leitor de e-mails (ou resposta a ele) — não é conta a pagar")
    return None


def _read_one(run: _ReaderRun, uid, hdr_meta, hdr_raw, header: dict) -> None:
    """Decide e trata UM e-mail: dedup → filtros de assunto → API → `process_message`.

    É o corpo por-UID do laço de `run_reader`, extraído para que uma exceção inesperada em
    QUALQUER passo daqui seja isolada naquele e-mail (`_on_uid_crash`) em vez de derrubar o
    run — o que deixava todos os e-mails seguintes sem leitura, em todo run.

    `header` é preenchido à medida que o cabeçalho é interpretado: se algo levantar no meio,
    `_on_uid_crash` registra o e-mail com o que já se sabia dele, sem repetir o passo que quebrou.
    """
    mail, ctrl, keywords = run.mail, run.ctrl, run.keywords
    known_ids, pending_api, api, dry_run = run.known_ids, run.pending_api, run.api, run.dry_run

    # 🔴 O PARSE do cabeçalho fica AQUI, no trecho protegido — e não no `try` do fetch, que
    # trata falha de IMAP como transitória e só pula. Um cabeçalho que quebrasse o parser era
    # `[SKIP]` em todo run, para sempre e sem registro nenhum.
    hdr_msg = email.message_from_bytes(hdr_raw)
    header["raw_subject"] = hdr_msg.get("Subject", "")
    header["raw_from"] = hdr_msg.get("From", "")
    msg_id = hdr_msg.get("Message-ID", "").strip()
    header["message_id"] = msg_id
    subject = decode_str(hdr_msg.get("Subject", ""))
    header["subject"] = subject

    # Deduplicação PRIMEIRO: set em memória (O(1)); fallback para consulta
    # individual se o lote não foi carregado (Supabase indisponível). Vem antes
    # do filtro de keyword para não re-registrar e-mails já conhecidos.
    is_dup = (msg_id in known_ids) if known_ids else (msg_id and ctrl.is_processed(msg_id))
    if is_dup:
        log.info(f"  [DUP] {subject[:65]}")
        run.skipped_dup += 1
        return

    # Remetente e data (canonico = INTERNALDATE) — usados pelos filtros abaixo
    # e pelo registro 'ignorado', mantendo /emails na MESMA ordem do webmail.
    sender_name, sender_email = parseaddr(hdr_msg.get("From", ""))
    header["sender_email"] = sender_email
    received_at = _received_at_from(hdr_meta, hdr_msg.get("Date", ""))
    header["received_at"] = received_at

    # Ignorado SÓ pelo cabeçalho (remetente de sistema, alerta do próprio leitor) → 'ignorado'
    # sem baixar/extrair, MESMO com keyword no assunto. 🔴 Fica ANTES de
    # `_message_forces_account`, que baixa o corpo — ver `_header_ignore_reason`.
    header_ignore = _header_ignore_reason(subject, sender_email)
    if header_ignore:
        tag, note = header_ignore
        if not dry_run:
            _register_ignored(ctrl, msg_id, subject, sender_name, sender_email,
                              received_at, note)
        log.info(f"  [IGN {tag}] {subject[:55]}")
        run.skipped_kw += 1
        return

    # 🔴 Honorarios e reembolso sempre geram conta, e os filtros abaixo decidem sem
    # baixar o corpo. So o e-mail que eles ignorariam paga esse download, uma vez. Falha
    # de IMAP nao registra nada: gravar 'ignorado' o tiraria para sempre da fila.
    own_client_reply = (_is_own_collection_subject(subject)
                        and not _is_internal_sender(sender_email))
    try:
        forced_account = (
            (subject_is_payment_confirmation(subject) or subject_is_reminder(subject)
             or own_client_reply or not match_keyword(subject, keywords))
            and _message_forces_account(mail, uid, subject, sender_email))
    except Exception:
        log.exception(f"  [SKIP] UID {uid} — corpo ilegivel; volta no proximo run")
        run.skipped_kw += 1
        return

    # Confirmacao/comprovante de PAGAMENTO (pagamento ja realizado) → 'ignorado'
    # sem baixar/extrair, MESMO com keyword no assunto: nao e conta a pagar.
    if not forced_account and subject_is_payment_confirmation(subject):
        if not dry_run:
            _register_ignored(ctrl, msg_id, subject, sender_name, sender_email,
                              received_at, "Confirmação de pagamento — pagamento já realizado (não é conta a pagar)")
        log.info(f"  [IGN confirmação pgto] {subject[:55]}")
        run.skipped_kw += 1
        return

    # Assunto com "lembrete" ou AVISO COMBINADO (reiteracao ordinal / pos-pagamento) →
    # 'ignorado' sem extrair, MESMO com keyword/anexo: nao e divida nova (decisao do usuario).
    if not forced_account and subject_is_reminder(subject):
        if not dry_run:
            _register_ignored(ctrl, msg_id, subject, sender_name, sender_email,
                              received_at, "Lembrete/aviso — não é conta a pagar")
        log.info(f"  [IGN lembrete/aviso] {subject[:55]}")
        run.skipped_kw += 1
        return

    # Resposta de CLIENTE a nossa cobranca → 'ignorado' sem baixar/extrair. A resposta
    # INTERNA segue para process_message, que precisa do anexo para procurar honorarios.
    if not forced_account and own_client_reply:
        if not dry_run:
            _register_ignored(ctrl, msg_id, subject, sender_name, sender_email,
                              received_at, "Resposta de cliente à cobrança — não é conta a pagar")
        log.info(f"  [IGN resposta cobrança] {subject[:55]}")
        run.skipped_kw += 1
        return

    # Fora do filtro de assunto → registra como 'ignorado' (sem baixar/extrair),
    # para que /emails reflita a caixa inteira (o app substitui abrir o webmail).
    if not forced_account and not match_keyword(subject, keywords):
        if not dry_run:
            _register_ignored(ctrl, msg_id, subject, sender_name, sender_email,
                              received_at, "Fora do filtro de assunto (não-financeiro)")
        log.info(f"  [IGN] {subject[:65]}")
        run.skipped_kw += 1
        return

    # Daqui em diante o e-mail é FINANCEIRO e vai à extração. Com a API saudável neste
    # run, três decisões antes de gastar a chamada (com ela fora, nenhuma consulta):
    tolerate = False
    if not api.aborted and not dry_run:
        # 1. Outro processo (o reader de produção, uma recuperação pelo DEV) pode ter
        #    registrado este e-mail DEPOIS do `load_known_ids` deste run. `is True` de
        #    propósito: só a resposta afirmativa pula — falha de consulta segue o fluxo.
        if msg_id and ctrl.is_processed(msg_id) is True:
            log.info(f"  [DUP] {subject[:55]} — registrado por outro processo")
            run.skipped_dup += 1
            return
        # 2. QUARENTENA: e-mail que já falhou N vezes com a API saudável é lido em modo
        #    tolerante. A sonda desta decisão pode descobrir que a API caiu — por isso
        #    vem ANTES do teste de `api.aborted` abaixo.
        tolerate = _quarantine_due(api, pending_api.get(msg_id), subject)

    # 3. API fora (detectada num e-mail anterior DESTE run, ou pela sonda acima): o
    #    financeiro é ADIADO — fica sem registro e volta no próximo run. NÃO é `break`:
    #    com ele, o 1º e-mail financeiro parava o lote e nem os não-financeiros
    #    seguintes eram registrados (2026-09-29: 7 h sem nenhum e-mail em /emails). E
    #    não se chama a API de novo para cada e-mail: uma recusa por run basta.
    if api.aborted:
        log.warning(f"  [ADIADO — API indisponível] {subject[:55]}")
        if not dry_run:
            # Uma linha erro_api por e-mail adiado: é ela que mantém o e-mail visível
            # em /erros e DENTRO da janela de leitura até ele concluir.
            _mark_deferred(ctrl, pending_api, {
                "message_id": msg_id, "subject": subject,
                "sender_name": decode_str(sender_name) or sender_email,
                "sender_email": sender_email, "received_at": received_at,
            }, api.error)
        api.defer(msg_id, subject=subject, sender_email=sender_email, received_at=received_at)
        return

    log.info(f"  [NEW] {subject[:65]}")
    try:
        process_message(mail, uid, keywords, dry_run, run.mark_seen, ctrl,
                        tolerate_api_failure=tolerate)
    except ApiUnavailableError as e:
        # A API caiu, ou só ESTE e-mail falha? `_on_api_failure` sonda e decide.
        _on_api_failure(api, ctrl, msg_id, subject, e,
                        sender_email=sender_email, received_at=received_at)
        return
    run.processed += 1
    run.new_subjects.append(subject[:120])


# Tamanhos máximos do que `_on_uid_crash` copia do cabeçalho CRU (não decodificado).
_CRASH_SUBJECT_MAX = 300
_CRASH_SENDER_MAX = 200
_CRASH_ERROR_MAX = 200


def _on_uid_crash(run: _ReaderRun, uid, header: dict, error: Exception) -> None:
    """Exceção inesperada ao tratar UM e-mail: registra como `falha` e deixa o run seguir.

    🔴 POR QUE EXISTE. Era a outra porta do incidente de 18–21/11/2026: uma exceção nos
    filtros propagava, o run morria naquele UID e TODO e-mail depois dele — financeiro ou não —
    ficava sem leitura, em todo run, até o e-mail sair da janela. Um crash de filtro é
    determinístico por e-mail (são funções puras sobre o cabeçalho), então tentar de novo não
    resolve: o e-mail é registrado como `falha`, com linha `processamento_erro` em `/erros` —
    a mesma política do catch-all que `process_message` já tem. Não registrar recriaria o laço
    invisível; mandar à extração "na dúvida" poderia gerar conta espúria.

    Não chama `decode_str` nem nada que possa ter acabado de quebrar: usa o que `header` já
    tinha, convertido por `str()`. E NUNCA levanta — o próprio registro fica num `try`.
    """
    run.crashed += 1
    uid_str = uid.decode(errors="replace") if isinstance(uid, (bytes, bytearray)) else str(uid)
    log.error(f"  [FALHA] UID {uid_str} — erro inesperado ao tratar o e-mail; "
              "registrado como 'falha' e o run segue", exc_info=error)
    if run.dry_run:
        return
    try:
        message_id = header.get("message_id")
        message_id = message_id.strip() if isinstance(message_id, str) else ""
        # Mesma convenção de `process_message` para e-mail sem Message-ID.
        message_id = message_id or f"no-id-{uid_str}"
        now = datetime.now(timezone.utc).isoformat()
        sender_email = str(header.get("sender_email") or "")[:_CRASH_SENDER_MAX]
        rec = {
            "message_id":      message_id,
            "subject":         str(header.get("subject") or header.get("raw_subject")
                                   or "(assunto ilegível)")[:_CRASH_SUBJECT_MAX],
            "sender_name":     sender_email or str(header.get("raw_from") or "")[:_CRASH_SENDER_MAX],
            "sender_email":    sender_email or None,
            "received_at":     header.get("received_at") or now,
            "keyword_matched": None,
            "has_attachment":  None,
            "status":          "falha",
            "notes":           ("Erro inesperado ao tratar o e-mail: "
                                f"{type(error).__name__}: {str(error)[:_CRASH_ERROR_MAX]}"),
            "processed_at":    now,
        }
        # `register` usa ignore-duplicates: se `process_message` já gravou este e-mail antes
        # de a exceção escapar, o status dele NÃO é sobrescrito.
        run.ctrl.register(rec)
        # Uma linha por e-mail, não uma por run (o e-mail sem Message-ID volta a cada run).
        if not run.ctrl.has_error(message_id, "processamento_erro"):
            run.ctrl.register_error(
                rec, "processamento_erro", f"{type(error).__name__}: {error}",
                raw_payload={"uid": uid_str, "etapa": "run_reader"})
    except Exception:  # noqa: BLE001
        # O tratamento de falha não pode virar a falha que derruba o run.
        log.exception(f"  [FALHA] UID {uid_str} — não foi possível registrar a falha do e-mail")


def _alert_stuck_emails(run: _ReaderRun) -> str | None:
    """Fim do run: se há e-mail financeiro PARADO, avisa alguém por e-mail (`reader_alert`).

    🔴 POR QUE EXISTE. De 18 a 21/11/2026 o leitor saiu com exit 3 e gravou Event Log a cada
    5 minutos, por dois dias, e ninguém viu: sinal que depende de alguém abrir o Agendador não
    é alerta. A decisão (quem está parado há tempo demais, carência entre avisos, destinatários)
    é do módulo; aqui fica só a ponte — e ela NUNCA levanta: um alerta que falha não pode
    transformar em crash um run que já terminou.

    Devolve o desfecho para o resumo do run (`None` = nem foi avaliado: `dry_run`, nenhum
    adiado, ou módulo ausente).
    """
    if run.dry_run or not run.api.deferred_emails:
        return None
    module = _reader_alert()
    if module is None:
        return None
    try:
        return module.notify_stuck(
            deferred=run.api.deferred_emails,
            pending=run.pending_api,
            # Acesso tardio a `ctrl.stamp_alerted`: só é tocado se um alerta realmente saiu.
            stamp=lambda message_id, when_iso: run.ctrl.stamp_alerted(message_id, when_iso),
            subject_marker=READER_ALERT_SUBJECT_MARKER,
            reason=run.api.error,
        )
    except Exception:  # noqa: BLE001
        # A ponte nunca derruba o run (ver docstring); o traceback fica no log.
        log.exception("  [ALERTA] falha inesperada ao avaliar/enviar o alerta de e-mail parado")
        return "erro"


def run_reader(days: int = 0, all_: bool = False,
               dry_run: bool = False, mark_seen: bool = False,
               on_progress=None) -> dict:
    """
    Lê a caixa IMAP, filtra/deduplica e processa os e-mails financeiros.

    Reutilizável tanto pelo CLI (main) quanto pelo backend HTTP (server/app.py).
    Retorna um dicionário-resumo da execução. Lança RuntimeError em falha de IMAP
    (em vez de sys.exit) para que o chamador HTTP possa devolver um erro tratado.

    on_progress: callback opcional `(dict) -> None` chamado a cada e-mail com o
    progresso atual ({phase, total, done, processed, skipped_keyword, skipped_dup}).
    Best-effort — exceções no callback são engolidas e nunca derrubam o run. Usado
    pelo Flask para servir GET /api/emails/progress; o CLI não passa callback.
    """
    kw_env   = os.getenv("EMAIL_KEYWORDS", "")
    keywords = [k.strip() for k in kw_env.split(",")] if kw_env else KEYWORDS_DEFAULT

    # Inicializar controle Supabase
    ctrl = SupabaseControl()
    supabase_ok = ctrl._available

    # Dedup em lote: carrega todos os IDs já processados em um set local.
    # Substitui N chamadas HTTP individuais por uma única consulta — elimina
    # a latência por e-mail no loop de deduplicação.
    known_ids = ctrl.load_known_ids()

    # Pendências de API em aberto, numa consulta só: base da janela de leitura, do marcador
    # de adiado e da quarentena. O `isinstance` é contrato: o resto do run assume um dict.
    pending_api = ctrl.pending_api_errors()
    if not isinstance(pending_api, dict):
        pending_api = {}

    log.info("=" * 58)
    log.info("  email-reader v2.0 — iniciando")
    log.info(f"  Conta    : {os.getenv('IMAP_USER')}")
    log.info(f"  Controle : {'✓ Supabase' if supabase_ok else '✗ Supabase (fallback CSV)'}")
    log.info(f"  Dedup    : {len(known_ids)} IDs em cache")
    log.info(f"  Keywords : {len(keywords)} configuradas")
    log.info(f"  Modo     : {'dry-run' if dry_run else 'processamento completo'}")
    log.info("=" * 58)

    # Critério de busca (montado antes de conectar p/ o retry cobrir o search).
    if all_:
        criteria = "ALL"
    elif days > 0:
        since_day = _search_since(days, pending_api, known_ids, ctrl.latest_received_at())
        requested = datetime.now().date() - timedelta(days=days)
        # A margem sozinha recua um dia ate o primeiro e-mail do dia: e rotina, nao alerta.
        if since_day < requested - timedelta(days=SINCE_MARGIN_DAYS):
            log.warning(f"  Janela AMPLIADA para {_imap_date(since_day)} (pedido: --days {days}) "
                        "— há e-mail pendente de API ou leitura em atraso")
        elif since_day < requested:
            log.info(f"  Janela estendida para {_imap_date(since_day)} (pedido: --days {days}) "
                     "— margem de segurança sobre a última leitura ou pendência")
        criteria = f'SINCE "{_imap_date(since_day)}"'
    else:
        criteria = "UNSEEN"

    # connect + select + search com retry/backoff em falha transitória.
    mail, uids = _connect_and_search(criteria)
    log.info(f"E-mails no servidor ({criteria}): {len(uids)}")

    run = _ReaderRun(mail=mail, ctrl=ctrl, keywords=keywords, known_ids=known_ids,
                     pending_api=pending_api, dry_run=dry_run, mark_seen=mark_seen)
    api = run.api
    total = len(uids)

    def _emit(phase: str, done: int) -> None:
        """Reporta progresso ao callback (best-effort — nunca derruba o run)."""
        if not on_progress:
            return
        try:
            on_progress({
                "phase": phase, "total": total, "done": done,
                "processed": run.processed, "skipped_keyword": run.skipped_kw,
                "skipped_dup": run.skipped_dup,
            })
        except Exception:  # noqa: BLE001 — progresso é informativo, não crítico
            pass

    _emit("lendo", 0)
    # try/finally garante mail.logout() mesmo se algo escapar do loop — só `BaseException`
    # (Ctrl+C, encerramento) escapa: exceção comum de UM e-mail é isolada em `_on_uid_crash`.
    try:
        for idx, uid in enumerate(uids, 1):
            _emit("lendo", idx - 1)  # done = e-mails já concluídos antes deste
            try:
                # Header enxuto para filtrar/registrar rapidamente (inclui remetente e
                # data, necessários para registrar também os e-mails 'ignorado').
                # INTERNALDATE incluido no fetch para registrar 'ignorado' com a data de
                # CHEGADA na caixa (mesma fonte do process_message) — alinha /emails ao
                # webmail. _rfc822_from_fetch tolera respostas IMAP intercaladas.
                # 🔴 Este `try` cobre SÓ o IMAP: falha aqui é transitória e o e-mail volta no
                # próximo run. O parse do cabeçalho vive em `_read_one`, no trecho protegido.
                _, hdr = mail.uid("fetch", uid,
                                  "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID FROM DATE)])")
                hdr_meta, hdr_raw = _rfc822_from_fetch(hdr)
            except Exception as e:
                log.warning(f"  [SKIP] UID {uid} — erro ao ler header: {e}")
                run.skipped_kw += 1
                continue

            header: dict = {}   # o que já se sabe do e-mail, caso o tratamento dele quebre
            try:
                _read_one(run, uid, hdr_meta, hdr_raw, header)
            except Exception as e:  # noqa: BLE001
                # Um e-mail não derruba o run: registra `falha` e segue para o próximo.
                _on_uid_crash(run, uid, header, e)

        _emit("concluído", total)
    finally:
        # Fechar a conexão nunca deve mascarar o erro original do run.
        try:
            mail.logout()
        except Exception:  # noqa: BLE001 — logout best-effort
            pass

    # Depois do logout: o envio do alerta fala SMTP e não deve segurar a conexão IMAP aberta.
    alert_outcome = _alert_stuck_emails(run)

    log.info("=" * 58)
    log.info(f"  Novos processados : {run.processed}")
    log.info(f"  Sem palavra-chave : {run.skipped_kw}")
    log.info(f"  Duplicados (skip) : {run.skipped_dup}")
    if run.crashed:
        log.error(f"  Com erro inesperado: {run.crashed} — registrado(s) como 'falha'; ver /erros")
    if api.aborted:
        log.info(f"  Adiados (API)     : {api.deferred} — API Anthropic indisponível")
    elif api.deferred:
        log.info(f"  Adiados (isolados): {api.deferred} — a API respondeu; só estes falharam")
    if api.quarantined:
        log.info(f"  Em quarentena     : {api.quarantined} — lido(s) em modo tolerante")
    if alert_outcome:
        log.info(f"  Alerta por e-mail : {alert_outcome}")
    log.info(f"  Log local         : {EMAILS_LOG}")
    log.info("=" * 58)

    return {
        "imap_user":       os.getenv("IMAP_USER"),
        "supabase_ok":     supabase_ok,
        "criteria":        criteria,
        "found":           len(uids),
        "processed":       run.processed,
        "skipped_keyword": run.skipped_kw,
        "skipped_dup":     run.skipped_dup,
        "crashed":         run.crashed,
        "new_subjects":    run.new_subjects,
        "dry_run":         dry_run,
        "api_aborted":     api.aborted,
        "api_error":       api.error,
        "deferred":        api.deferred,
        "isolated":        api.isolated,
        "quarantined":     api.quarantined,
        "alert":           alert_outcome,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Lê e-mails financeiros via IMAP — controle Supabase"
    )
    parser.add_argument("--days",      type=int, default=0,
        help="Processar e-mails dos últimos N dias (0 = não lidos)")
    parser.add_argument("--all",       action="store_true",
        help="Processar TODOS os e-mails (ignorando flag UNSEEN)")
    parser.add_argument("--dry-run",   action="store_true",
        help="Listar sem baixar anexos nem registrar")
    parser.add_argument("--mark-seen", action="store_true",
        help="Marcar e-mails como lidos após processar")
    args = parser.parse_args()

    try:
        summary = run_reader(days=args.days, all_=args.all,
                             dry_run=args.dry_run, mark_seen=args.mark_seen)
    except RuntimeError as e:
        log.exception(str(e))
        sys.exit(1)

    # Encerramento sem crash: remove o arquivo de crash vazio para não poluir logs/.
    _remove_empty_crash_log()
    sys.exit(exit_code_for(summary))


def exit_code_for(summary: dict) -> int:
    """Exit code do CLI a partir do resumo do run.

    0 = run completo. EXIT_API_UNAVAILABLE = e-mails financeiros ADIADOS porque a API
    Anthropic recusou: o run terminou, mas o pipeline NÃO cumpriu seu papel — tem de
    aparecer no Agendador e no Event Log (run_reader.ps1), não só no log.

    O motivo vai LITERAL na mensagem: a recusa tanto é crédito/autenticação (ação humana)
    quanto sobrecarga 529 / erro 500 (transitória, o próximo run tenta de novo). Uma frase
    fixa "verifique os créditos" mandava o operador conferir a fatura num soluço da API.

    🔴 O critério é HAVER e-mail adiado, não o breaker ter aberto: um único e-mail isolado
    (API saudável, só ele falhou) também é financeiro sem registro, e sair com 0 nesse caso
    recriaria o "Agendador verde com e-mail parado" de 2026-09-29.
    """
    deferred = summary.get("deferred", 0) or 0
    if summary.get("api_aborted") or deferred > 0:
        scope = ("API Anthropic recusou" if summary.get("api_aborted")
                 else "a API respondeu, mas a extração destes falhou")
        log.error(
            f"Saindo com exit {EXIT_API_UNAVAILABLE}: {deferred} e-mail(s) "
            f"financeiro(s) adiado(s) — {scope}: "
            f"{summary.get('api_error') or 'motivo não informado'}"
        )
        return EXIT_API_UNAVAILABLE
    return 0


def _remove_empty_crash_log() -> None:
    """Fecha e apaga o crash log se ele só tem o cabeçalho (nenhum crash gravado)."""
    if _crash_file is None or _CRASH_LOG is None:
        return
    try:
        faulthandler.disable()  # nunca deixar o handler apontando para um arquivo fechado
        _crash_file.close()
        if _CRASH_LOG.stat().st_size < 200:
            _CRASH_LOG.unlink(missing_ok=True)
    except OSError as e:
        log.warning(f"Não foi possível remover o crash log vazio {_CRASH_LOG}: {e}")


if __name__ == "__main__":
    main()

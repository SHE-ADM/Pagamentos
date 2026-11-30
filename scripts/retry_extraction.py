"""
retry_extraction.py — Re-executa extração para PDFs que falharam.

Dois modos:

1) Pendentes (padrão): e-mails com status 'pendente' (pdf_extracted=false e
   attachment_saved=true) — PDFs salvos mas nunca extraídos.

2) --from-errors: e-mails que GERARAM conta parcial ou nenhuma por falha de
   extração/validação (linhas em email_processing_errors: sem_valor,
   extracao_falhou, db_erro). Esses ficam com status 'extraído' e NÃO são
   pegos pelo modo padrão. Reprocessa o conjunto COMPLETO de PDFs do e-mail
   (via attachment_names) para preservar a ordem dos sufixos #N e deixar a
   deduplicação ignorar contas já gravadas; limpa os erros antigos só após o
   reprocessamento (se a API cair, o log de erro é preservado).

Nos dois modos o e-mail é PULADO, sem extrair nada, quando falta algum anexo
registrado no disco local ou quando um arquivo difere do Storage: nesses casos use
reprocess_message.py, que baixa de novo do IMAP.

Uso:
    py -3 scripts/retry_extraction.py                  # pendentes (status pendente)
    py -3 scripts/retry_extraction.py --dry-run        # lista pendentes sem extrair
    py -3 scripts/retry_extraction.py --from-errors    # reprocessa falhas em /erros
    py -3 scripts/retry_extraction.py --from-errors --dry-run
"""

import sys, json, argparse, logging, urllib.request, urllib.parse, urllib.error
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parents[1]
load_dotenv(BASE_DIR / ".env")

sys.path.insert(0, str(BASE_DIR / "skills" / "email-reader" / "scripts"))
from read_emails import (
    API_ERROR_TYPE, SupabaseControl, extract_and_store_accounts, held_suspect_guide,
    is_link_download_name, PDF_INBOX
)
from error_log_guard import (
    file_digest, resolved_error_ids, stored_state, tracking_error_writes,
)
from supabase_rest import RestError, rest_get

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("retry-extraction")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _patch_email_control(ctrl: SupabaseControl, record_id: int,
                          pdf_extracted: bool, extraction_csv: str | None,
                          status: str) -> bool:
    payload = {
        "pdf_extracted":  pdf_extracted,
        "extraction_csv": extraction_csv,
        "status":         status,
    }
    try:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{ctrl.base}/rest/v1/email_control?id=eq.{record_id}",
            data=data,
            headers={**ctrl.headers, "Prefer": "return=minimal"},
            method="PATCH",
        )
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        log.exception(f"Falha ao atualizar email_control id={record_id}")
        return False


def fetch_pending(ctrl: SupabaseControl) -> list:
    """Busca registros com pdf_extracted=false e attachment_saved=true."""
    try:
        req = urllib.request.Request(
            f"{ctrl.base}/rest/v1/email_control"
            "?pdf_extracted=eq.false&attachment_saved=eq.true"
            # sender_email/received_at NAO sao para o log: vao no email_ctx e acabam em
            # fiscal_document (Onda 3). Sem eles a linha nasce sem remetente (invisivel a
            # grupo restrito) e sem data (fora de QUALQUER consulta com recorte temporal).
            "&select=id,message_id,subject,sender_email,received_at,attachment_names,body_full",
            headers=ctrl.headers,
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception:
        log.exception("Erro ao buscar email_control")
        return []


def resolve_pdfs(attachment_names: str | None) -> list[Path]:
    """
    Converte attachment_names (pipe-separated) em lista de Paths existentes.
    Ignora arquivos não encontrados com aviso.
    """
    if not attachment_names:
        return []
    pdfs = []
    for name in attachment_names.split("|"):
        name = name.strip()
        p = PDF_INBOX / name
        if p.exists():
            pdfs.append(p)
        else:
            log.warning(f"  PDF não encontrado: {name}")
    return pdfs


def fetch_errors(ctrl: SupabaseControl) -> list:
    """TODAS as linhas de email_processing_errors (paginado: o PostgREST corta em 1000)."""
    try:
        return rest_get(
            ctrl.base, ctrl.headers,
            "email_processing_errors?select=id,gmail_message_id,sender_name,sender_email,"
            "subject,received_at,source_file,error_type",
            order="gmail_message_id.asc,id.asc")
    except RestError:
        log.exception("Erro ao buscar email_processing_errors")
        return []


def fetch_email_control_row(ctrl: SupabaseControl, message_id: str) -> dict | None:
    """email_control (id, attachment_names, subject, body_full) por message_id."""
    try:
        q = urllib.parse.quote(message_id, safe="")
        req = urllib.request.Request(
            f"{ctrl.base}/rest/v1/email_control"
            f"?message_id=eq.{q}&select=id,attachment_names,subject,body_full&limit=1",
            headers=ctrl.headers,
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.loads(r.read())
            return rows[0] if rows else None
    except Exception:
        log.exception(f"Erro ao buscar email_control para {message_id}")
        return None


def delete_errors_by_ids(ctrl: SupabaseControl, ids: list) -> bool:
    """Remove linhas de email_processing_errors pelos ids informados."""
    if not ids:
        return True
    try:
        id_list = ",".join(str(i) for i in ids)
        req = urllib.request.Request(
            f"{ctrl.base}/rest/v1/email_processing_errors?id=in.({id_list})",
            headers={**ctrl.headers, "Prefer": "return=minimal"},
            method="DELETE",
        )
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        log.exception("Falha ao remover erros antigos")
        return False


def _group_errors_by_message(errors: list) -> dict:
    """Agrupa linhas de erro por gmail_message_id (linhas + contexto)."""
    groups: dict[str, dict] = {}
    for e in errors:
        mid = e.get("gmail_message_id")
        if not mid:
            continue
        groups.setdefault(mid, {"rows": [], "ctx": e})["rows"].append(e)
    return groups


def _complete_set(attachment_names: "str | None") -> list:
    """Os arquivos locais de TODOS os anexos registrados; vazio se faltar algum.

    🔴 Conjunto parcial nao se extrai: o sufixo #N e posicional, e o arquivo que sobra tomaria
    o lugar (e a conta) do que falta."""
    expected = [n for n in str(attachment_names or "").split("|") if n.strip()]
    pdfs = resolve_pdfs(attachment_names)
    return pdfs if pdfs and len(pdfs) == len(expected) else []


def _all_attachments_found(ec: "dict | None", reprocessed: set) -> bool:
    """O conjunto lido agora cobre TODOS os anexos do e-mail?

    Sem linha em email_control (ou sem nomes) nao ha como saber — conta como incompleto. Com
    anexo vindo de LINK tambem: o link que falhou nao consta na lista."""
    expected = {n.strip() for n in str((ec or {}).get("attachment_names") or "").split("|")}
    expected.discard("")
    if any(is_link_download_name(n) for n in expected):
        return False
    return bool(expected) and expected <= reprocessed


def _check_against_storage(ctrl: SupabaseControl, pdfs: list) -> tuple:
    """Compara os arquivos locais com o Storage: `(verificados, bloqueados)`.

    Verificado = mesmo conteudo do anexo lido antes. Bloqueado = o bucket tem OUTRO conteudo
    com esse nome, ou nao da para conferir: o arquivo local pode ser outro documento, e
    extrai-lo criaria conta sob o Message-ID errado. Objeto AUSENTE nao bloqueia (nunca foi
    publicado) nem verifica."""
    verified, blocked = set(), []
    for p in pdfs:
        state, digest = stored_state(ctrl, p.name)
        if state == "ausente":
            continue
        if state == "ok" and digest == file_digest(p):
            verified.add(p.name)
        else:
            blocked.append(p.name)
    return verified, blocked


def _log_blocked(blocked: list) -> None:
    # O e-mail INTEIRO e pulado: tirar so um arquivo deslocaria o sufixo posicional #N, e o
    # upsert gravaria um documento por cima da conta de outro.
    log.warning(f"  Arquivo local difere do Storage ou não pôde ser conferido: {blocked} — "
                "e-mail pulado, erros preservados")


def _reprocess_one(ctrl: SupabaseControl, mid: str, g: dict, dry_run: bool) -> str:
    """Reprocessa um e-mail. Retorna 'ok' | 'failed' | 'skipped'."""
    ctx = g["ctx"]
    log.info(f"\n[{mid[:30]}] {(ctx.get('subject') or '')[:60]}")

    ec = fetch_email_control_row(ctrl, mid)
    pdfs = _complete_set((ec or {}).get("attachment_names"))
    if not pdfs:
        log.warning("  Anexos registrados indisponíveis ou incompletos (sem linha em "
                    "email_control, sem nomes ou arquivo ausente) — pulando; use "
                    "reprocess_message.py")
        return "skipped"

    verified, blocked = _check_against_storage(ctrl, pdfs)  # antes: retrato da leitura anterior
    if blocked:
        _log_blocked(blocked)
        return "skipped"

    if dry_run:
        log.info(f"  dry-run: {len(g['rows'])} erro(s) → {[p.name for p in pdfs]}")
        return "skipped"

    email_ctx = {
        "message_id":   mid,
        "sender_name":  ctx.get("sender_name"),
        "sender_email": ctx.get("sender_email"),
        "subject":      ctx.get("subject"),
        "received_at":  ctx.get("received_at"),
    }
    try:
        with tracking_error_writes(ctrl) as unwritten:
            csvs_ok, accounts_saved, _nonpayable, attachment_account = extract_and_store_accounts(
                pdfs, mid, ctrl, email_rec=email_ctx,
                body_text=(ec or {}).get("body_full") or ""
            )
        # Guia retida sem outra conta: o status nao pode virar 'extraído'.
        held = held_suspect_guide(email_ctx) and not (accounts_saved or attachment_account)
        if ec and csvs_ok and not held:
            _patch_email_control(ctrl, ec["id"], pdf_extracted=True,
                                 extraction_csv=" | ".join(csvs_ok), status="extraído")
        # Falhas persistentes sao re-logadas como linhas novas; removemos as
        # antigas (capturadas antes) para nao duplicar — salvo se alguma nova nao
        # foi gravada: ai a antiga e o unico registro que resta.
        if unwritten:
            log.warning(f"  {len(unwritten)} erro(s) novo(s) não gravado(s) — antigos preservados")
        else:
            # E-mail inteiro resolvido: conjunto completo relido E um anexo respondeu pelo
            # pagavel (conta nova OU duplicata de conta existente).
            solved = _all_attachments_found(ec, verified) and attachment_account
            delete_errors_by_ids(ctrl, resolved_error_ids(
                g["rows"], verified, whole_email_solved=solved,
                api_error_type=API_ERROR_TYPE))
    except Exception:
        log.exception(f"  Falha ao reprocessar {mid[:30]} — erros antigos preservados")
        return "failed"

    if accounts_saved:
        log.info(f"  ✓ {accounts_saved} conta(s) gravada(s)")
        return "ok"
    log.warning("  ✗ Nenhuma conta gerada (pode ser não-pagável legítimo)")
    return "failed"


def reprocess_from_errors(ctrl: SupabaseControl, dry_run: bool) -> None:
    """Reprocessa e-mails com falhas registradas em email_processing_errors.

    Agrupa por gmail_message_id e reprocessa o conjunto COMPLETO de PDFs do
    e-mail (via attachment_names) — preserva a ordem dos sufixos #N e deixa a
    deduplicação ignorar contas já gravadas, evitando sobrescrever a conta boa
    de um e-mail parcialmente extraído. Os erros antigos só são removidos APÓS o
    reprocessamento (preserva o log se a API estiver fora).
    """
    groups = _group_errors_by_message(fetch_errors(ctrl))
    log.info(f"E-mails com falhas registradas: {len(groups)}")
    if not groups:
        log.info("Nenhuma falha em email_processing_errors. Nada a fazer.")
        return

    tally = {"ok": 0, "failed": 0, "skipped": 0}
    for mid, g in groups.items():
        tally[_reprocess_one(ctrl, mid, g, dry_run)] += 1

    log.info(f"\n{'='*50}")
    log.info(f"  E-mails com conta recuperada : {tally['ok']}")
    log.info(f"  Sem conta (revisar)          : {tally['failed']}")
    log.info(f"  Pulados                      : {tally['skipped']}")
    log.info(f"{'='*50}")


def main():
    parser = argparse.ArgumentParser(description="Reprocessa extração de PDFs pendentes")
    parser.add_argument("--dry-run", action="store_true",
                        help="Lista sem extrair")
    parser.add_argument("--from-errors", action="store_true",
                        help="Reprocessa e-mails com falhas em email_processing_errors")
    args = parser.parse_args()

    ctrl = SupabaseControl()
    if not ctrl._available:
        log.error("Supabase indisponível — verifique SUPABASE_URL e SUPABASE_SERVICE_KEY no .env")
        sys.exit(1)

    if args.from_errors:
        reprocess_from_errors(ctrl, args.dry_run)
        return

    pending = fetch_pending(ctrl)
    log.info(f"Registros pendentes de extração: {len(pending)}")

    if not pending:
        log.info("Nenhum registro pendente. Nada a fazer.")
        return

    ok = failed = skipped = 0

    for rec in pending:
        rec_id    = rec["id"]
        msg_id    = rec["message_id"]
        subject   = rec.get("subject", "")[:60]
        att_names = rec.get("attachment_names")

        log.info(f"\n[{rec_id}] {subject}")

        pdfs = _complete_set(att_names)
        if not pdfs:
            log.warning("  Anexos incompletos em pdfs_inbox — pulando; use reprocess_message.py")
            skipped += 1
            continue

        _verified, blocked = _check_against_storage(ctrl, pdfs)
        if blocked:
            _log_blocked(blocked)
            skipped += 1
            continue

        if args.dry_run:
            log.info(f"  dry-run: {[p.name for p in pdfs]}")
            skipped += 1
            continue

        # `subject` (acima) e cortado em 60 chars para caber no log — aqui vai o valor INTEIRO,
        # porque este dict vira dado gravado (financial_account_control.subject e, desde a Onda
        # 3, fiscal_document.subject), nao texto de console.
        email_ctx = {
            "message_id":   msg_id,
            "subject":      rec.get("subject"),
            "sender_email": rec.get("sender_email"),
            "received_at":  rec.get("received_at"),
        }
        csvs_ok, accounts_saved, _nonpayable, attachment_account = extract_and_store_accounts(
            pdfs, msg_id, ctrl, email_rec=email_ctx, body_text=rec.get("body_full") or ""
        )

        if held_suspect_guide(email_ctx) and not (accounts_saved or attachment_account):
            _patch_email_control(ctrl, rec_id, pdf_extracted=bool(csvs_ok),
                                 extraction_csv=" | ".join(csvs_ok) or None, status="falha")
            log.warning("  ✗ Guia federal suspeita retida — status → falha (ver /erros)")
            failed += 1
        elif csvs_ok:
            extraction_csv = " | ".join(csvs_ok)
            _patch_email_control(ctrl, rec_id,
                                  pdf_extracted=True,
                                  extraction_csv=extraction_csv,
                                  status="extraído")
            log.info(f"  ✓ {accounts_saved} conta(s) gravada(s) — status → extraído")
            ok += 1
        else:
            log.warning("  ✗ Extração falhou — status mantido como 'pendente'")
            failed += 1

    log.info(f"\n{'='*50}")
    log.info(f"  Extraídos com sucesso : {ok}")
    log.info(f"  Falhas de extração    : {failed}")
    log.info(f"  Pulados               : {skipped}")
    log.info(f"{'='*50}")


if __name__ == "__main__":
    main()

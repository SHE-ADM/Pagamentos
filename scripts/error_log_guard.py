"""Guardas do log de erros nos reprocessadores.

Quem reprocessa um e-mail apaga os erros ANTIGOS. Quatro regras, num lugar so:

1. Se a gravacao do erro NOVO falhar (rede), apagar o antigo deixa o documento sem conta e sem
   registro. `register_error` devolve False nesse caso — `tracking_error_writes` o observa.
2. So sai o erro que o reprocessamento resolveu (`resolved_error_ids`).
3. A limpeza propria do leitor (`delete_errors`) fica suspensa enquanto o script decide
   (`holding_error_cleanup`).
4. "Relido" se prova pelo CONTEUDO contra a copia do Storage (`stored_digest`). O nome nao
   identifica o documento: o leitor reaproveita `..._link.pdf` quando um link falha, e o disco
   local pode ter outro arquivo com o mesmo nome.
"""
import hashlib
import logging
import os
from contextlib import contextmanager

from supabase_rest import storage_download

log = logging.getLogger("error-log-guard")


def file_digest(path) -> "str | None":
    """SHA-256 do arquivo local; None quando nao ha como ler."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def stored_state(ctrl, name: str) -> tuple:
    """`(estado, SHA-256)` do anexo publicado no Storage pela leitura anterior.

    Estados de `storage_download`: "ok" (com o digest), "ausente" e "erro" (digest None). O
    bucket e o mesmo do leitor (`SUPABASE_STORAGE_BUCKET`)."""
    bucket = os.getenv("SUPABASE_STORAGE_BUCKET", "attachments")
    estado, dados, detalhe = storage_download(ctrl.base, ctrl.headers, bucket, name)
    if estado == "erro":
        log.warning(f"Sem a cópia do Storage de {name}: {detalhe}")
    return estado, hashlib.sha256(dados).hexdigest() if estado == "ok" else None


def stored_digest(ctrl, name: str) -> "str | None":
    """Digest da copia do Storage; None conta como "nao ha como provar a releitura".

    Chamar ANTES de reprocessar: o retrato e o da leitura anterior, nao o que a execucao atual
    publicar."""
    return stored_state(ctrl, name)[1]


@contextmanager
def tracking_error_writes(ctrl):
    """Entrega a lista (viva) dos `error_type` cuja gravação FALHOU dentro do bloco."""
    failures: list = []
    original = ctrl.register_error

    def tracked(email_rec, error_type, *args, **kwargs):
        written = original(email_rec, error_type, *args, **kwargs)
        if written is False:
            failures.append(error_type)
        return written

    ctrl.register_error = tracked
    try:
        yield failures
    finally:
        ctrl.register_error = original


@contextmanager
def holding_error_cleanup(ctrl):
    """Suspende `ctrl.delete_errors` dentro do bloco.

    O `process_message` apaga o marcador de API ao concluir — mesmo quando a conclusao foi uma
    excecao tratada ou quando um erro novo nao foi gravado."""
    original = ctrl.delete_errors
    ctrl.delete_errors = lambda *args, **kwargs: None
    try:
        yield
    finally:
        ctrl.delete_errors = original


def resolved_error_ids(rows: list, reread: set, *, whole_email_solved: bool,
                       api_error_type: str) -> list:
    """Erros que o reprocessamento de fato resolveu.

    🔴 Nunca todos os do e-mail: apagar erro nao refeito faz o documento sumir sem conta e
    sem registro. Erro de ARQUIVO sai quando o arquivo foi relido. Erro do E-MAIL (sem arquivo)
    e o de API — que mantem a janela de leitura aberta — so saem quando o e-mail inteiro foi
    resolvido, criterio que cada script define."""
    def solved(row):
        if row.get("error_type") == api_error_type or not row.get("source_file"):
            return whole_email_solved
        return row["source_file"] in reread

    return [r["id"] for r in rows if solved(r)]

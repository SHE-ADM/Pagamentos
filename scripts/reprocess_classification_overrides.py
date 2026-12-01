"""
reprocess_classification_overrides.py — Aplica RETROATIVAMENTE a CLASSIFICACAO CONTABIL
por tipo de documento (mesma logica/fonte unica da extracao de e-mail:
read_emails.resolve_forced_classification).

  GUIA TRIBUTARIA (_is_tax_document)  -> relacionada ao plano de contas pelo TIPO/CONTEXTO do
    imposto (_resolve_tax_chart_code -> classification_for_account_code); precedencia MAXIMA,
    write-back True. Ex.: DAS/GNRE/DARE/DAM-DUAM/IPTU/IRRF/ICMS/ISS -> a conta "X a Recolher"
    correspondente (ver "Classificacao contabil FORCADA" no CLAUDE.md).
  TRANSPORTE (cte/frete, NAO-tributario) -> cost_center_id=4, chart_account_id=339 (write-back).

Deteccao por ASSUNTO + DESCRICAO do documento + REMETENTE. So altera a conta quando a
classificacao diverge da atual.

Contas da CADEIA DE REEMBOLSO (sk 1262) sao puladas inteiras: o leitor as mantem na
classificacao do cadastro, e a marca que ele usa para isso nao e' persistida.

As contas de `_HELD_ACCOUNT_IDS` nunca sao alteradas (decisao do usuario); a saida lista as que
a regra mudaria. Elas nao definem o cadastro do fornecedor.

WRITE-BACK no supplier: vale a conta MAIS RECENTE (maior id) NAO CANCELADA que casa uma
regra, e so quando ELA muda nesta execucao — uma conta antiga nunca devolve o cadastro a uma
classificacao anterior. Nunca ocorre para a OTIMOTEX (sk=1). Fornecedor de FUNCIONARIO nao
guarda classificacao (migration 070): e' relatado a parte e as contas dele mudam normalmente.

Os fornecedores sao gravados ANTES das contas. Nada se grava sem LER o cadastro, e a gravacao
e' conferida na resposta do banco; se falhar, as contas dele ficam como estao (reexecutar
tenta de novo) e o exit e' 1. Plano de contas ilegivel aborta antes de qualquer gravacao.

CUIDADO: documentos MAL-ROTULADOS (boleto de fornecedor gravado como dare/dae) serao
reclassificados como imposto — revise o dry-run e corrija o document_type antes, se necessario.

Uso:
    py -3 scripts/reprocess_classification_overrides.py --dry-run   # so lista o que faria
    py -3 scripts/reprocess_classification_overrides.py             # aplica
"""

import sys, json, argparse, logging, http.client, urllib.request
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parents[1]
load_dotenv(BASE_DIR / ".env")
sys.path.insert(0, str(BASE_DIR / "skills" / "email-reader" / "scripts"))
import read_emails as R  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger("reprocess-classification")
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_PAGE = 1000  # PostgREST devolve no maximo ~1000 linhas por request; pagina por offset.

# Cadeia de reembolso (sk 1262, Dr. Ricardo). Constante propria, e nao a exclusao tributaria
# do leitor: aquela ainda permite transporte, e aqui NENHUMA regra pode tocar a conta.
_SKIPPED_SK_SUPPLIERS = frozenset({1262})

_STATUS_ID_CANCELADO = 9  # dimensao `status`: cancelada nao define o cadastro

# Contas que o usuario decidiu NAO reclassificar (2026-11-30): DAR/DARE do sk 1354, sem
# confirmacao contabil do plano que a regra proporia. Exclusao por id: apos limpeza da base com
# RESTART IDENTITY a numeracao recomeca e esta lista tem de ser esvaziada.
_HELD_ACCOUNT_IDS = frozenset({1624, 1627, 1633, 1669, 1713, 1714, 1758, 1855})

# Espelho do predicado da trigger da migration 070 (normalize_search LIKE '%funcionario%');
# paridade travada por teste. A resposta da gravacao segue sendo a palavra final.
_EMPLOYEE_MARKER = "funcionario"

# Falhas de I/O esperadas: rede/HTTP (OSError), resposta cortada e JSON invalido.
_IO_ERRORS = (OSError, http.client.HTTPException, ValueError)


class SupplierError(RuntimeError):
    """Nao foi possivel ler ou gravar o cadastro de UM fornecedor."""


def _get(ctrl, path: str) -> list:
    req = urllib.request.Request(ctrl.base + "/rest/v1/" + path, headers=ctrl.headers)
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def _get_all(ctrl, path: str) -> list:
    """GET paginado por offset (une 'path' com &limit/&offset)."""
    rows, offset = [], 0
    sep = "&" if "?" in path else "?"
    while True:
        page = _get(ctrl, f"{path}{sep}limit={_PAGE}&offset={offset}")
        rows.extend(page)
        if len(page) < _PAGE:
            return rows
        offset += _PAGE


def _patch_account_classification(ctrl, fac_id: int, cost_center_id: int, chart_account_id: int) -> None:
    body = json.dumps({"cost_center_id": cost_center_id,
                       "chart_account_id": chart_account_id}).encode()
    req = urllib.request.Request(
        ctrl.base + f"/rest/v1/financial_account_control?id=eq.{fac_id}",
        data=body, method="PATCH",
        headers={**ctrl.headers, "Prefer": "return=minimal"})
    urllib.request.urlopen(req, timeout=15)


class _ChartAccounts:
    """Plano de contas carregado de uma vez, com a interface que o resolvedor do leitor usa.

    O metodo do leitor devolve (0, 0) tanto para "codigo ausente" quanto para falha de
    leitura. Aqui isso mudaria o resultado em silencio: a conta sairia da regra, e uma mais
    antiga passaria a definir o cadastro. Falha de leitura propaga e aborta o script."""

    def __init__(self, ctrl):
        rows = _get_all(ctrl, "financial_chart_of_account?select=chart_account_id,"
                              "cost_center_id,account_code&order=chart_account_id")
        if not rows:
            raise RuntimeError("plano de contas vazio — nada a classificar com seguranca")
        self._by_code: dict = {}
        for row in rows:
            self._by_code.setdefault(row.get("account_code"),
                                     (int(row.get("cost_center_id") or 0),
                                      int(row.get("chart_account_id") or 0)))

    def classification_for_account_code(self, account_code: str) -> "tuple[int, int]":
        return self._by_code.get(account_code, (0, 0))


def _pair(row: dict) -> "tuple[int, int]":
    return (int(row.get("cost_center_id") or 0), int(row.get("chart_account_id") or 0))


def _read_supplier(ctrl, sk: int) -> "tuple[tuple[int, int], bool]":
    """(classificacao atual, e_funcionario). Falha ou cadastro ausente LEVANTA: sem saber o
    valor atual nao ha como avisar o que seria sobrescrito."""
    try:
        rows = _get(ctrl, f"supplier?sk_supplier=eq.{int(sk)}"
                          "&select=cost_center_id,chart_account_id,trade_name")
        if not rows:
            raise SupplierError("cadastro nao encontrado")
        row = rows[0]
        return _pair(row), _EMPLOYEE_MARKER in R._ns_body(row.get("trade_name") or "")
    except _IO_ERRORS as e:
        raise SupplierError(f"falha ao ler o cadastro: {e}") from e


def _write_supplier(ctrl, sk: int, cc: int, ca: int) -> "tuple[int, int]":
    """PATCH do cadastro. Retorna o par que o BANCO gravou (uma trigger pode altera-lo);
    nenhuma linha afetada ou falha de I/O LEVANTA."""
    body = json.dumps({"cost_center_id": cc, "chart_account_id": ca}).encode()
    req = urllib.request.Request(
        ctrl.base + f"/rest/v1/supplier?sk_supplier=eq.{int(sk)}"
                    "&select=cost_center_id,chart_account_id",
        data=body, method="PATCH",
        headers={**ctrl.headers, "Prefer": "return=representation"})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            rows = json.loads(response.read())
        if not isinstance(rows, list) or len(rows) != 1:
            raise SupplierError("a gravacao nao afetou o cadastro")
        return _pair(rows[0])
    except _IO_ERRORS as e:
        raise SupplierError(f"falha ao gravar o cadastro: {e}") from e


def _apply_account_change(ctrl, acc: dict, cc: int, ca: int, dry_run: bool) -> None:
    """Grava a nova classificacao na conta (o chamador ja garantiu que ela diverge)."""
    fac_id = acc["id"]
    # O sk identifica na saida as contas de fornecedor com regra propria (ex.: sk 1204).
    conta = f"conta id={fac_id} sk={acc.get('sk_supplier')} [{acc.get('document_type')}]"
    if dry_run:
        log.info(f"(dry-run) {conta} "
                 f"cc {acc.get('cost_center_id')}->{cc} / ca {acc.get('chart_account_id')}->{ca}")
    else:
        _patch_account_classification(ctrl, fac_id, cc, ca)
        log.info(f"{conta} -> cc={cc} ca={ca}")


def _track_latest(acc: dict, cc: int, ca: int, write_back: bool, diverges: bool,
                  latest: dict, divergent: set) -> None:
    """Guarda, por fornecedor, a regra da ultima conta vista (a leitura vem em ordem de id):
    (cc, ca, essa_conta_muda, id). Nunca OTIMOTEX sk=1."""
    sk = acc.get("sk_supplier")
    if not (write_back and sk and sk != R.OTIMOTEX_SK_SUPPLIER):
        return
    if acc.get("status_id") == _STATUS_ID_CANCELADO:
        return
    if sk in latest and latest[sk][:2] != (cc, ca):
        divergent.add(sk)
    latest[sk] = (cc, ca, diverges, acc["id"])


def plan_reclassification(ctrl) -> "tuple[list, dict]":
    """So LE. Retorna (contas a alterar [(conta, cc, ca)], write-backs {sk_supplier: (cc, ca)}).

    O write-back de um fornecedor so existe quando a conta MAIS RECENTE nao cancelada dele
    que casa uma regra muda: se ela ja esta certa, uma conta antiga nao reverte o cadastro."""
    chart = _ChartAccounts(ctrl)
    # order=id: paginacao estavel e, por consequencia, "mais recente" = ultima lida.
    rows = _get_all(ctrl, "financial_account_control?select=id,document_type,subject,"
                          "description,sender_email,cost_center_id,chart_account_id,sk_supplier,"
                          "status_id"
                          "&order=id")
    log.info(f"contas avaliadas: {len(rows)}")

    changes: list = []
    latest: dict = {}
    divergent: set = set()
    skipped = 0
    held_ids: list = []
    for acc in rows:
        if acc.get("sk_supplier") in _SKIPPED_SK_SUPPLIERS:
            skipped += 1
            continue
        # sender_email alimenta a regra GNRE @lebianco -> ICMS-ST; sk_supplier permite a
        # exclusao de fornecedores nao-tributarios — mesma logica da extracao.
        override = R.resolve_forced_classification(
            chart, acc.get("document_type"), acc.get("subject"), acc.get("description"),
            sender_email=acc.get("sender_email"), sk_supplier=acc.get("sk_supplier"))
        if not override:
            continue
        cc, ca, write_back = override
        diverges = (acc.get("cost_center_id"), acc.get("chart_account_id")) != (cc, ca)
        if diverges and acc["id"] in _HELD_ACCOUNT_IDS:
            # Segue em _track_latest como "nao muda": se for a mais recente, uma conta mais
            # antiga nao pode passar a definir o cadastro.
            held_ids.append(acc["id"])
            diverges = False
        if diverges:
            changes.append((acc, cc, ca))
        _track_latest(acc, cc, ca, write_back, diverges, latest, divergent)
    log.info(f"contas da cadeia de reembolso puladas: {skipped}")
    log.info(f"contas excluidas por decisao: {len(held_ids)} {held_ids}")
    for sk in sorted(divergent):
        cc, ca, _, last_id = latest[sk]
        log.warning(f"fornecedor {sk} com classificacoes divergentes entre contas — prevalece "
                    f"a conta mais recente (id={last_id}): {cc}/{ca}")
    writebacks = {sk: (cc, ca) for sk, (cc, ca, diverges, _) in latest.items() if diverges}
    return changes, writebacks


def apply_supplier_writebacks(ctrl, writebacks: dict, dry_run: bool) -> "tuple[int, int, set]":
    """Grava a classificacao nos fornecedores. Retorna (gravados, recusados pela regra de
    funcionario, sk dos que FALHARAM). Cadastro que ja tem a classificacao nao e' regravado
    nem contado. No dry-run, "gravados" = a gravar.

    🔴 ESTE SCRIPT NAO ENXERGA A PROCEDENCIA DO FORNECEDOR. No pipeline,
    `apply_forced_classification` SUPRIME o write-back quando o sk_supplier veio de um
    sinal FRACO (fallback 1b — o e-mail de quem ENCAMINHOU a guia): a guia e' do FISCO,
    nao do despachante. Aqui a marca `_supplier_signal` nao existe — ela e' efemera e nao
    e' persistida —, entao uma conta gravada por aquele caminho volta a ser candidata a
    write-back, e a exclusao `TAX_CLASSIFICATION_EXCLUDED_SK_SUPPLIERS` so protege quem ja
    foi descoberto e cadastrado a mao.

    A protecao aqui e' de VISIBILIDADE, nao automatica: todo write-back que SOBRESCREVE
    uma classificacao ja cadastrada e' marcado com [SOBRESCREVE], com o valor antigo e o
    novo, e aparece no --dry-run. Curadoria destruida em silencio era o risco; uma linha
    de log que o operador le antes de confirmar e' o que o torna uma decisao."""
    pre = "(dry-run) " if dry_run else ""
    updated = refused = 0
    failed: set = set()
    for sk, (cc, ca) in sorted(writebacks.items()):
        try:
            atual, funcionario = _read_supplier(ctrl, sk)
            if atual == (cc, ca):
                continue
            saved = None
            if not (funcionario or dry_run):
                saved = _write_supplier(ctrl, sk, cc, ca)
        except SupplierError:
            log.exception(f"{pre}supplier sk={sk} NAO gravado (cc={cc} ca={ca}) — as contas "
                          "dele ficam como estao; reexecute o script")
            failed.add(sk)
            continue
        # (0, 0) na resposta = a trigger 070 zerou um funcionario que o espelho nao previu.
        if funcionario or saved == (0, 0):
            log.info(f"{pre}supplier sk={sk} sem classificacao no cadastro: funcionario "
                     "(migration 070)")
            refused += 1
            continue
        if saved is not None and saved != (cc, ca):
            log.error(f"supplier sk={sk} ficou com {saved[0]}/{saved[1]} em vez de {cc}/{ca}")
            failed.add(sk)
            continue
        aviso = (f"  [SOBRESCREVE] curadoria atual {atual[0]}/{atual[1]} -> {cc}/{ca} "
                 f"— confira se o sk {sk} e' o CREDOR e nao um intermediario/despachante"
                 if any(atual) else "")
        log.info(f"{pre}supplier sk={sk} -> cc={cc} ca={ca}{aviso}")
        updated += 1
    return updated, refused, failed


def apply_account_changes(ctrl, changes: list, dry_run: bool, held: set) -> int:
    """Aplica o plano nas contas, exceto as dos fornecedores em `held` (write-back falhou):
    alterar a conta apagaria a divergencia que faz a reexecucao tentar o cadastro de novo."""
    applied = 0
    for acc, cc, ca in changes:
        if acc.get("sk_supplier") in held:
            continue
        _apply_account_change(ctrl, acc, cc, ca, dry_run)
        applied += 1
    return applied


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Backfill das regras de classificacao contabil forcada (IRRF/DUIMP/ICMS/transporte)")
    ap.add_argument("--dry-run", action="store_true", help="Lista sem alterar")
    args = ap.parse_args()

    ctrl = R.SupabaseControl()
    if not ctrl._available:
        log.error("Supabase indisponivel — verifique SUPABASE_URL e SUPABASE_SERVICE_KEY no .env")
        sys.exit(1)

    log.info("=" * 60)
    log.info("Reclassificando contas por tipo de documento (IRRF/DUIMP/ICMS/transporte)")
    changes, writebacks = plan_reclassification(ctrl)

    # Fornecedores ANTES das contas: uma interrupcao no meio das contas nao perde o cadastro.
    log.info("=" * 60)
    log.info("Write-back da classificacao nos fornecedores (exceto OTIMOTEX sk=1)")
    suppliers, refused, failed = apply_supplier_writebacks(ctrl, writebacks, args.dry_run)

    log.info("=" * 60)
    log.info("Contas")
    changed = apply_account_changes(ctrl, changes, args.dry_run, failed)

    log.info("=" * 60)
    pre = "(dry-run) " if args.dry_run else ""
    log.info(f"  {pre}Contas reclassificadas   : {changed}")
    log.info(f"  {pre}Fornecedores atualizados : {suppliers}")
    if refused:
        log.info(f"  {pre}Funcionarios sem gravacao: {refused}")
    if failed:
        log.error(f"  Fornecedores com FALHA   : {len(failed)} — sk {sorted(failed)}; "
                  f"contas retidas: {len(changes) - changed}")
    log.info("=" * 60)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()

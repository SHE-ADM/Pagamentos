"""`scripts/reprocess_classification_overrides.py` executado de ponta a ponta, sem rede.

O dublê fica no `urlopen`: leitura paginada, leitura estrita e gravacao conferida do cadastro
rodam de verdade. Garantias: o write-back vale para a conta mais recente NAO CANCELADA e so
quando ela muda; nada se grava sem ler; nao se declara sucesso que o banco nao confirmou; a
cadeia de reembolso (sk 1262) nao e' tocada por regra nenhuma.
"""

import http.client
import io
import json
import re
import sys
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT / "skills" / "email-reader" / "scripts"))

import reprocess_classification_overrides as S  # noqa: E402

_LOG = "reprocess-classification"
_TRANSPORT = (4, 339)
_CHART = [{"account_code": "4.4.02", "cost_center_id": 3, "chart_account_id": 49},
          {"account_code": "4.3.05", "cost_center_id": 3, "chart_account_id": 11}]


class _Ctrl:
    _available = True
    base = "https://exemplo.supabase.co"
    headers: dict = {}


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Server:
    """PostgREST minimo. `suppliers`: {sk: (cc, ca)} ou {sk: (cc, ca, trade_name)}."""

    def __init__(self, accounts=(), suppliers=None, chart=_CHART):
        self.accounts = [dict(a) for a in accounts]
        self.chart = list(chart)
        self.suppliers = {}
        for sk, value in (suppliers or {}).items():
            name = value[2] if len(value) > 2 else "FORNECEDOR LTDA"
            self.suppliers[sk] = {"cost_center_id": value[0], "chart_account_id": value[1],
                                  "trade_name": name}
        for acc in self.accounts:
            self.suppliers.setdefault(acc["sk_supplier"], {
                "cost_center_id": 0, "chart_account_id": 0, "trade_name": "FORNECEDOR LTDA"})
        self.fail_read: dict = {}   # sk -> excecao levantada no GET do cadastro
        self.fail_write: dict = {}  # sk -> excecao levantada no PATCH do cadastro
        self.stored: dict = {}      # sk -> par que uma trigger grava no lugar do enviado
        self.fail_chart = None
        self.events: list = []
        self.paths: list = []

    def supplier_pair(self, sk):
        row = self.suppliers[sk]
        return (row["cost_center_id"], row["chart_account_id"])

    def writes(self, kind):
        return [e[1:] for e in self.events if e[0] == kind]

    def urlopen(self, req, timeout=None):
        url = urllib.parse.urlsplit(req.full_url)
        table = url.path.rsplit("/", 1)[-1]
        query = dict(urllib.parse.parse_qsl(url.query))
        method = req.get_method()
        self.paths.append((method, table, url.query))
        if table == "financial_chart_of_account":
            if self.fail_chart:
                raise self.fail_chart
            return self._page(self.chart, query)
        if table == "financial_account_control" and method == "GET":
            return self._page(self.accounts, query)
        if table == "financial_account_control":
            acc_id = int(query["id"].removeprefix("eq."))
            body = json.loads(req.data)
            self.events.append(("account", acc_id, body["cost_center_id"], body["chart_account_id"]))
            for acc in self.accounts:
                if acc["id"] == acc_id:
                    acc.update(body)
            return _Response(b"")
        assert table == "supplier", table
        sk = int(query["sk_supplier"].removeprefix("eq."))
        if method == "GET":
            if sk in self.fail_read:
                raise self.fail_read[sk]
            rows = [self.suppliers[sk]] if sk in self.suppliers else []
            return _Response(json.dumps(rows).encode())
        assert req.headers["Prefer"] == "return=representation"
        if sk in self.fail_write:
            raise self.fail_write[sk]
        if sk not in self.suppliers:
            return _Response(b"[]")
        body = json.loads(req.data)
        self.events.append(("supplier", sk, body["cost_center_id"], body["chart_account_id"]))
        if sk in self.stored:
            body = dict(zip(("cost_center_id", "chart_account_id"), self.stored[sk]))
        self.suppliers[sk].update(body)
        return _Response(json.dumps([self.suppliers[sk]]).encode())

    @staticmethod
    def _page(rows, query):
        start, limit = int(query["offset"]), int(query["limit"])
        # Como o PostgREST, devolve SO as colunas pedidas: omitir uma no `select` aparece aqui.
        cols = query["select"].split(",")
        page = [{c: row[c] for c in cols} for row in rows[start:start + limit]]
        return _Response(json.dumps(page).encode())


def _conta(id_, sk, pair, doc="dar / dare", subject="", status=8):
    return {"id": id_, "sk_supplier": sk, "document_type": doc, "subject": subject,
            "description": "", "sender_email": "x@exemplo.com", "status_id": status,
            "cost_center_id": pair[0], "chart_account_id": pair[1]}


def _importacao(id_, sk, pair, **kw):
    # "ICMS importacao" resolve 4.3.05 (3, 11); a guia sem texto resolve 4.4.02 (3, 49).
    return _conta(id_, sk, pair, subject="ICMS Importação DUIMP", **kw)


def _http_500():
    return urllib.error.HTTPError("u", 500, "erro", {}, io.BytesIO(b"simulado"))


class _Base(unittest.TestCase):

    def run_main(self, server, *argv):
        """Executa main() e devolve (exit_code, log)."""
        code = 0
        with patch.object(S.urllib.request, "urlopen", server.urlopen), \
             patch.object(S.R, "SupabaseControl", _Ctrl), \
             patch.object(sys, "argv", ["script", *argv]), \
             self.assertLogs(_LOG, level="INFO") as logs:
            try:
                S.main()
            except SystemExit as e:
                code = e.code
        return code, "\n".join(logs.output)


class WriteBackDaContaMaisRecenteTest(_Base):

    def test_leitura_pede_ordem_por_id_e_pagina(self):
        server = _Server([_conta(i, 50, (3, 49)) for i in (1, 2, 3)])
        with patch.object(S, "_PAGE", 2):
            _, log = self.run_main(server, "--dry-run")
        reads = [q for m, t, q in server.paths if t == "financial_account_control"]
        self.assertEqual(len(reads), 2)
        self.assertTrue(all("order=id&" in q for q in reads), reads)
        self.assertIn("contas avaliadas: 3", log)

    def test_conta_antiga_que_muda_nao_reverte_o_cadastro(self):
        server = _Server([_conta(1, 50, (0, 0)), _importacao(2, 50, (3, 11))], {50: (3, 11)})
        self.run_main(server)
        self.assertEqual(server.writes("account"), [(1, 3, 49)])
        self.assertEqual(server.writes("supplier"), [])

    def test_conta_que_nao_muda_nao_regrava_o_cadastro(self):
        server = _Server([_conta(1, 50, (3, 49))], {50: (9, 61)})
        self.run_main(server)
        self.assertEqual(server.events, [])

    def test_prevalece_a_mais_recente_entre_as_que_mudam(self):
        server = _Server([_conta(1, 50, (0, 0)), _importacao(2, 50, (0, 0))], {50: (9, 61)})
        _, log = self.run_main(server)
        self.assertEqual(server.writes("supplier"), [(50, 3, 11)])
        self.assertIn("[SOBRESCREVE]", log)
        self.assertIn("prevalece a conta mais recente (id=2): 3/11", log)
        self.assertEqual(log.count("classificacoes divergentes"), 1)

    def test_cancelada_nao_define_o_cadastro_mas_a_conta_muda(self):
        rows = [_conta(1, 50, (0, 0)), _importacao(2, 50, (0, 0), status=9)]
        server = _Server(rows)
        self.run_main(server)
        self.assertEqual(server.writes("supplier"), [(50, 3, 49)])
        self.assertEqual(server.writes("account"), [(1, 3, 49), (2, 3, 11)])

    def test_cancelada_nova_nao_impede_a_valida_anterior_de_ficar_sem_gravacao(self):
        # A valida mais recente ja esta certa: a antiga que muda nao grava, mesmo com uma
        # cancelada posterior.
        rows = [_conta(1, 50, (0, 0)), _importacao(2, 50, (3, 11)),
                _conta(3, 50, (0, 0), status=9)]
        server = _Server(rows, {50: (3, 11)})
        self.run_main(server)
        self.assertEqual(server.writes("supplier"), [])

    def test_so_canceladas_nao_gravam_o_cadastro(self):
        server = _Server([_conta(1, 50, (0, 0), status=9)])
        self.run_main(server)
        self.assertEqual(server.writes("supplier"), [])
        self.assertEqual(server.writes("account"), [(1, 3, 49)])

    def test_otimotex_nunca_recebe_write_back(self):
        server = _Server([_conta(1, S.R.OTIMOTEX_SK_SUPPLIER, (0, 0))])
        self.run_main(server)
        self.assertEqual(len(server.writes("account")), 1)
        self.assertEqual(server.writes("supplier"), [])


class LeituraEGravacaoDoCadastroTest(_Base):

    def _duas(self):
        return _Server([_conta(1, 50, (0, 0)), _conta(2, 60, (0, 0))], {50: (9, 61)})

    def assert_retido(self, server, code, log):
        self.assertEqual(code, 1)
        self.assertIn("supplier sk=50 NAO gravado", log)
        self.assertNotIn("supplier sk=50 -> ", log)
        self.assertRegex(log, r"Fornecedores atualizados : 1")
        self.assertRegex(log, r"Fornecedores com FALHA   : 1 .*contas retidas: 1")
        self.assertEqual(server.supplier_pair(50), (9, 61))
        # A conta do fornecedor que falhou fica como esta; a do outro e' gravada.
        self.assertEqual(server.writes("account"), [(2, 3, 49)])

    def test_falha_de_leitura_nao_grava_as_cegas(self):
        for erro in (_http_500(), urllib.error.URLError("sem rede"), TimeoutError(),
                     http.client.IncompleteRead(b"")):
            with self.subTest(erro=type(erro).__name__):
                server = self._duas()
                server.fail_read[50] = erro
                code, log = self.run_main(server)
                self.assert_retido(server, code, log)
                self.assertNotIn(50, [e[0] for e in server.writes("supplier")])

    def test_cadastro_ausente_e_falha(self):
        # O dry-run tambem: sem gravacao para recusar, so a leitura estrita denuncia.
        for argv, contas in (((), [(2, 3, 49)]), (("--dry-run",), [])):
            with self.subTest(argv=argv):
                server = self._duas()
                del server.suppliers[50]
                code, log = self.run_main(server, *argv)
                self.assertEqual(code, 1)
                self.assertIn("supplier sk=50 NAO gravado", log)
                self.assertEqual(server.writes("account"), contas)

    def test_falha_de_leitura_reprova_tambem_o_dry_run(self):
        server = self._duas()
        server.fail_read[50] = _http_500()
        code, log = self.run_main(server, "--dry-run")
        self.assertEqual((code, server.events), (1, []))
        self.assertIn("(dry-run) supplier sk=50 NAO gravado", log)

    def test_falha_de_gravacao_sai_com_1_sem_linha_de_sucesso(self):
        server = self._duas()
        server.fail_write[50] = _http_500()
        code, log = self.run_main(server)
        self.assert_retido(server, code, log)

    def test_gravacao_que_nao_afeta_linha_e_falha(self):
        server = self._duas()
        original = server.urlopen

        def sem_linha(req, timeout=None):
            if req.get_method() == "PATCH" and "supplier?sk_supplier=eq.50&" in req.full_url:
                return _Response(b"[]")
            return original(req, timeout)

        server.urlopen = sem_linha
        code, log = self.run_main(server)
        self.assert_retido(server, code, log)

    def test_banco_que_grava_outro_valor_e_falha(self):
        server = _Server([_conta(1, 50, (0, 0))])
        server.stored[50] = (7, 7)
        code, log = self.run_main(server)
        self.assertEqual(code, 1)
        self.assertIn("ficou com 7/7 em vez de 3/49", log)
        self.assertEqual(server.writes("account"), [])

    def test_reexecucao_depois_da_falha_grava_o_que_faltou(self):
        server = _Server([_conta(1, 50, (0, 0))])
        server.fail_write[50] = _http_500()
        self.run_main(server)
        server.fail_write.clear()
        code, _ = self.run_main(server)
        self.assertEqual(code, 0)
        self.assertEqual(server.supplier_pair(50), (3, 49))
        self.assertEqual(server.writes("account"), [(1, 3, 49)])

    def test_cadastro_ja_certo_nao_e_gravado_nem_contado(self):
        server = _Server([_conta(1, 50, (0, 0))], {50: (3, 49)})
        _, log = self.run_main(server)
        self.assertEqual(server.writes("supplier"), [])
        self.assertRegex(log, r"Fornecedores atualizados : 0")

    def test_fornecedor_e_gravado_antes_das_contas(self):
        server = _Server([_conta(1, 50, (0, 0))])
        self.run_main(server)
        self.assertEqual([e[0] for e in server.events], ["supplier", "account"])

    def test_dry_run_nao_grava_e_marca_o_resumo(self):
        server = _Server([_conta(1, 50, (0, 0))])
        code, log = self.run_main(server, "--dry-run")
        self.assertEqual((code, server.events), (0, []))
        self.assertIn("(dry-run) Contas reclassificadas   : 1", log)
        self.assertIn("(dry-run) Fornecedores atualizados : 1", log)

    def test_linha_de_conta_identifica_o_fornecedor(self):
        # Sem write-back (a conta mais nova ja esta certa), so a linha da conta mostra o sk.
        rows = [_conta(1, 1204, (0, 0)), _importacao(2, 1204, (3, 11))]
        for argv in (("--dry-run",), ()):
            with self.subTest(argv=argv):
                _, log = self.run_main(_Server(rows), *argv)
                self.assertIn("conta id=1 sk=1204 ", log)
                self.assertNotIn("supplier sk=1204", log)


class FuncionarioTest(_Base):

    def test_funcionario_nao_conta_como_atualizado_e_as_contas_mudam(self):
        for nome in ("JOSE - FUNCIONÁRIO", "Maria funcionario"):
            for argv in ((), ("--dry-run",)):
                with self.subTest(nome=nome, argv=argv):
                    server = _Server([_conta(1, 50, (0, 0))], {50: (0, 0, nome)})
                    code, log = self.run_main(server, *argv)
                    self.assertEqual(code, 0)
                    self.assertEqual(server.writes("supplier"), [])
                    self.assertIn("sem classificacao no cadastro: funcionario", log)
                    self.assertNotIn("supplier sk=50 -> ", log)
                    self.assertRegex(log, r"Fornecedores atualizados : 0")
                    self.assertRegex(log, r"Funcionarios sem gravacao: 1")
                    self.assertEqual(len(server.writes("account")), 0 if argv else 1)

    def test_banco_que_zera_o_valor_nao_conta_como_atualizado(self):
        # A resposta do banco vence o espelho do predicado.
        server = _Server([_conta(1, 50, (0, 0))])
        server.stored[50] = (0, 0)
        code, log = self.run_main(server)
        self.assertEqual(code, 0)
        self.assertRegex(log, r"Fornecedores atualizados : 0")
        self.assertRegex(log, r"Funcionarios sem gravacao: 1")
        self.assertEqual(server.writes("account"), [(1, 3, 49)])

    def test_espelho_do_predicado_da_trigger(self):
        padrao = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:public\.)?"
                            r"fn_supplier_block_funcionario_classification\b.*?AS\s+(\$\w*\$).*?\1",
                            re.IGNORECASE | re.DOTALL)
        definicoes = [m.group(0)
                      for p in sorted((_ROOT / "supabase" / "migrations").glob("*.sql"))
                      for m in padrao.finditer(p.read_text(encoding="utf-8"))]
        self.assertTrue(definicoes, "a definicao da trigger nao foi encontrada")
        self.assertIn(f"normalize_search(NEW.trade_name) LIKE '%{S._EMPLOYEE_MARKER}%'",
                      definicoes[-1])


class PlanoDeContasTest(_Base):

    def _aborta(self, server, erro):
        with patch.object(S.urllib.request, "urlopen", server.urlopen), \
             patch.object(S.R, "SupabaseControl", _Ctrl), \
             patch.object(sys, "argv", ["script"]), \
             self.assertLogs(_LOG, level="INFO"), self.assertRaises(erro):
            S.main()
        self.assertEqual(server.events, [])

    def test_plano_ilegivel_aborta_sem_gravar(self):
        server = _Server([_conta(1, 50, (0, 0), doc="cte")])
        server.fail_chart = _http_500()
        self._aborta(server, urllib.error.HTTPError)

    def test_plano_vazio_aborta_sem_gravar(self):
        self._aborta(_Server([_conta(1, 50, (0, 0), doc="cte")], chart=[]), RuntimeError)


class CadeiaDeReembolsoTest(_Base):

    def test_nenhuma_regra_toca_o_sk_1262(self):
        rows = [
            _conta(1, 1262, (14, 116), doc="outro", subject="Frete transportadora"),
            _conta(2, 1262, (14, 116), doc="cte"),
            _conta(3, 1262, (14, 116), doc="das", subject="DAS - acao de transporte"),
        ]
        # Sanidade: sem a isencao, estas contas casariam a regra de transporte.
        for acc in rows:
            self.assertEqual(S.R.resolve_forced_classification(
                _ChartVazio(), acc["document_type"], acc["subject"], "",
                sk_supplier=1262)[:2], _TRANSPORT)
        server = _Server(rows, {1262: (14, 116)})
        _, log = self.run_main(server)
        self.assertEqual(server.events, [])
        self.assertIn("cadeia de reembolso puladas: 3", log)

    def test_transporte_de_outro_fornecedor_continua_valendo(self):
        server = _Server([_conta(1, 50, (0, 0), doc="cte")])
        self.run_main(server)
        self.assertEqual(server.writes("account"), [(1, *_TRANSPORT)])
        self.assertEqual(server.writes("supplier"), [(50, *_TRANSPORT)])


class ContasExcluidasTest(_Base):
    # Lista literal, e nao a constante do script: um id retirado de la tem de reprovar aqui.
    IDS = (1624, 1627, 1633, 1669, 1713, 1714, 1758, 1855)
    _PLANO_ATUAL = (3, 34)

    def test_nenhuma_das_excluidas_muda(self):
        rows = [_conta(i, 1354, self._PLANO_ATUAL, status=9 if i == 1714 else 8)
                for i in self.IDS]
        for argv in (("--dry-run",), ()):
            with self.subTest(argv=argv):
                server = _Server(rows, {1354: (3, 11)})
                code, log = self.run_main(server, *argv)
                self.assertEqual((code, server.events), (0, []))
                self.assertIn(f"excluidas por decisao: 8 {list(self.IDS)}", log)
                self.assertRegex(log, r"Contas reclassificadas   : 0")
                self.assertRegex(log, r"Fornecedores atualizados : 0")
                self.assertNotIn("conta id=", log)

    def test_exclusao_vale_pelo_id_mesmo_com_outro_fornecedor(self):
        server = _Server([_conta(i, 50, self._PLANO_ATUAL) for i in self.IDS])
        self.run_main(server)
        self.assertEqual(server.events, [])

    def test_conta_vizinha_do_mesmo_fornecedor_continua_mudando(self):
        server = _Server([_conta(1624, 1354, self._PLANO_ATUAL),
                          _conta(1625, 1354, self._PLANO_ATUAL)], {1354: (3, 49)})
        _, log = self.run_main(server)
        self.assertEqual(server.writes("account"), [(1625, 3, 49)])
        self.assertIn("excluidas por decisao: 1 [1624]", log)

    def test_excluida_mais_recente_nao_deixa_conta_antiga_gravar_o_cadastro(self):
        rows = [_conta(1, 1354, (0, 0)), _conta(1855, 1354, self._PLANO_ATUAL)]
        server = _Server(rows, {1354: (9, 61)})
        self.run_main(server)
        self.assertEqual(server.writes("supplier"), [])
        self.assertEqual(server.writes("account"), [(1, 3, 49)])

    def test_excluida_ja_certa_nao_e_relatada(self):
        server = _Server([_conta(1624, 1354, (3, 49))])
        _, log = self.run_main(server)
        self.assertIn("excluidas por decisao: 0 []", log)


class _ChartVazio:
    def classification_for_account_code(self, _code):
        return (0, 0)


if __name__ == "__main__":
    unittest.main()

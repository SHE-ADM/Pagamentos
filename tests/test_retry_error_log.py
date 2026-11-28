"""Reprocessadores: o erro antigo so sai quando o documento foi refeito E o novo erro foi gravado.

Mesma familia do defeito de `reprocess_message.py` (27/11/2026): apagar erro demais deixa o
documento sem conta e sem registro.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT / "skills" / "email-reader" / "scripts"))

import read_emails as R  # noqa: E402
import retry_extraction as RT  # noqa: E402
from error_log_guard import tracking_error_writes  # noqa: E402

LINHAS = [
    {"id": 1, "source_file": "a.pdf", "error_type": "extracao_falhou"},
    {"id": 2, "source_file": "sumiu.pdf", "error_type": "extracao_falhou"},
    {"id": 3, "source_file": None, "error_type": "sem_corpo"},
    {"id": 4, "source_file": None, "error_type": RT.API_ERROR_TYPE},
    # Marcador de API com arquivo: reler SO ele nao resolve o e-mail.
    {"id": 5, "source_file": "a.pdf", "error_type": RT.API_ERROR_TYPE},
]


class _Ctrl:
    def __init__(self, grava=True):
        self.grava = grava

    def register_error(self, email_rec, error_type, error_message, raw_payload=None):
        return self.grava


def _no_disco(nomes):
    """`resolve_pdfs` dublado: so `a.pdf` e `b.pdf` existem localmente."""
    return [Path(n.strip()) for n in str(nomes or "").split("|")
            if n.strip() in ("a.pdf", "b.pdf")]


class RetryApagaSoOQueRefezTest(unittest.TestCase):
    """`_reprocess_one` EXECUTADO."""

    def _run(self, ctrl=None, registra=False, erro=None, contas=1,
             anexos="a.pdf", ec=True, anexo_respondeu=None, no_storage=("ok", "mesmo")):
        ctrl = ctrl or _Ctrl()
        self.extracoes = 0

        def extrai(pdfs, mid, c, **kwargs):
            self.extracoes += 1
            if erro:
                raise erro
            if registra:
                c.register_error({}, "extracao_falhou", "de novo")
            respondeu = contas > 0 if anexo_respondeu is None else anexo_respondeu
            return [], contas, False, respondeu

        grupo = RT._group_errors_by_message(
            [{**linha, "gmail_message_id": "<m>"} for linha in LINHAS])["<m>"]
        linha_ec = {"id": 9, "attachment_names": anexos} if ec else None
        with patch.object(RT, "fetch_email_control_row", return_value=linha_ec), \
                patch.object(RT, "_patch_email_control"), \
                patch.object(RT, "resolve_pdfs", side_effect=_no_disco), \
                patch.object(RT, "extract_and_store_accounts", side_effect=extrai), \
                patch.object(RT, "file_digest", return_value="mesmo"), \
                patch.object(RT, "stored_state", side_effect=lambda c, nome: (
                    ("ausente", None) if nome == "b.pdf" else no_storage)), \
                patch.object(RT, "delete_errors_by_ids") as apaga:
            self.desfecho = RT._reprocess_one(ctrl, "<m>", grupo, dry_run=False)
        return apaga

    def _apagados(self, **kwargs):
        apaga = self._run(**kwargs)
        apaga.assert_called_once()
        return apaga.call_args.args[1]

    def test_conjunto_completo_com_conta_resolve_arquivo_corpo_e_api(self):
        self.assertEqual(self._apagados(), [1, 3, 4, 5])

    def test_anexo_sem_copia_no_storage_preserva_corpo_e_api(self):
        self.assertEqual(self._apagados(anexos="a.pdf | b.pdf"), [1])

    def test_conjunto_parcial_no_disco_nao_e_extraido(self):
        # O sufixo #N e posicional: o arquivo que sobra tomaria a conta do que falta.
        for anexos in ("a.pdf | sumiu.pdf", "sumiu.pdf | a.pdf", "", None):
            with self.subTest(anexos=anexos):
                self._run(anexos=anexos).assert_not_called()
                self.assertEqual((self.extracoes, self.desfecho), (0, "skipped"))

    def test_so_duplicata_de_conta_existente_tambem_resolve_o_email(self):
        self.assertEqual(self._apagados(contas=0, anexo_respondeu=True), [1, 3, 4, 5])

    def test_arquivo_divergente_ou_sem_conferencia_pula_o_email_inteiro(self):
        # Extrair o arquivo errado criaria conta de OUTRO documento sob este Message-ID.
        for no_storage in (("ok", "outro"), ("erro", None)):
            with self.subTest(storage=no_storage):
                self._run(no_storage=no_storage).assert_not_called()
                self.assertEqual((self.extracoes, self.desfecho), (0, "skipped"))

    def test_objeto_ausente_extrai_mas_nao_prova_a_releitura(self):
        self.assertEqual(self._apagados(no_storage=("ausente", None)), [])
        self.assertEqual(self.extracoes, 1)

    def test_arquivo_local_ilegivel_nao_passa_por_conferido(self):
        with patch.object(RT, "stored_state", return_value=("ok", "x")), \
                patch.object(RT, "file_digest", return_value=None):
            self.assertEqual(RT._check_against_storage(None, [Path("a.pdf")]),
                             (set(), ["a.pdf"]))

    def test_anexo_de_link_nunca_prova_o_conjunto_completo(self):
        # O link que falhou nao consta em attachment_names.
        for nome in ("x_boleto_20261128_link.pdf", "x_boleto_20261128_link_2.pdf",
                     "x_boleto_20261128_link_0a1b2c3d4e5f.pdf"):
            with self.subTest(nome=nome):
                self.assertFalse(RT._all_attachments_found({"attachment_names": nome}, {nome}))
        for nome in ("a.pdf", "x_linkedin.pdf", "x_link.png"):
            with self.subTest(nome=nome):
                self.assertTrue(RT._all_attachments_found({"attachment_names": nome}, {nome}))

    def test_o_nome_que_o_leitor_gera_para_link_e_reconhecido(self):
        with tempfile.TemporaryDirectory() as td, patch.object(R, "PDF_INBOX", Path(td)):
            nomes = [R._save_pdf_data(b"%PDF", "a@b.com", "Boleto", "2026-11-28").name
                     for _ in range(2)]
        self.assertEqual(len(set(nomes)), 2)
        self.assertEqual([R.is_link_download_name(n) for n in nomes], [True, True])

    def test_copia_do_storage_e_conferida_antes_de_extrair(self):
        ordem = []
        with patch.object(RT, "_check_against_storage",
                          side_effect=lambda *a: ordem.append("confere") or (set(), [])), \
                patch.object(RT, "fetch_email_control_row",
                             return_value={"id": 9, "attachment_names": "a.pdf"}), \
                patch.object(RT, "_patch_email_control"), \
                patch.object(RT, "resolve_pdfs", side_effect=_no_disco), \
                patch.object(RT, "extract_and_store_accounts",
                             side_effect=lambda *a, **k: ordem.append("extrai")
                             or ([], 0, False, False)), \
                patch.object(RT, "delete_errors_by_ids"):
            RT._reprocess_one(_Ctrl(), "<m>", {"rows": [], "ctx": {}},
                              dry_run=False)
        self.assertEqual(ordem, ["confere", "extrai"])

    def test_sem_conta_gravada_preserva_corpo_e_api(self):
        self.assertEqual(self._apagados(contas=0), [1])

    def test_sem_linha_em_email_control_nada_e_extraido(self):
        # Consulta que falhou ou e-mail nao registrado: nao ha como saber o conjunto.
        self._run(ec=False).assert_not_called()
        self.assertEqual((self.extracoes, self.desfecho), (0, "skipped"))

    def test_erro_novo_nao_gravado_preserva_os_antigos(self):
        self._run(ctrl=_Ctrl(grava=False), registra=True).assert_not_called()

    def test_erro_novo_gravado_substitui_o_antigo(self):
        self._run(registra=True).assert_called_once()

    def test_excecao_preserva_tudo(self):
        self._run(erro=RuntimeError("boom")).assert_not_called()


class _CtrlRest:
    base, headers = "https://x.invalid", {}


class BuscaDeErrosTest(unittest.TestCase):
    def test_pagina_ate_o_fim_com_ordem_total(self):
        # O PostgREST corta em 1000 linhas devolvendo HTTP 200.
        with patch.object(RT, "rest_get", return_value=[{"id": 1}]) as busca:
            self.assertEqual(RT.fetch_errors(_CtrlRest()), [{"id": 1}])
        self.assertEqual(busca.call_args.kwargs["order"], "gmail_message_id.asc,id.asc")

    def test_leitura_incompleta_devolve_vazio_e_loga(self):
        with patch.object(RT, "rest_get", side_effect=RT.RestError("x")), \
                self.assertLogs(RT.log, "ERROR"):
            self.assertEqual(RT.fetch_errors(_CtrlRest()), [])


class ModoPendentesTest(unittest.TestCase):
    """`main()` no modo padrao."""

    def _roda(self, estado, disco=(Path("a.pdf"),)):
        ctrl = _CtrlRest()
        ctrl._available = True
        pendente = [{"id": 1, "message_id": "<m>", "subject": "x", "attachment_names": "a.pdf"}]
        with patch.object(RT, "SupabaseControl", return_value=ctrl), \
                patch.object(RT, "fetch_pending", return_value=pendente), \
                patch.object(RT, "resolve_pdfs", return_value=list(disco)), \
                patch.object(RT, "stored_state", return_value=estado), \
                patch.object(RT, "file_digest", return_value="mesmo"), \
                patch.object(RT, "_patch_email_control"), \
                patch.object(RT, "extract_and_store_accounts",
                             return_value=(["c.csv"], 1, False, True)) as extrai, \
                patch.object(sys, "argv", ["retry_extraction.py"]):
            RT.main()
        return extrai

    def test_conjunto_parcial_nao_e_extraido(self):
        self._roda(("ok", "mesmo"), disco=[]).assert_not_called()

    def test_divergente_nao_e_extraido(self):
        self._roda(("ok", "outro")).assert_not_called()

    def test_conferido_e_extraido(self):
        self._roda(("ok", "mesmo")).assert_called_once()


class GuardaDeGravacaoTest(unittest.TestCase):
    def test_observa_so_dentro_do_bloco_e_restaura(self):
        ctrl = _Ctrl(grava=False)
        original = ctrl.register_error
        with tracking_error_writes(ctrl) as falhas:
            self.assertFalse(ctrl.register_error({}, "db_erro", "x"))
        self.assertEqual(falhas, ["db_erro"])
        self.assertEqual(ctrl.register_error, original)

    def test_restaura_mesmo_com_excecao(self):
        ctrl = _Ctrl()
        original = ctrl.register_error
        with self.assertRaises(RuntimeError):
            with tracking_error_writes(ctrl):
                raise RuntimeError("boom")
        self.assertEqual(ctrl.register_error, original)


if __name__ == "__main__":
    unittest.main()

"""
test_suspect_federal_guide.py — guia FEDERAL (DAS, DARF, GPS) com boleto de banco é RETIDA.

Caso real (medido em 30/11/2026): 33 contas `das` com linha digitável de banco comercial e
nenhuma com código de arrecadação — PDFs imitando o PGDAS, enviados de domínios sem relação,
uma delas em aberto. A guia federal só se recolhe por arrecadação ou PIX.

Decisão do usuário: RETER. Nenhuma conta, nenhuma resolução de fornecedor (a RPC gravaria o
remetente no cadastro da Receita Federal), nenhum fallback pelo corpo, linha em /erros e
e-mail em `falha`.
"""

import importlib.util
import json
import sys
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "email-reader" / "scripts"
sys.path.insert(0, str(_SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "pdf-contas-pagar" / "scripts"))

import extract_pdf as E  # noqa: E402
import febraban  # noqa: E402
import read_emails as R  # noqa: E402
from test_boleto_dedup_suppresses_body import FakeControl  # noqa: E402

# Códigos SINTÉTICOS com a forma dos casos reais.
BOLETO_BANCO = "2379" + "0001236189" + "0" * 30              # 237, moeda 9, 44 dígitos
ARRECADACAO_44 = "8589" + "2" * 40                           # começa em '8', '9' na 4ª posição
ARRECADACAO_48 = "8" * 48

REC = {
    "message_id": "<golpe@x>",
    "received_at": "2026-11-29T20:16:00+00:00",
    "subject": "Segue Guia DAS - Outubro/2026",
    "sender_email": "contabilidade@dominio-qualquer.test",
}


def _row(**extra) -> dict:
    return {
        "source_file": "PGDAS.pdf", "document_type": "das", "barcode": BOLETO_BANCO,
        "amount": "9761.89", "supplier_name": "RECEITA FEDERAL",
        "supplier_cnpj": "00394460005887", "invoice_number": "07.20.26166.0493937-1",
        "due_date": "2026-11-25", "extraction_source": "pdf_text", **extra,
    }


class _Ctrl(FakeControl):
    def __init__(self, prior_error=False, written=True):
        super().__init__()
        self.supplier_calls = []
        self.registered = []
        self._prior = prior_error
        self._written = written

    def resolve_supplier(self, payload):
        self.supplier_calls.append(dict(payload))
        return 1120

    def register_error(self, email_rec, error_type, error_message, raw_payload=None):
        super().register_error(email_rec, error_type, error_message, raw_payload)
        return self._written

    def classification_for_account_code(self, code):
        return (0, 0)

    def has_error(self, message_id, error_type):
        return self._prior and error_type == R.SUSPECT_GUIDE_ERROR_TYPE

    def register(self, rec):
        self.registered.append(dict(rec))
        return True

    def delete_errors(self, message_id, error_type):
        """Inerte no dublê."""

    def kinds(self):
        return [kind for kind, _msg in self.error_calls]


def _extract(ctrl, rows: dict, rec: dict):
    with patch.object(R, "run_extraction", lambda p, pdf_passwords=None: (p.name, None)), \
         patch.object(R, "read_extracted_rows", lambda csv: [rows[Path(csv).name]]):
        return R.extract_and_store_accounts(
            [Path(name) for name in rows], rec["message_id"], ctrl, email_rec=rec)


class FuncaoCanonicaTest(unittest.TestCase):
    def test_sanidade_dos_codigos_sinteticos(self):
        self.assertEqual(len(BOLETO_BANCO), 44)
        self.assertEqual(len(ARRECADACAO_44), 44)
        self.assertTrue(febraban.is_boleto_barcode(BOLETO_BANCO))
        self.assertTrue(febraban.is_boleto_barcode(ARRECADACAO_44))

    def test_guia_federal_com_boleto_de_banco(self):
        for tipo in ("das", "DAS", "darf", "gps", "simples nacional"):
            with self.subTest(tipo=tipo):
                self.assertTrue(febraban.is_bank_slip_on_federal_guide(tipo, BOLETO_BANCO))

    def test_arrecadacao_e_legitima(self):
        for codigo in (ARRECADACAO_44, ARRECADACAO_48):
            with self.subTest(tamanho=len(codigo)):
                self.assertFalse(febraban.is_bank_slip_on_federal_guide("das", codigo))

    def test_guias_nao_federais_e_boletos_comuns_ficam_fora(self):
        for tipo in ("dam / duam", "dae", "tributo", "gnre", "boleto", "", None):
            with self.subTest(tipo=tipo):
                self.assertFalse(febraban.is_bank_slip_on_federal_guide(tipo, BOLETO_BANCO))

    def test_sem_codigo_nao_ha_o_que_julgar(self):
        for codigo in (None, "", "123"):
            self.assertFalse(febraban.is_bank_slip_on_federal_guide("das", codigo))

    def test_boleto_reclassificado_so_pelo_assunto_nao_e_retido(self):
        # Honorários da contabilidade com "Simples Nacional" no assunto.
        self.assertFalse(R._is_suspect_federal_guide("das", BOLETO_BANCO, extracted_type="boleto"))

    def test_tipo_indefinido_deixa_o_tipo_final_decidir(self):
        for lido in ("", "outro", "tributo"):
            with self.subTest(lido=lido):
                self.assertTrue(
                    R._is_suspect_federal_guide("das", BOLETO_BANCO, extracted_type=lido))

    def test_documento_que_se_declara_das_vence_a_reclassificacao(self):
        self.assertTrue(R._is_suspect_federal_guide("cte", BOLETO_BANCO, extracted_type="das"))


class AnexoRetidoTest(unittest.TestCase):
    """Executa `extract_and_store_accounts` de ponta a ponta."""

    def test_nao_grava_conta_nem_resolve_fornecedor(self):
        ctrl, rec = _Ctrl(), dict(REC)
        _csvs, saved, nonpayable, answered = _extract(ctrl, {"PGDAS.pdf": _row()}, rec)
        self.assertEqual((saved, nonpayable, answered), (0, False, False))
        self.assertEqual(ctrl.financial_calls, [])
        self.assertEqual(ctrl.supplier_calls, [])
        self.assertEqual(ctrl.attachment_calls, [])
        self.assertEqual(ctrl.kinds(), [R.SUSPECT_GUIDE_ERROR_TYPE])
        self.assertIs(rec[R._SUSPECT_GUIDE_KEY], True)

    def test_falha_ao_gravar_o_erro_fica_marcada(self):
        ctrl, rec = _Ctrl(written=False), dict(REC)
        _extract(ctrl, {"PGDAS.pdf": _row()}, rec)
        self.assertIs(rec[R._SUSPECT_GUIDE_KEY], False)

    def test_das_com_arrecadacao_gera_conta(self):
        # NÃO REGREDIR: sem este caso, reter TODO DAS passaria nos testes acima.
        ctrl, rec = _Ctrl(), dict(REC)
        _csvs, saved, _nonpayable, _answered = _extract(
            ctrl, {"PGDAS.pdf": _row(barcode=ARRECADACAO_48)}, rec)
        self.assertEqual(saved, 1)
        self.assertNotIn(R._SUSPECT_GUIDE_KEY, rec)

    def test_guia_suspeita_nao_descarta_a_fatura_de_mesmo_valor(self):
        fatura = _row(source_file="fatura.pdf", document_type="fatura", barcode="",
                      supplier_name="FORNECEDOR REAL LTDA", supplier_cnpj="11222333000181",
                      invoice_number="998877")
        ctrl, rec = _Ctrl(), dict(REC, subject="Documentos do mes")
        _csvs, saved, _nonpayable, _answered = _extract(
            ctrl, {"PGDAS.pdf": _row(), "fatura.pdf": fatura}, rec)
        self.assertEqual(saved, 1)
        self.assertEqual(ctrl.financial_calls[0]["source_file"], "fatura.pdf")


class CorpoRetidoTest(unittest.TestCase):
    """O caminho do corpo, direto (é o que os reprocessadores usam)."""

    def _payload(self, **extra):
        return {"document_type": "das", "barcode": BOLETO_BANCO, "amount": 9761.89,
                "supplier_name": "RECEITA FEDERAL", "due_date": "2026-11-25", **extra}

    def _body(self, ctrl, payload):
        rec = dict(REC)
        with patch.object(R, "extract_from_email_body", lambda *a, **k: payload):
            outcome = R.try_extract_from_body(
                rec, "Segue a guia.", REC["received_at"], REC["message_id"], ctrl,
                sender_email=REC["sender_email"])
        return outcome, rec

    def test_linha_de_banco_no_corpo_e_retida_antes_do_fornecedor(self):
        ctrl = _Ctrl()
        outcome, rec = self._body(ctrl, self._payload())
        self.assertEqual(outcome, R.BODY_NONE)
        self.assertEqual(ctrl.financial_calls, [])
        self.assertEqual(ctrl.supplier_calls, [])
        self.assertEqual(ctrl.kinds(), [R.SUSPECT_GUIDE_ERROR_TYPE])
        self.assertEqual(rec["notes"], R.SUSPECT_GUIDE_NOTE)

    def test_retencao_anterior_bloqueia_o_corpo_sem_codigo(self):
        # Reprocessador: o anexo foi retido numa leitura passada e o corpo traz só o valor.
        ctrl = _Ctrl(prior_error=True)
        outcome, _rec = self._body(ctrl, self._payload(barcode=None))
        self.assertEqual(outcome, R.BODY_NONE)
        self.assertEqual(ctrl.financial_calls, [])
        self.assertEqual(ctrl.supplier_calls, [])


class TipoDecididoPeloAssuntoTest(unittest.TestCase):
    """Guia que só o ASSUNTO identifica (linha lida como `tributo`/`outro`/vazio)."""

    def test_guia_retida_pelo_assunto_nao_descarta_a_fatura_de_mesmo_valor(self):
        for lido in ("tributo", "outro", ""):
            with self.subTest(lido=lido):
                fatura = _row(source_file="fatura.pdf", document_type="fatura", barcode="",
                              supplier_name="FORNECEDOR REAL LTDA",
                              supplier_cnpj="11222333000181", invoice_number="998877")
                ctrl, rec = _Ctrl(), dict(REC, subject="DARF do mes")
                _csvs, saved, _nonpayable, _answered = _extract(
                    ctrl, {"PGDAS.pdf": _row(document_type=lido), "fatura.pdf": fatura}, rec)
                self.assertTrue(R.held_suspect_guide(rec))   # sanidade: a guia foi retida
                self.assertEqual(saved, 1)
                self.assertEqual(ctrl.financial_calls[0]["source_file"], "fatura.pdf")

    def test_dry_run_do_corpo_usa_o_assunto_como_o_modo_real(self):
        # Executa o extrator REAL do corpo: sem o assunto o tipo sai 'boleto' e a guia escapa,
        # com a RPC de fornecedor (que grava o remetente) chamada no dry-run.
        mod = ReprocessadoresTest._script("reprocess_body_emails")
        body = ("Segue documento.\nValor: R$ 9.761,89\nVencimento: 25/11/2026\n"
                "Linha digitavel: 23793.39100 90006.279260 45000.807508 5 16290001236189\n")
        ec = dict(ReprocessadoresTest.EC, subject="DARF 11/2026")
        sem_assunto = R.extract_from_email_body(body, ec["received_at"], ec["message_id"])
        self.assertEqual(sem_assunto["document_type"], "boleto")   # sanidade do cenário
        chamadas = []
        with patch.object(mod.R, "_finalize_supplier", lambda *a, **k: chamadas.append(1) or False):
            chave = mod.inspect_one(_Ctrl(), ec, body)
        self.assertEqual((chave, chamadas), ("sem_conta", []))


class LeituraVisualTest(unittest.TestCase):
    """O extrator não pode apagar o código que faz o leitor reter (executa o montador real)."""

    def _record(self, document_type: str, barcode: str) -> dict:
        resposta = json.dumps({
            "document_type": document_type, "barcode": barcode, "amount": 9761.89,
            "due_date": "2026-11-25", "supplier_name": "RECEITA FEDERAL"})
        return E.build_records(Path("PGDAS.pdf"), resposta, "pdf_vision")[0]

    def test_sanidade_o_codigo_sintetico_tem_dv_refutado(self):
        self.assertTrue(febraban.barcode_dv_refuted(BOLETO_BANCO))

    def test_das_mantem_o_boleto_de_banco_mesmo_refutado(self):
        self.assertEqual(self._record("das", BOLETO_BANCO)["barcode"], BOLETO_BANCO)

    def test_boleto_comum_refutado_continua_descartado(self):
        # NÃO REGREDIR: a barreira do DV segue valendo fora da guia federal.
        self.assertFalse(self._record("boleto", BOLETO_BANCO)["barcode"])


class ReleituraTest(unittest.TestCase):
    def test_guia_retida_que_volta_sem_codigo_nao_vira_conta(self):
        ctrl = _Ctrl(prior_error=True)
        _csvs, saved, _nonpayable, _answered = _extract(
            ctrl, {"PGDAS.pdf": _row(barcode="")}, dict(REC))
        self.assertEqual(saved, 0)
        self.assertEqual(ctrl.supplier_calls, [])

    def test_sem_retencao_anterior_a_guia_sem_codigo_gera_conta(self):
        ctrl = _Ctrl()
        _csvs, saved, _nonpayable, _answered = _extract(
            ctrl, {"PGDAS.pdf": _row(barcode="")}, dict(REC))
        self.assertEqual(saved, 1)


class HonorariosNoCorpoTest(unittest.TestCase):
    def test_cobranca_da_contabilidade_no_corpo_nao_e_retida(self):
        payload = {"document_type": "das", "barcode": BOLETO_BANCO,
                   "subject": "Honorários contábeis - Simples Nacional"}
        self.assertFalse(R._body_suspect_guide(payload, "Segue o boleto."))
        self.assertFalse(R._body_suspect_guide(
            {**payload, "subject": "DARF"}, "Mensalidade da contabilidade em anexo."))

    def test_guia_sem_indicio_de_cobranca_de_servico_e_retida(self):
        payload = {"document_type": "das", "barcode": BOLETO_BANCO, "subject": "Guia DAS"}
        self.assertTrue(R._body_suspect_guide(payload, "Segue a guia."))


class ReprocessadoresTest(unittest.TestCase):
    """Os reprocessadores não podem transformar um e-mail retido em `extraído`."""

    EC = {"id": 7, "message_id": REC["message_id"], "received_at": REC["received_at"],
          "sender_email": REC["sender_email"], "subject": REC["subject"], "body_full": ""}

    @staticmethod
    def _script(name: str):
        path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
        sys.path.insert(0, str(path.parent))
        spec = importlib.util.spec_from_file_location(f"{name}_guia_mod", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _held(pdfs, message_id, ctrl, email_rec=None, body_text=""):
        email_rec[R._SUSPECT_GUIDE_KEY] = True
        return ["PGDAS.csv"], 0, False, False

    def test_boleto_por_link_retido_nao_marca_extraido(self):
        mod = self._script("reprocess_link_emails")
        marked = []
        with patch.object(mod.R, "extract_and_store_accounts", self._held), \
             patch.object(mod, "mark_extraido", lambda *a: marked.append(a)):
            outcome = mod._store_pdf("PGDAS.pdf", self.EC, _Ctrl())
        self.assertEqual((outcome, marked), ("extracao_zero", []))

    def test_pendente_retido_vira_falha(self):
        mod = self._script("retry_extraction")
        statuses = []
        with patch.object(mod, "SupabaseControl", lambda: type("C", (), {"_available": True})()), \
             patch.object(mod, "fetch_pending", lambda ctrl: [dict(self.EC, attachment_names="PGDAS.pdf")]), \
             patch.object(mod, "_complete_set", lambda names: [Path("PGDAS.pdf")]), \
             patch.object(mod, "_check_against_storage", lambda ctrl, pdfs: (set(), [])), \
             patch.object(mod, "extract_and_store_accounts", self._held), \
             patch.object(mod, "_patch_email_control",
                          lambda ctrl, rec_id, **kw: statuses.append(kw["status"])), \
             patch.object(sys, "argv", ["retry_extraction.py"]):
            mod.main()
        self.assertEqual(statuses, ["falha"])


class ProcessMessageTest(unittest.TestCase):
    """O fluxo completo: anexo retido ⇒ corpo/lembrete não rodam e o e-mail fica em `falha`."""

    def _run(self, ctrl):
        msg = EmailMessage()
        msg["Subject"] = REC["subject"]
        msg["From"] = REC["sender_email"]
        msg["Message-ID"] = REC["message_id"]
        msg.set_content("Valor: R$ 9.761,89 - vencimento 25/11/2026. Pagar hoje.")
        msg.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf",
                           filename="PGDAS.pdf")
        raw = msg.as_bytes()

        class _Mail:
            def uid(self, *_args):
                return "OK", [(b'1 (INTERNALDATE "29-Nov-2026 17:16:00 -0300" RFC822 {1}', raw)]

        body_calls, reminder_calls = [], []
        with patch.object(R, "save_attachments", lambda *a, **k: [Path("PGDAS.pdf")]), \
             patch.object(R, "save_inline_images", lambda *a, **k: []), \
             patch.object(R, "run_extraction", lambda p, pdf_passwords=None: (p.name, None)), \
             patch.object(R, "read_extracted_rows", lambda csv: [_row()]), \
             patch.object(R, "try_extract_from_body",
                          lambda *a, **k: body_calls.append(1) or R.BODY_CREATED), \
             patch.object(R, "apply_due_date_reminder",
                          lambda *a, **k: reminder_calls.append(1)), \
             patch.object(R, "append_log_csv", lambda rec: None):
            rec = R.process_message(_Mail(), b"1", ["das", "guia"], False, False, ctrl)
        return rec, body_calls, reminder_calls

    def test_email_fica_em_falha_sem_fallback(self):
        ctrl = _Ctrl()
        rec, body_calls, reminder_calls = self._run(ctrl)
        self.assertEqual(rec["status"], "falha")
        self.assertEqual(rec["notes"], R.SUSPECT_GUIDE_NOTE)
        self.assertEqual((body_calls, reminder_calls), ([], []))
        self.assertEqual(ctrl.financial_calls, [])
        # Uma linha só em /erros: a genérica não se soma à específica.
        self.assertEqual(ctrl.kinds(), [R.SUSPECT_GUIDE_ERROR_TYPE])

    def test_erro_especifico_nao_gravado_mantem_o_log_generico(self):
        ctrl = _Ctrl(written=False)
        self._run(ctrl)
        self.assertEqual(ctrl.kinds(), [R.SUSPECT_GUIDE_ERROR_TYPE, "falha_processamento"])


if __name__ == "__main__":
    unittest.main()

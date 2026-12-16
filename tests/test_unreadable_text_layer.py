"""
Camada de texto ILEGÍVEL — caso conta 3261 (15/12/2026).

Boleto Sicoob do Sindicato dos Condutores, R$ 445,45, vencimento 17/12/2026. O PDF tem as fontes
em subset sem ToUnicode: na tela está perfeito, mas o pdfplumber devolve ~2.900 caracteres de
cifra. O volume passava o limiar de texto, o texto não era espelhado, e o modelo recebeu a cifra
e INVENTOU fornecedor, valor (R$ 332,70), emissão e vencimento (14/02/2025) — com confiança alta
e sem nenhuma observação. O código de barras, relido pelo Vision, estava certo.

Duas defesas:
  1. página longa sem nenhum termo de documento financeiro ⇒ o PDF inteiro vai ao Vision, antes
     do split por página;
  2. valor que não está impresso no texto nem confere com o código de barras ⇒ segunda leitura
     visual, que só substitui o registro se estiver ancorada.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "pdf-contas-pagar" / "scripts"
sys.path.insert(0, str(_SCRIPTS_DIR))

import extract_pdf as E   # noqa: E402
import febraban as F      # noqa: E402

import pytest             # noqa: E402

pytestmark = pytest.mark.usefixtures("fixed_clock")

# Código REAL do boleto da conta 3261: fator 1663 (17/12/2026), valor R$ 445,45.
BARCODE = "75691166300000445451443901161451703777456001"
AMOUNT = 445.45
DUE_DATE = "2026-12-17"
CNPJ = "00769148000195"
HALLUCINATED_AMOUNT = 332.70
UNRELATED_AMOUNT = 999.99

READABLE = (
    "SICOOB 756  Recibo do Pagador\n"
    "Beneficiário SIND. COND. CARGAS PRÓPRIAS DE SÃO PAULO CNPJ 00.769.148/0001-95\n"
    "Pagador TEXTIL E CONFECCOES OTIMOTEX LTDA CNPJ 47.273.917/0001-23\n"
    "Data do Documento 15/12/2026  Nº do Documento 0377745-6  Espécie DM\n"
    "Nosso Número 0377745-6  Carteira 1  Vencimento 17/12/2026\n"
    "Valor do Documento 445,45\n"
    "Local de pagamento: pagável em qualquer banco até o vencimento.\n"
    "Instruções: contribuição assistencial, competência 13/2026, conforme convenção coletiva.\n"
)

# Fonte sem ToUnicode: cada caractere vira outro glifo. Mesma família do PDF real.
CIPHERED = "".join(c if c.isspace() else chr(0x21 + (ord(c) * 7) % 15) for c in READABLE)
# Fonte de símbolos: cada caractere cai na área de uso privado (caso HYOSUNG, contas 286-288).
PRIVATE_USE = "".join(c if c.isspace() else chr(0xF000 + (ord(c) & 0xFF)) for c in READABLE)

# Rótulos legíveis e valores em fonte quebrada: passa pelo detector de página.
LABELS_ONLY = (
    "Beneficiário  Pagador  Vencimento  Valor do Documento  Nosso Número  Data do Documento\n"
    "!#$% &()* +,-. !#$% &()* +,-. !#$% &()* +,-. !#$% &()* +,-. !#$% &()* +,-.\n"
)


def _vision_json(**over):
    base = {"document_type": "boleto", "amount": AMOUNT, "due_date": DUE_DATE,
            "issue_date": "2026-12-15", "barcode": BARCODE, "supplier_cnpj": CNPJ,
            "supplier_name": "SIND. COND. CARGAS PROPRIAS DE SAO PAULO"}
    base.update(over)
    return json.dumps(base)


def _text_payload(**over):
    base = {"document_type": "boleto", "amount": HALLUCINATED_AMOUNT, "due_date": "2025-02-14",
            "issue_date": "2025-02-13", "supplier_name": "CARCAS PROPRIAS"}
    base.update(over)
    return base


def _pdfplumber_with_pages(*texts):
    pages = []
    for text in texts:
        page = mock.Mock()
        page.extract_text.return_value = text
        pages.append(page)
    pdf = mock.MagicMock()
    pdf.__enter__.return_value.pages = pages
    return mock.Mock(return_value=pdf)


class PremisesTest(unittest.TestCase):

    def test_the_real_barcode_is_sound(self):
        self.assertFalse(F.barcode_dv_refuted(BARCODE))
        self.assertAlmostEqual(F.amount_from_barcode(BARCODE), AMOUNT, places=2)

    def test_ciphered_fixtures_pass_the_old_gates(self):
        """É isto que tornava o defeito possível: longo o bastante e não espelhado."""
        for text in (CIPHERED, PRIVATE_USE):
            self.assertGreaterEqual(E.content_text_len(text), E.MIN_CONTENT_TEXT_CHARS)
            self.assertFalse(E.is_mirrored_text(text))


class DetectorTest(unittest.TestCase):

    def test_substitution_cipher(self):
        self.assertTrue(E.is_unreadable_page_text(CIPHERED))

    def test_private_use_area(self):
        self.assertTrue(E.is_unreadable_page_text(PRIVATE_USE))

    def test_readable_boleto(self):
        self.assertFalse(E.is_unreadable_page_text(READABLE))

    def test_one_term_is_enough(self):
        self.assertFalse(E.is_unreadable_page_text(CIPHERED + "\nVENCIMENTO"))

    def test_accents_case_and_spaced_letters(self):
        filler = "lorem ipsum dolor sit amet consectetur adipiscing elit " * 10
        for term in ("BENEFICIÁRIO", "Serviço", "V e n c i m e n t o"):
            with self.subTest(term=term):
                self.assertFalse(E.is_unreadable_page_text(filler + term))

    def test_short_footer_without_terms_is_not_judged(self):
        self.assertFalse(E.is_unreadable_page_text(
            "Demais telefones consulte o site\nSe Preferir, fale pelo (11) 3335 0237"))

    def test_empty_and_none(self):
        self.assertFalse(E.is_unreadable_page_text(""))
        self.assertFalse(E.is_unreadable_page_text(None))

    def test_each_ciphered_page_is_located(self):
        with mock.patch.object(E.pdfplumber, "open",
                               _pdfplumber_with_pages(READABLE, CIPHERED, READABLE, PRIVATE_USE)):
            self.assertEqual(E.unreadable_text_pages(Path("x.pdf")), [1, 3])
        with mock.patch.object(E.pdfplumber, "open", _pdfplumber_with_pages(READABLE, "")):
            self.assertEqual(E.unreadable_text_pages(Path("x.pdf")), [])

    def test_open_failure_keeps_the_old_path(self):
        with mock.patch.object(E.pdfplumber, "open", side_effect=ValueError("corrompido")):
            self.assertEqual(E.unreadable_text_pages(Path("x.pdf")), [])


class ProcessPdfRoutingTest(unittest.TestCase):
    """Executa `process_pdf`: detector, split, extração e builder reais; só a API é simulada."""

    def _run(self, pages, payable=(), vision=None):
        with mock.patch.object(E.pdfplumber, "open", _pdfplumber_with_pages(*pages)), \
                mock.patch.object(E, "_pdf_is_encrypted", return_value=False), \
                mock.patch.object(E, "_payable_pages", return_value=list(payable)), \
                mock.patch.object(E, "_write_single_page") as split, \
                mock.patch.object(E, "extract_fields_with_claude",
                                  return_value=_text_payload(amount=AMOUNT)) as text_model, \
                mock.patch.object(E, "_try_barcode_vision", return_value=BARCODE), \
                mock.patch.object(E, "extract_with_vision",
                                  return_value=(vision or _vision_json(), "pdf_vision")) as vis:
            recs = E.process_pdf(Path("boleto.pdf"))
        return recs, text_model, vis, split

    def test_account_3261_goes_to_vision_and_never_to_the_text_model(self):
        recs, text_model, vis, _ = self._run([CIPHERED])
        text_model.assert_not_called()
        vis.assert_called_once()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["extraction_source"], "pdf_vision")
        self.assertAlmostEqual(float(recs[0]["amount"]), AMOUNT, places=2)
        self.assertEqual(recs[0]["due_date"], DUE_DATE)
        self.assertEqual(recs[0]["barcode"], BARCODE)

    def test_private_use_font_goes_to_vision(self):
        _, text_model, vis, _ = self._run([PRIVATE_USE])
        text_model.assert_not_called()
        vis.assert_called_once()

    def test_mixed_document_goes_whole_to_vision(self):
        _, text_model, vis, _ = self._run([READABLE, CIPHERED])
        text_model.assert_not_called()
        vis.assert_called_once()

    def test_one_readable_payable_does_not_open_the_split(self):
        """O split segue decidido pelas LEGÍVEIS (≥2); com uma só, o documento vai inteiro."""
        _, text_model, vis, split = self._run([READABLE, CIPHERED], payable=(0,))
        split.assert_not_called()
        text_model.assert_not_called()
        vis.assert_called_once()
        self.assertEqual(vis.call_args.args[0], Path("boleto.pdf"))

    def test_ciphered_text_is_not_handed_to_the_vision_builder(self):
        with mock.patch.object(E, "build_records", wraps=E.build_records) as build:
            self._run([CIPHERED])
        self.assertIsNone(build.call_args.kwargs.get("doc_text"))

    def test_vision_failure_is_a_visible_failure_not_a_text_account(self):
        with mock.patch.object(E.pdfplumber, "open", _pdfplumber_with_pages(CIPHERED)), \
                mock.patch.object(E, "_pdf_is_encrypted", return_value=False), \
                mock.patch.object(E, "extract_fields_with_claude") as text_model, \
                mock.patch.object(E, "extract_with_vision", side_effect=ValueError("ilegível")):
            recs = E.process_pdf(Path("boleto.pdf"))
        text_model.assert_not_called()
        self.assertEqual([r["extraction_source"] for r in recs], ["falha"])

    def test_readable_document_stays_on_the_text_path(self):
        recs, text_model, vis, _ = self._run([READABLE])
        text_model.assert_called_once()
        vis.assert_not_called()
        self.assertEqual(recs[0]["extraction_source"], "pdf_text")


class CipheredPageInSplitTest(unittest.TestCase):
    """Carnê com página cifrada: executa `process_pdf` e o `_extract_records` REAL de cada página.

    Só o pdfplumber (por arquivo), a cópia da página e a API são simulados."""

    def _run(self, pages, payable, vision):
        with tempfile.TemporaryDirectory() as tmp:
            def page_file(_path, idx):
                return Path(tmp) / f"p{idx + 1}.pdf"

            def open_pdf(path):
                name = Path(path).name
                if name.startswith("p") and name[1:-4].isdigit():
                    return _pdfplumber_with_pages(pages[int(name[1:-4]) - 1])()
                return _pdfplumber_with_pages(*pages)()

            with mock.patch.object(E.pdfplumber, "open", side_effect=open_pdf), \
                    mock.patch.object(E, "_pdf_is_encrypted", return_value=False), \
                    mock.patch.object(E, "_payable_pages", return_value=list(payable)), \
                    mock.patch.object(E, "_write_single_page", side_effect=page_file), \
                    mock.patch.object(E, "extract_fields_with_claude",
                                      return_value=_text_payload(amount=AMOUNT)) as text_model, \
                    mock.patch.object(E, "_try_barcode_vision", return_value=BARCODE), \
                    mock.patch.object(E, "extract_with_vision", **vision) as vis:
                recs = E.process_pdf(Path("carne.pdf"))
        return recs, text_model, vis

    def test_ciphered_page_is_read_alone_and_goes_to_the_end(self):
        # Também quando `_payable_pages` a contasse: página cifrada nunca vai ao modelo de texto.
        for payable in ((0, 2), (0, 1, 2)):
            with self.subTest(payable=payable):
                recs, text_model, vis = self._run(
                    [READABLE, CIPHERED, READABLE], payable,
                    {"return_value": (_vision_json(), "pdf_vision")})
                self.assertEqual(text_model.call_count, 2)
                self.assertEqual([c.args[0].name for c in vis.call_args_list], ["p2.pdf"])
                self.assertEqual([r["extraction_source"] for r in recs],
                                 ["pdf_text", "pdf_text", "pdf_vision"])
                self.assertEqual({r["source_file"] for r in recs}, {"carne.pdf"})
                self.assertEqual(recs[2]["barcode"], BARCODE)
                self.assertIn(E.UNREADABLE_PAGE_NOTE, recs[2]["processing_notes"])
                for rec in recs[:2]:
                    self.assertNotIn(E.UNREADABLE_PAGE_NOTE, rec["processing_notes"] or "")

    def test_vision_failure_on_the_ciphered_page_keeps_the_readable_slips(self):
        """O caso do review: 12 boletos legíveis + 1 página cifrada, leitura visual truncada."""
        recs, text_model, vis = self._run(
            [READABLE] * 12 + [CIPHERED], range(12),
            {"side_effect": E.VisionTruncatedError("max_tokens")})
        self.assertEqual(text_model.call_count, 12)
        vis.assert_called_once()
        self.assertEqual([r["extraction_source"] for r in recs], ["pdf_text"] * 12 + ["falha"])
        self.assertTrue(all(float(r["amount"]) == AMOUNT for r in recs[:12]))

    def test_api_down_on_the_ciphered_page_defers(self):
        recs, _, _ = self._run([READABLE, READABLE, CIPHERED], (0, 1),
                               {"side_effect": E.ApiUnavailableError("credit balance is too low")})
        self.assertEqual(recs[-1]["extraction_source"], "erro_api")


class AmountAnchorTest(unittest.TestCase):
    """Valor que o modelo devolveu sem estar no texto. Executa `_extract_records`."""

    def _run(self, text=LABELS_ONLY, payload=None, barcode=BARCODE, vision=None, error=None):
        vision_kwargs = ({"side_effect": error} if error
                         else {"return_value": (vision or _vision_json(), "pdf_vision")})
        with mock.patch.object(E, "is_scanned_pdf", return_value=False), \
                mock.patch.object(E, "extract_with_pdfplumber", return_value=(text, "pdf_text")), \
                mock.patch.object(E, "extract_fields_with_claude",
                                  return_value=payload or _text_payload()), \
                mock.patch.object(E, "_try_barcode_vision", return_value=barcode), \
                mock.patch.object(E, "extract_with_vision", **vision_kwargs) as vis:
            recs = E._extract_records(Path("misto.pdf"))
        return recs, vis

    def test_vision_reading_confirmed_by_the_barcode_replaces_the_record(self):
        recs, vis = self._run()
        vis.assert_called_once()
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["extraction_source"], "pdf_vision")
        self.assertAlmostEqual(float(rec["amount"]), AMOUNT, places=2)
        self.assertEqual(rec["due_date"], DUE_DATE)
        self.assertEqual(rec["supplier_cnpj"], CNPJ)
        self.assertIn(E.UNANCHORED_REPLACED_NOTE, rec["processing_notes"])

    def test_vision_without_barcode_inherits_the_one_already_read(self):
        recs, _ = self._run(vision=_vision_json(barcode=None, due_date=None))
        self.assertEqual(recs[0]["extraction_source"], "pdf_vision")
        self.assertEqual(recs[0]["barcode"], BARCODE)
        self.assertEqual(recs[0]["due_date"], DUE_DATE)

    def test_adopted_barcode_retires_the_invalid_length_note(self):
        """Visto ao vivo no PDF da 3261: o Vision leu 46 dígitos, o código bom foi herdado e a
        observação continuava dizendo "não gravada"."""
        misread = "7569114439011614517013777456001711663000004454"
        self.assertEqual(len(misread), 46)
        recs, _ = self._run(vision=_vision_json(barcode=misread))
        self.assertEqual(recs[0]["barcode"], BARCODE)
        self.assertNotIn(E.BANK_LENGTH_NOTE_PREFIX, recs[0]["processing_notes"])

    def test_vision_amount_printed_in_the_text_is_accepted(self):
        recs, _ = self._run(text=LABELS_ONLY + "Total 1.234,56\n", barcode=None,
                            vision=_vision_json(amount=1234.56, barcode=None))
        self.assertEqual(recs[0]["extraction_source"], "pdf_vision")

    def test_two_unanchored_readings_that_disagree_keep_the_text_and_warn(self):
        recs, _ = self._run(barcode=None,
                            vision=_vision_json(amount=UNRELATED_AMOUNT, barcode=None))
        self.assertEqual(recs[0]["extraction_source"], "pdf_text")
        self.assertIn(E.UNANCHORED_WARNING_NOTE, recs[0]["processing_notes"])

    def test_two_readings_that_agree_keep_the_text_without_warning(self):
        recs, vis = self._run(barcode=None,
                              vision=_vision_json(amount=HALLUCINATED_AMOUNT, barcode=None))
        vis.assert_called_once()
        self.assertEqual(recs[0]["extraction_source"], "pdf_text")
        self.assertNotIn(E.UNANCHORED_WARNING_NOTE, recs[0]["processing_notes"] or "")

    def test_vision_failure_keeps_the_text_and_warns(self):
        recs, _ = self._run(error=ValueError("ilegível"))
        self.assertEqual(recs[0]["extraction_source"], "pdf_text")
        self.assertIn(E.UNANCHORED_WARNING_NOTE, recs[0]["processing_notes"])

    def test_vision_without_amount_keeps_the_text_and_warns(self):
        recs, _ = self._run(vision=_vision_json(amount=None, barcode=None))
        self.assertEqual(recs[0]["extraction_source"], "pdf_text")
        self.assertIn(E.UNANCHORED_WARNING_NOTE, recs[0]["processing_notes"])

    def test_api_down_defers_instead_of_saving_the_suspect_record(self):
        recs, _ = self._run(error=E.ApiUnavailableError("credit balance is too low"))
        self.assertEqual([r["extraction_source"] for r in recs], ["erro_api"])

    def test_several_vision_records_need_every_one_anchored(self):
        two = json.dumps([json.loads(_vision_json()),
                          json.loads(_vision_json(amount=UNRELATED_AMOUNT, barcode=None))])
        recs, _ = self._run(vision=two)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["extraction_source"], "pdf_text")
        self.assertIn(E.UNANCHORED_WARNING_NOTE, recs[0]["processing_notes"])

    def test_zero_vision_amount_is_not_anchored_by_a_blank_field(self):
        """"Desconto 0,00" está em quase todo boleto: ancorar o zero nele apagava a conta."""
        # Sem código é o caso que isola a guarda: com ele, a do código também rejeitaria o zero.
        for zero, barcode in ((0, None), ("0,00", None), (0, BARCODE)):
            with self.subTest(amount=zero, barcode=barcode):
                recs, vis = self._run(text=LABELS_ONLY + "Desconto 0,00\n", barcode=barcode,
                                      vision=_vision_json(amount=zero, barcode=None))
                vis.assert_called_once()
                self.assertEqual([r["extraction_source"] for r in recs], ["pdf_text"])
                self.assertAlmostEqual(float(recs[0]["amount"]), HALLUCINATED_AMOUNT, places=2)
                self.assertEqual(recs[0]["barcode"], barcode)
                self.assertIn(E.UNANCHORED_WARNING_NOTE, recs[0]["processing_notes"])

    def test_printed_figure_does_not_beat_the_sound_barcode(self):
        recs, vis = self._run(text=LABELS_ONLY + "Outras deduções 12,34\n",
                              vision=_vision_json(amount=12.34, barcode=None))
        vis.assert_called_once()
        self.assertEqual([r["extraction_source"] for r in recs], ["pdf_text"])
        self.assertEqual(recs[0]["barcode"], BARCODE)
        self.assertIn(E.UNANCHORED_WARNING_NOTE, recs[0]["processing_notes"])

    def test_bank_slip_on_a_federal_guide_keeps_the_evidence_that_holds_it(self):
        for doc_type in ("darf", "das", "gps"):
            with self.subTest(doc_type=doc_type):
                recs, vis = self._run(
                    text=LABELS_ONLY + "Principal 999,99\n",
                    payload=_text_payload(document_type=doc_type),
                    vision=_vision_json(document_type=doc_type, amount=UNRELATED_AMOUNT,
                                        barcode=None))
                vis.assert_not_called()
                self.assertEqual(len(recs), 1)
                self.assertTrue(F.is_bank_slip_on_federal_guide(
                    recs[0]["document_type"], recs[0]["barcode"]))

    def test_generic_tax_guide_with_a_bank_slip_is_left_to_the_reader(self):
        """O ASSUNTO ainda pode torná-la federal no leitor, que só retém vendo o código."""
        recs, vis = self._run(
            text=LABELS_ONLY + "Principal 999,99\n",
            payload=_text_payload(document_type="tributo"),
            vision=_vision_json(document_type="tributo", amount=UNRELATED_AMOUNT, barcode=None))
        vis.assert_not_called()
        self.assertTrue(F.is_bank_slip_on_federal_guide("darf", recs[0]["barcode"]))

    def test_replacement_keeps_the_printed_final_beneficiary_and_document_number(self):
        text = (LABELS_ONLY
                + "Beneficiário Final: CREDOR REAL LTDA CNPJ 11.222.333/0001-81\n"
                + "Data do Documento Nº do Documento Espécie Aceite Data Processamento\n"
                + "15/12/2026 778899 DM N 15/12/2026\n"
                + "Total 1.234,56\n")
        recs, _ = self._run(text=text, barcode=None,
                            vision=_vision_json(amount=1234.56, barcode=None,
                                                invoice_number="NN123456",
                                                supplier_name="SECURITIZADORA XYZ SA",
                                                supplier_cnpj="99888777000166"))
        rec = recs[0]
        self.assertEqual(rec["extraction_source"], "pdf_vision")
        self.assertEqual(rec["supplier_name"], "CREDOR REAL LTDA")
        self.assertEqual(rec["supplier_cnpj"], "11222333000181")
        self.assertEqual(rec["invoice_number"], "778899")

    def test_amount_printed_in_the_text_pays_no_vision(self):
        _, vis = self._run(text=READABLE, payload=_text_payload(amount=AMOUNT), barcode=None)
        vis.assert_not_called()

    def test_amount_equal_to_the_barcode_pays_no_vision(self):
        _, vis = self._run(payload=_text_payload(amount=AMOUNT))
        vis.assert_not_called()


class ReplacementDueDateTest(unittest.TestCase):
    """Releitura do valor que volta SEM vencimento: a data impressa não pode se perder.

    Achado da revisão automática do PR 286: com o vencimento prorrogado impresso, o substituto
    visual nascia com a data do fator. Executa `_extract_records`."""

    PRINTED = "2026-12-28"                                  # 11 dias depois do fator
    TEXT = LABELS_ONLY + "Vencimento 28/12/2026\n"
    NO_CODE_TEXT = TEXT + "Total 1.234,56\n"               # sem código, o valor ancora no texto

    def _run(self, text=TEXT, text_code=BARCODE, payload=None, **vision):
        vision = {"due_date": None, **vision}
        with mock.patch.object(E, "is_scanned_pdf", return_value=False), \
                mock.patch.object(E, "extract_with_pdfplumber", return_value=(text, "pdf_text")), \
                mock.patch.object(E, "extract_fields_with_claude",
                                  return_value=payload or _text_payload()), \
                mock.patch.object(E, "_try_barcode_vision", return_value=text_code), \
                mock.patch.object(E, "extract_with_vision",
                                  return_value=(_vision_json(**vision), "pdf_vision")) as vis:
            recs = E._extract_records(Path("prorrogado.pdf"))
        vis.assert_called_once()
        self.assertEqual([r["extraction_source"] for r in recs], ["pdf_vision"])
        return recs[0]

    def _run_without_code(self, payload=None, **vision):
        return self._run(text=self.NO_CODE_TEXT, text_code=None, payload=payload,
                         amount=1234.56, barcode=None, **vision)

    def test_printed_extension_survives_a_reading_without_code_or_date(self):
        rec = self._run(barcode=None)
        self.assertEqual(rec["barcode"], BARCODE)
        self.assertEqual(rec["due_date"], self.PRINTED)

    def test_printed_extension_survives_when_vision_read_the_code_itself(self):
        """O builder aplica o fator antes de qualquer adoção de código: é a 2ª entrada."""
        rec = self._run(barcode=BARCODE)
        self.assertEqual(rec["barcode"], BARCODE)
        self.assertEqual(rec["due_date"], self.PRINTED)

    def test_the_only_due_date_note_is_the_divergence_from_the_factor(self):
        for vision_code in (None, BARCODE):
            with self.subTest(vision_code=vision_code):
                notes = self._run(barcode=vision_code)["processing_notes"]
                due_notes = [n for n in notes.split(" | ") if n.startswith("Vencimento")]
                self.assertEqual(due_notes, [F.due_date_extension_note(self.PRINTED, DUE_DATE)])
                self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, notes)

    def test_printed_date_replaces_the_presumed_one_when_there_is_no_code(self):
        rec = self._run_without_code()
        self.assertIsNone(rec.get("barcode"))
        self.assertEqual(rec["due_date"], self.PRINTED)
        self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, rec["processing_notes"])
        self.assertIn(f"Vencimento gravado {self.PRINTED} pelo texto impresso",
                      rec["processing_notes"])

    def test_a_date_the_vision_read_is_not_overridden(self):
        rec = self._run(due_date="2026-12-22")
        self.assertEqual(rec["due_date"], "2026-12-22")

    def test_different_dates_under_the_label_decide_nothing(self):
        rec = self._run(text=self.TEXT + "Próximo Vencimento 28/01/2027\n")
        self.assertEqual(rec["due_date"], DUE_DATE)

    def test_the_factor_still_arbitrates_the_printed_date(self):
        """Mais de 60 dias além do fator não é prorrogação (dígito de ano ou de mês trocado)."""
        rec = self._run(text=LABELS_ONLY + "Vencimento 28/12/2027\n")
        self.assertEqual(rec["due_date"], DUE_DATE)

    def test_the_date_of_another_title_is_not_borrowed(self):
        """Vision leu OUTRO código íntegro, de mesmo valor e fator: o rótulo não é prova dele."""
        other = _with_valid_dv(BARCODE[:-1] + ("2" if BARCODE[-1] != "2" else "3"))
        self.assertNotEqual(other, BARCODE)
        self.assertFalse(F.barcode_dv_refuted(other))
        rec = self._run(barcode=other)
        self.assertEqual(rec["barcode"], other)
        self.assertEqual(rec["due_date"], DUE_DATE)

    def test_guide_due_date_under_the_label_is_the_tax_one_and_is_not_applied(self):
        rec = self._run_without_code(payload=_text_payload(document_type="gnre"),
                                     document_type="gnre")
        self.assertNotEqual(rec["due_date"], self.PRINTED)


def _with_valid_dv(code: str) -> str:
    """O mesmo código de 44 com o DV geral (posição 5) recalculado."""
    body = code[:4] + code[5:]
    total = sum(int(d) * (2 + i % 8) for i, d in enumerate(reversed(body)))
    dv = 11 - total % 11
    return body[:4] + str(1 if dv in (0, 10, 11) else dv) + body[4:]


class AmountPrintedTest(unittest.TestCase):

    def test_printed_formats(self):
        cases = [(445.45, "Valor 445,45"), (1234.56, "R$ 1.234,56"), (1234.56, "1234,56"),
                 (1234.56, "1,234.56"), (1234.56, "1 234,56"), (1234.56, "1234.56"),
                 (0.99, "Tarifa 0,99"), (500.0, "R$ 500"), (500.0, "Total 500,00"),
                 (133.94, "49,331 $R"), (445.45, "4 4 5 , 4 5")]
        for amount, text in cases:
            with self.subTest(text=text):
                self.assertTrue(E.amount_printed_in_text(amount, text))

    def test_not_printed(self):
        cases = [(332.70, READABLE), (445.45, "1445,45"), (445.45, "44545"),
                 (500.0, "Pedido 500"), (445.45, ""), (445.45, None), (None, READABLE),
                 ("abc", READABLE)]
        for amount, text in cases:
            with self.subTest(amount=amount, text=text):
                self.assertFalse(E.amount_printed_in_text(amount, text))


if __name__ == "__main__":
    unittest.main()

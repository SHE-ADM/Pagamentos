"""
Guia DAMSP lida pelo Vision com dia e mês trocados — caso conta 2941 (03/12/2026).

Vencimento impresso 10/12/2026, gravado 2026-10-12. Duas falhas encadeadas: o modelo CONVERTIA a
data para ISO invertendo dia e mês, e devolvia a linha de arrecadação com 50 dígitos, recusada em
silêncio (sem nota, sem releitura, sem chave de dedup).

Três defesas:
  1. data visual ambígua é relida à parte, TRANSCRITA como impressa (DD/MM/AAAA);
  2. linha com tamanho inválido é anotada e relida; arrecadação de 47 não vira boleto;
  3. na guia de São Paulo (convênio 5701) a data do código de barras vence a lida.
"""

import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "pdf-contas-pagar" / "scripts"))
sys.path.insert(0, str(_ROOT / "skills" / "email-reader" / "scripts"))

import extract_pdf as E    # noqa: E402
import febraban as F       # noqa: E402
import read_emails as R    # noqa: E402

import pytest              # noqa: E402

# Oráculos de 2026: o "hoje" da máquina não pode entrar na conta (ver `fixed_clock`).
pytestmark = pytest.mark.usefixtures("fixed_clock")

# Referência à função REAL: o conftest a neutraliza durante cada teste.
_RELEITURA_DATA = E._try_due_date_vision

# Linha REAL impressa na guia da conta 2941 e a que o modelo devolveu (50 dígitos).
LINHA = "818000000012069457012614210020057032750800299389"
LINHA_50 = "81800000001206945701261402100200570320275080029938"
VALOR = 106.94
VENCIMENTO = "2026-12-10"
INVERTIDA = "2026-10-12"
EXTRAIDO_EM = "2026-12-03T14:50:49+00:00"

# Demais guias do acervo conferidas contra o vencimento: (linha, valor embutido, data).
ACERVO = (
    ("818700000007795257012614110020056757925400299243", "2026-11-10"),
    ("818300000000796657012610013020056577352500299678", "2026-10-13"),
    ("818000001159486157012606810470044215166400399805", "2026-08-10"),
    ("818000001159486157012606710470044219124300399999", "2026-07-10"),
)
GNRE_OUTRO_CONVENIO = "858800000008475100902623120120260736170318519000"


def _json_guia(**over):
    base = {"document_type": "ISS", "amount": VALOR, "due_date": "10/12/2026",
            "payment_deadline": "10/12/2026", "barcode": LINHA,
            "supplier_name": "PREFEITURA DO MUNICIPIO DE SAO PAULO"}
    base.update(over)
    return json.dumps(base)


def _extrair(raw, releitura=None):
    """`_extract_records` (função de topo) sobre um PDF escaneado."""
    with mock.patch.object(E, "is_scanned_pdf", return_value=True), \
            mock.patch.object(E, "extract_with_vision", return_value=(raw, "pdf_vision")), \
            mock.patch.object(E, "_try_barcode_vision", return_value=releitura) as rel:
        return E._extract_records(Path("guia.pdf")), rel


class DataTranscritaTest(unittest.TestCase):

    def test_data_br_vira_iso_e_iso_continua_aceito(self):
        for lida in ("10/12/2026", "2026-12-10"):
            with self.subTest(lida=lida):
                rec = E.build_record_from_json(
                    Path("x.pdf"), {"due_date": lida, "issue_date": lida}, "pdf_text")
                self.assertEqual((rec["due_date"], rec["issue_date"]), (VENCIMENTO, VENCIMENTO))

    def test_data_ilegivel_nunca_chega_crua_e_fica_anotada(self):
        rec = E.build_record_from_json(Path("x.pdf"), {"due_date": "10/12/26"}, "pdf_vision")
        self.assertRegex(rec["due_date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn("Data ilegível descartada (due_date: '10/12/26')", rec["processing_notes"])
        self.assertIn(E.DUE_DATE_ABSENT_NOTE, rec["processing_notes"])

    def test_nulo_textual_nao_gera_nota_de_data(self):
        for vazio in (None, "", "null"):
            with self.subTest(vazio=vazio):
                rec = E.build_record_from_json(Path("x.pdf"), {"due_date": vazio}, "pdf_text")
                self.assertNotIn("ilegível", rec["processing_notes"] or "")


class TamanhoInvalidoTest(unittest.TestCase):

    def test_arrecadacao_de_47_nao_vira_boleto_bancario(self):
        self.assertIsNone(F.normalize_barcode_allow_misread(LINHA[:-1]))
        self.assertIsNone(F.normalize_barcode(LINHA[:-1]))

    def test_boleto_bancario_de_47_continua_convertendo(self):
        linha = "23793391009000000437507000842000315250000018190"
        self.assertEqual(len(F.normalize_barcode_allow_misread(linha)), 44)

    def test_linha_de_50_e_relida_e_recuperada(self):
        recs, rel = _extrair(_json_guia(barcode=LINHA_50), releitura=LINHA)
        rel.assert_called_once()
        self.assertEqual(recs[0]["barcode"], LINHA)
        self.assertFalse(F.barcode_was_discarded(recs[0]["processing_notes"]))

    def test_releitura_falha_deixa_a_marca_de_descarte(self):
        for ruim in (LINHA_50, LINHA[:-1]):
            with self.subTest(tamanho=len(ruim)):
                recs, _ = _extrair(_json_guia(barcode=ruim), releitura=None)
                self.assertIsNone(recs[0]["barcode"])
                self.assertTrue(F.barcode_was_discarded(recs[0]["processing_notes"]))
                self.assertIn(f"({len(ruim)} dígitos)", recs[0]["processing_notes"])

    def test_linha_bancaria_invalida_so_informa(self):
        rec = E.build_record_from_json(Path("x.pdf"), {"barcode": "2" * 46}, "pdf_vision")
        self.assertIn("tamanho inválido (46 dígitos)", rec["processing_notes"])
        self.assertFalse(F.barcode_was_discarded(rec["processing_notes"]))

    def test_numero_curto_no_campo_nao_gera_nota(self):
        rec = E.build_record_from_json(Path("x.pdf"), {"barcode": "123456"}, "pdf_vision")
        self.assertNotIn("tamanho inválido", rec["processing_notes"] or "")

    def test_texto_recuperacao_recusada_preserva_o_codigo_do_modelo(self):
        with mock.patch.object(E, "extract_fields_with_claude",
                               return_value=json.loads(_json_guia())), \
                mock.patch.object(E, "_try_barcode_vision", return_value=LINHA[:-1]):
            rec = E._build_records_text(Path("g.pdf"), "texto sem linha", "pdf_text")[0]
        self.assertEqual(rec["barcode"], LINHA)


class DataDoCodigoDeSaoPauloTest(unittest.TestCase):

    def test_acervo_conferido(self):
        for linha, data in ((LINHA, VENCIMENTO),) + ACERVO:
            with self.subTest(data=data):
                valor = F.amount_from_arrecadacao(linha)
                self.assertEqual(F.damsp_due_date(linha, valor, EXTRAIDO_EM), data)

    def test_gates(self):
        casos = {
            "valor divergente": (LINHA, VALOR + 1, EXTRAIDO_EM),
            "sem valor": (LINHA, None, EXTRAIDO_EM),
            "forma de 44 (sem DV de bloco)": (F.arrecadacao_44(LINHA), VALOR, EXTRAIDO_EM),
            "DV de bloco errado": (LINHA[:11] + "9" + LINHA[12:], VALOR, EXTRAIDO_EM),
            "outro convênio": (GNRE_OUTRO_CONVENIO,
                               F.amount_from_arrecadacao(GNRE_OUTRO_CONVENIO), EXTRAIDO_EM),
            "longe da referência": (LINHA, VALOR, "2020-01-01"),
            "vazio": (None, VALOR, EXTRAIDO_EM),
        }
        for nome, (linha, valor, ref) in casos.items():
            with self.subTest(caso=nome):
                self.assertIsNone(F.damsp_due_date(linha, valor, ref))

    def test_vision_com_data_invertida_grava_a_do_codigo(self):
        recs, _ = _extrair(_json_guia(due_date=INVERTIDA, payment_deadline=INVERTIDA))
        rec = recs[0]
        self.assertEqual(rec["due_date"], VENCIMENTO)
        self.assertIn(f"{F.DAMSP_DUE_NOTE_PREFIX}: {INVERTIDA} → {VENCIMENTO}",
                      rec["processing_notes"])
        self.assertEqual(rec["processing_notes"].count(F.DAMSP_DUE_NOTE_PREFIX), 1)

    def test_codigo_recuperado_na_releitura_tambem_corrige_a_data(self):
        recs, _ = _extrair(_json_guia(barcode=LINHA_50, due_date=INVERTIDA,
                                      payment_deadline=INVERTIDA, invoice_number=None),
                           releitura=LINHA)
        self.assertEqual(recs[0]["due_date"], VENCIMENTO)
        rec = recs[0]
        self.assertEqual(rec["due_date"], VENCIMENTO)
        # O número sintético embute o vencimento: tem de acompanhar a data corrigida.
        self.assertEqual(rec["invoice_number"], E.fallback_invoice_number(
            rec["document_type"], VENCIMENTO, rec["amount"], rec["payment_method"]))

    def test_texto_impresso_divergente_nao_vence_o_codigo(self):
        rec = {"barcode": LINHA, "amount": VALOR, "due_date": VENCIMENTO,
               "extracted_at": EXTRAIDO_EM, "document_type": "iss"}
        E.apply_text_due_date(rec, "Vencimento 12/10/2026\nPagar até 12/10/2026")
        self.assertEqual(rec["due_date"], VENCIMENTO)

    def test_data_presumida_sai_com_a_marca(self):
        recs, _ = _extrair(_json_guia(due_date=None, payment_deadline=None, invoice_number=None))
        self.assertEqual(recs[0]["due_date"], VENCIMENTO)
        self.assertEqual(recs[0]["invoice_number"], E.fallback_invoice_number(
            recs[0]["document_type"], VENCIMENTO, recs[0]["amount"], recs[0]["payment_method"]))
        self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, recs[0]["processing_notes"] or "")


class ReleituraDaDataTest(unittest.TestCase):
    """Guia SEM código determinístico: a releitura dedicada confere dia × mês."""

    def _extrair(self, releitura, **over):
        campos = {"barcode": None, "due_date": INVERTIDA, "payment_deadline": None,
                  "invoice_number": None}
        campos.update(over)
        with mock.patch.object(E, "_try_due_date_vision", return_value=releitura) as data:
            recs, _ = _extrair(_json_guia(**campos))
        return recs[0], data

    def test_troca_confirmada_e_adotada_pelo_topo(self):
        rec, data = self._extrair(VENCIMENTO)
        data.assert_called_once()
        self.assertEqual(rec["due_date"], VENCIMENTO)
        self.assertIn(f"{E.DUE_DATE_SWAP_NOTE_PREFIX}: {INVERTIDA} → {VENCIMENTO}",
                      rec["processing_notes"])
        self.assertEqual(rec["invoice_number"], E.fallback_invoice_number(
            rec["document_type"], VENCIMENTO, rec["amount"], rec["payment_method"]))

    def test_imagem_anexada_tambem_confere(self):
        raw = _json_guia(barcode=None, due_date=INVERTIDA, payment_deadline=None)
        with mock.patch.object(E, "extract_with_vision", return_value=(raw, "image_vision")), \
                mock.patch.object(E, "_try_due_date_vision", return_value=VENCIMENTO):
            rec = E._extract_image(Path("guia.jpg"))[0]
        self.assertEqual(rec["due_date"], VENCIMENTO)

    def test_confirmacao_e_falha_nao_alteram(self):
        for releitura in (INVERTIDA, None):
            with self.subTest(releitura=releitura):
                rec, _ = self._extrair(releitura)
                self.assertEqual(rec["due_date"], INVERTIDA)
                self.assertNotIn("Releitura", rec["processing_notes"] or "")

    def test_outra_data_so_anota(self):
        rec, _ = self._extrair("2026-09-24")
        self.assertEqual(rec["due_date"], INVERTIDA)
        self.assertIn("Releitura da data leu 2026-09-24", rec["processing_notes"])

    def test_nao_paga_releitura_sem_ambiguidade_ou_com_fonte_deterministica(self):
        casos = {
            "dia > 12": {"due_date": "2026-12-15"},
            "dia == mês": {"due_date": "2026-12-12"},
            "data presumida": {"due_date": None},
            "guia de São Paulo": {"barcode": LINHA},
        }
        for nome, campos in casos.items():
            with self.subTest(caso=nome):
                _, data = self._extrair(VENCIMENTO, **campos)
                data.assert_not_called()

    def test_texto_ou_fator_que_confirmam_dispensam(self):
        base = {"extraction_source": "pdf_vision", "due_date": INVERTIDA, "amount": VALOR}
        self.assertFalse(E._due_date_needs_check({**base, "amount": None}, None))
        self.assertTrue(E._due_date_needs_check(base, None))
        self.assertFalse(E._due_date_needs_check(base, "Vencimento 12/10/2026"))
        self.assertFalse(E._due_date_needs_check({**base, "extraction_source": "pdf_text"}, None))
        boleto = {"extraction_source": "pdf_vision", "due_date": "2026-07-08", "amount": 502.40,
                  "barcode": "23792152400000502400289090000010602503122940",
                  "issue_date": "2026-07-01"}
        with mock.patch.object(E, "authoritative_barcode_due_date", return_value="2026-07-08"):
            self.assertFalse(E._due_date_needs_check(boleto, None))

    def test_documento_fiscal_puro_nao_paga_a_releitura(self):
        """NF-e/NFS-e/CT-e sem código é PULADA: a data dela nunca vira conta. Com código
        (combinada com boleto) a conferência continua valendo."""
        base = {"extraction_source": "pdf_vision", "due_date": INVERTIDA, "amount": VALOR}
        for tipo in ("nfe", "nfse", "cte"):
            with self.subTest(tipo=tipo):
                self.assertFalse(E._due_date_needs_check({**base, "document_type": tipo}, None))
                com_codigo = {**base, "document_type": tipo, "barcode": "23792152400000502400289090000010602503122940"}
                self.assertTrue(E._due_date_needs_check(com_codigo, None))
        self.assertTrue(E._due_date_needs_check({**base, "document_type": "boleto"}, None))

    def test_documento_fiscal_com_pix_continua_conferindo(self):
        """NFS-e escaneada com PIX copia e cola é cobrança (o prompt a classifica como boleto):
        sem código de barras, mas com instrumento pagável, a data ainda vira conta."""
        base = {"extraction_source": "pdf_vision", "due_date": INVERTIDA, "amount": VALOR,
                "document_type": "nfse"}
        for forma in ("boleto", "pix"):
            with self.subTest(forma=forma):
                self.assertTrue(E._due_date_needs_check({**base, "payment_method": forma}, None))
        self.assertFalse(E._due_date_needs_check({**base, "payment_method": "outro"}, None))

    def test_funcao_real_so_aceita_a_transcricao_br(self):
        for resposta, esperado in (("10/12/2026", VENCIMENTO), ("2026-12-10", None),
                                   ("null", None), ("vence 10/12/2026", None)):
            cliente = mock.Mock()
            cliente.messages.create.return_value.content = [mock.Mock(text=resposta)]
            with self.subTest(resposta=resposta), \
                    mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "x"}), \
                    mock.patch("anthropic.Anthropic", return_value=cliente), \
                    mock.patch.object(E, "_vision_source_block",
                                      return_value=({"type": "image"}, "image_vision")):
                self.assertEqual(_RELEITURA_DATA(Path("g.png")), esperado)

    def test_funcao_real_engole_falha_da_api_com_aviso(self):
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "x"}), \
                mock.patch("anthropic.Anthropic", side_effect=RuntimeError("fora")), \
                mock.patch.object(E, "_vision_source_block",
                                  return_value=({"type": "image"}, "image_vision")), \
                self.assertLogs(E.log, "WARNING"):
            self.assertIsNone(_RELEITURA_DATA(Path("g.png")))


class GravacaoTest(unittest.TestCase):
    """Executa `register_financial`: é o choke point do corpo do e-mail e dos reprocessos."""

    def _gravar(self, **over):
        payload = {"barcode": LINHA, "amount": VALOR, "due_date": INVERTIDA,
                   "extracted_at": EXTRAIDO_EM, "document_type": "iss",
                   "processing_notes": R.DUE_DATE_PRESUMED_NOTE, "created_by": "x",
                   "sk_company": 1}
        payload.update(over)
        ctrl = R.SupabaseControl.__new__(R.SupabaseControl)
        ctrl._available, ctrl.base, ctrl.headers = True, "https://x.invalid", {}
        resposta = mock.MagicMock()
        resposta.__enter__.return_value.read.return_value = b'[{"id": 1}]'
        with mock.patch.object(R.urllib.request, "urlopen", return_value=resposta) as http:
            self.assertEqual(ctrl.register_financial(payload), 1)
        return json.loads(http.call_args.args[0].data)

    def test_grava_a_data_do_codigo_e_retira_a_presuncao(self):
        gravado = self._gravar()
        self.assertEqual(gravado["due_date"], VENCIMENTO)
        self.assertNotIn(R.DUE_DATE_PRESUMED_NOTE, gravado["processing_notes"])
        self.assertIn(F.DAMSP_DUE_NOTE_PREFIX, gravado["processing_notes"])

    def test_outro_convenio_fica_intacto(self):
        gravado = self._gravar(barcode=GNRE_OUTRO_CONVENIO,
                               amount=F.amount_from_arrecadacao(GNRE_OUTRO_CONVENIO))
        self.assertEqual(gravado["due_date"], INVERTIDA)


if __name__ == "__main__":
    unittest.main()

"""
Boleto escaneado em lote com código de barras perdido e dia/mês trocados — caso conta 3022
(04/12/2026).

PDF com 6 boletos: em UM deles o modelo engoliu 3 dígitos da linha de 47, o resto passou por
"código de 44", foi refutado e descartado, e o vencimento 02/01/2027 foi gravado como 01/02/2027.
A conferência de dia/mês não rodava com mais de um pagável.

Duas defesas:
  1. a linha perdida é relida COMO IMPRESSA e adotada só com os três DVs de campo, o DV geral, o
     valor e correspondência única; o fator então corrige a data;
  2. a conferência de dia/mês vale para N pagáveis, pela mesma releitura; sem confirmação, a
     conta sem código leva observação.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "pdf-contas-pagar" / "scripts"))

import extract_pdf as E    # noqa: E402
import febraban as F       # noqa: E402

# Referência à função REAL: o conftest a neutraliza durante cada teste.
_RELEITURA_BOLETOS = E._try_bank_slips_vision

# Linha impressa na conta 3022 e o que a leitura principal devolveu (3 dígitos a menos).
LINHA = "42297005070000336631700090771528216790000830300"
QUEBRADA = "42297005070000336617009077152821679000083030"
CODIGO = "42292167900008303007005000003366310009077152"
VALOR = 8303.00
EMISSAO = "2026-10-14"
VENCIMENTO = "2027-01-02"
INVERTIDA = "2027-02-01"

# Irmão do mesmo PDF, lido certo (conta 3021).
IRMAO = "00190000090212007062487379326116316780000117565"


def _item(**over):
    base = {"document_type": "boleto", "amount": VALOR, "due_date": INVERTIDA,
            "issue_date": EMISSAO, "barcode": QUEBRADA, "invoice_number": "353793-3",
            "supplier_name": "KALIMO TEXTIL LTDA"}
    base.update(over)
    return base


def _item_irmao():
    return _item(amount=1175.65, due_date="2027-01-01", issue_date="2026-10-01",
                 barcode=IRMAO, invoice_number="252419/02")


def _slip(linha=LINHA, due=VENCIMENTO, amount=VALOR):
    return {"barcode": F.barcode_from_printed_line(linha), "due_date": due, "amount": amount}


def _extrair(itens, slips, data_unica=None):
    """`_extract_records` (função de topo) sobre um PDF escaneado."""
    with mock.patch.object(E, "is_scanned_pdf", return_value=True), \
            mock.patch.object(E, "extract_with_vision",
                              return_value=(json.dumps(itens), "pdf_vision")), \
            mock.patch.object(E, "_try_due_date_vision", return_value=data_unica), \
            mock.patch.object(E, "_try_bank_slips_vision", return_value=slips) as releitura:
        return E._extract_records(Path("scan.pdf")), releitura


class LinhaImpressaTest(unittest.TestCase):

    def test_linha_integra_vira_o_codigo_de_44(self):
        self.assertEqual(F.barcode_from_printed_line(LINHA), CODIGO)
        mascarada = "42297.00507 00003.366317 00090.771528 2 16790000830300"
        self.assertEqual(F.barcode_from_printed_line(mascarada), CODIGO)

    def test_qualquer_digito_trocado_e_recusado(self):
        aceitos = [
            (i, d) for i in range(len(LINHA)) for d in "0123456789"
            if d != LINHA[i]
            and F.barcode_from_printed_line(LINHA[:i] + d + LINHA[i + 1:]) is not None
        ]
        self.assertEqual(aceitos, [])

    def test_cada_dv_de_campo_e_exigido(self):
        for posicao in (9, 20, 31):
            with self.subTest(posicao=posicao):
                errado = str((int(LINHA[posicao]) + 1) % 10)
                self.assertIsNone(F.barcode_from_printed_line(
                    LINHA[:posicao] + errado + LINHA[posicao + 1:]))

    def test_formas_que_nao_sao_linha_bancaria_de_47(self):
        for entrada in (None, "", CODIGO, QUEBRADA, LINHA[:-1], LINHA + "0",
                        "818000000012069457012614210020057032750800299389"):
            with self.subTest(entrada=entrada):
                self.assertIsNone(F.barcode_from_printed_line(entrada))


class RecuperacaoTest(unittest.TestCase):

    def test_o_codigo_quebrado_e_descartado_sem_a_releitura(self):
        """Sanidade do cenário: é este o estado gravado na conta 3022."""
        recs, _ = _extrair([_item(), _item_irmao()], slips=[])
        self.assertIsNone(recs[0]["barcode"])
        self.assertEqual(recs[0]["due_date"], INVERTIDA)
        self.assertIn(E.DUE_DATE_UNCONFIRMED_NOTE, recs[0]["processing_notes"])

    def test_lote_recupera_o_codigo_e_o_fator_corrige_a_data(self):
        recs, releitura = _extrair([_item(), _item_irmao()], slips=[_slip()])
        releitura.assert_called_once()
        rec = recs[0]
        self.assertEqual((rec["barcode"], rec["due_date"]), (CODIGO, VENCIMENTO))
        self.assertFalse(F.barcode_was_discarded(rec["processing_notes"]))
        self.assertNotIn(E.DUE_DATE_UNCONFIRMED_NOTE, rec["processing_notes"])
        self.assertIn(f"{INVERTIDA} → {VENCIMENTO}", rec["processing_notes"])
        self.assertEqual(recs[1]["due_date"], "2027-01-01")

    def test_documento_de_um_boleto_tambem_recupera(self):
        recs, _ = _extrair([_item(invoice_number=None)], slips=[_slip()])
        rec = recs[0]
        self.assertEqual((rec["barcode"], rec["due_date"]), (CODIGO, VENCIMENTO))
        self.assertEqual(rec["invoice_number"], E.fallback_invoice_number(
            rec["document_type"], VENCIMENTO, rec["amount"], rec["payment_method"]))

    def test_valor_divergente_nao_adota(self):
        recs, _ = _extrair([_item(amount=VALOR + 1), _item_irmao()], slips=[_slip()])
        self.assertIsNone(recs[0]["barcode"])

    def test_duas_parcelas_iguais_perdidas_ficam_sem_codigo(self):
        recs, _ = _extrair([_item(), _item(invoice_number="353793-4")], slips=[_slip()])
        self.assertEqual([r["barcode"] for r in recs], [None, None])
        for rec in recs:
            self.assertIn(E.DUE_DATE_UNCONFIRMED_NOTE, rec["processing_notes"])

    def test_linha_ja_usada_por_um_irmao_nao_e_repetida(self):
        recs, _ = _extrair([_item(), _item(barcode=LINHA, invoice_number="x")],
                           slips=[_slip()])
        self.assertIsNone(recs[0]["barcode"])
        self.assertEqual(recs[1]["barcode"], CODIGO)

    def test_duas_linhas_candidatas_de_mesmo_valor_nao_adotam(self):
        outra = _slip()
        outra["barcode"] = CODIGO[:-1] + "3"     # mesmo valor embutido, outro título
        recs, _ = _extrair([_item(), _item_irmao()], slips=[_slip(), outra])
        self.assertIsNone(recs[0]["barcode"])

    def test_linha_de_tamanho_invalido_tambem_e_recuperada(self):
        recs, _ = _extrair([_item(barcode=LINHA[:-2]), _item_irmao()], slips=[_slip()])
        self.assertEqual(recs[0]["barcode"], CODIGO)
        self.assertNotIn(E.BANK_LENGTH_NOTE_PREFIX, recs[0]["processing_notes"])

    def test_lote_confirmado_pelo_fator_nao_paga_releitura(self):
        _, releitura = _extrair([_item(barcode=LINHA), _item_irmao()], slips=[])
        releitura.assert_not_called()

    def test_boleto_sem_codigo_lido_nao_paga_recuperacao(self):
        _, releitura = _extrair(
            [_item(barcode=None, due_date="2027-01-15"), _item_irmao()], slips=[])
        releitura.assert_not_called()


class NadaDoCodigoPerdidoSobreviveTest(unittest.TestCase):
    """Achados do review adversarial sobre a própria recuperação."""

    def test_fator_do_codigo_descartado_nao_vira_data_lida(self):
        """Código de 44 com valor certo e fator 10 dias à frente: o builder o usa e depois
        descarta pelo DV. A linha conferida tem de voltar à data do fator correto."""
        errado = CODIGO[:5] + "1689" + CODIGO[9:]
        self.assertTrue(F.barcode_dv_refuted(errado))
        recs, _ = _extrair([_item(barcode=errado, due_date=VENCIMENTO), _item_irmao()],
                           slips=[_slip()])
        self.assertEqual((recs[0]["barcode"], recs[0]["due_date"]), (CODIGO, VENCIMENTO))
        self.assertNotIn("2027-01-12", recs[0]["processing_notes"] or "")

    def test_data_presumida_nao_vence_o_fator_recuperado(self):
        def presume(rec, notas):
            if not rec.get("due_date"):
                rec["due_date"] = "2027-01-20"          # "hoje" de um boleto já vencido
                notas.append(E.DUE_DATE_ABSENT_NOTE)

        with mock.patch.object(E, "ensure_due_date", side_effect=presume):
            recs, _ = _extrair([_item(due_date=None, barcode=LINHA[:-2]), _item_irmao()],
                               slips=[_slip()])
        self.assertEqual(recs[0]["due_date"], VENCIMENTO)
        self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, recs[0]["processing_notes"] or "")

    def test_linha_de_outra_parcela_nao_e_adotada(self):
        """Só um registro lido; a linha dele falha e a da outra parcela confere."""
        outra = _slip(due="2027-02-02")
        ilegivel = {"barcode": None, "due_date": VENCIMENTO, "amount": VALOR}
        recs, _ = _extrair([_item(), _item_irmao()], slips=[outra, ilegivel])
        self.assertIsNone(recs[0]["barcode"])

    def test_outra_parcela_sem_linha_nem_data_tambem_veta(self):
        muda = {"barcode": None, "due_date": None, "amount": VALOR}
        recs, _ = _extrair([_item(), _item_irmao()], slips=[_slip(due="2027-02-02"), muda])
        self.assertIsNone(recs[0]["barcode"])
        self.assertIn(E.DUE_DATE_UNCONFIRMED_NOTE, recs[0]["processing_notes"])

    def test_entrada_repetida_com_a_mesma_data_nao_veta(self):
        """Recibo e ficha do mesmo boleto, um deles com a linha ilegível."""
        repetida = {"barcode": None, "due_date": VENCIMENTO, "amount": VALOR}
        recs, _ = _extrair([_item(), _item_irmao()], slips=[_slip(), repetida])
        self.assertEqual(recs[0]["barcode"], CODIGO)

    def test_troca_para_antes_da_emissao_so_anota(self):
        rec = {"due_date": "2026-12-01", "issue_date": "2026-11-20", "amount": VALOR}
        self.assertFalse(E._apply_reread_due_date(rec, "2026-01-12"))
        self.assertEqual(rec["due_date"], "2026-12-01")
        self.assertIn(E.DUE_DATE_DIVERGES_NOTE_PREFIX, rec["processing_notes"])

    def test_chave_de_nfse_nao_paga_releitura(self):
        _, releitura = _extrair(
            [_item(document_type="nfse", barcode="3" * 50, due_date="2027-01-15")], slips=[])
        releitura.assert_not_called()


class DiaMesEmLoteTest(unittest.TestCase):
    """Sem linha recuperável, a data ambígua ainda é conferida com N pagáveis."""

    def _lote(self, slips, **over):
        campos = {"barcode": None}
        campos.update(over)
        return _extrair([_item(**campos), _item_irmao()], slips=slips)[0]

    def _so_data(self, due, amount=VALOR):
        return {"barcode": None, "due_date": due, "amount": amount}

    def test_troca_confirmada_pelo_valor(self):
        rec = self._lote([self._so_data(VENCIMENTO)])[0]
        self.assertEqual(rec["due_date"], VENCIMENTO)
        self.assertIn(E.DUE_DATE_SWAP_NOTE_PREFIX, rec["processing_notes"])

    def test_outra_data_so_anota(self):
        rec = self._lote([self._so_data("2027-03-20")])[0]
        self.assertEqual(rec["due_date"], INVERTIDA)
        self.assertIn(E.DUE_DATE_DIVERGES_NOTE_PREFIX, rec["processing_notes"])

    def test_datas_discordantes_do_mesmo_valor_nao_trocam(self):
        rec = self._lote([self._so_data(VENCIMENTO), self._so_data(INVERTIDA)])[0]
        self.assertEqual(rec["due_date"], INVERTIDA)

    def test_outra_entrada_do_mesmo_valor_sem_data_nao_deixa_trocar(self):
        rec = self._lote([self._so_data(VENCIMENTO), self._so_data(None)])[0]
        self.assertEqual(rec["due_date"], INVERTIDA)
        self.assertNotIn(E.DUE_DATE_SWAP_NOTE_PREFIX, rec["processing_notes"] or "")

    def test_valor_repetido_entre_registros_nao_casa(self):
        recs, _ = _extrair([_item(barcode=None), _item(barcode=None, invoice_number="y")],
                           slips=[self._so_data(VENCIMENTO)])
        self.assertEqual([r["due_date"] for r in recs], [INVERTIDA, INVERTIDA])

    def test_notas_novas_sao_notas_de_vencimento(self):
        """A gravação remove a nota de estado quando muda a data."""
        notas = f"{E.DUE_DATE_UNCONFIRMED_NOTE} | {E.DUE_DATE_DIVERGES_NOTE_PREFIX} x | outra"
        self.assertEqual(F.strip_due_date_notes(notas), "outra")


class CaminhosVisuaisTest(unittest.TestCase):

    def test_tier2_com_varios_pagaveis_passa_pelas_conferencias(self):
        texto = [{"amount": None}]
        with mock.patch.object(E, "_text_read_incomplete", return_value="valor"), \
                mock.patch.object(E, "extract_with_vision", return_value=(
                    json.dumps([_item(), _item_irmao()]), "pdf_vision")), \
                mock.patch.object(E, "_vision_recovers", return_value=True), \
                mock.patch.object(E, "_try_bank_slips_vision", return_value=[_slip()]):
            recs = E._tier2_vision(Path("x.pdf"), texto, None)
        self.assertEqual(recs[0]["due_date"], VENCIMENTO)

    def test_imagem_recupera(self):
        with mock.patch.object(E, "extract_with_vision",
                               return_value=(json.dumps([_item()]), "image_vision")), \
                mock.patch.object(E, "_try_bank_slips_vision", return_value=[_slip()]):
            rec = E._extract_image(Path("b.jpg"))[0]
        self.assertEqual(rec["barcode"], CODIGO)

    def test_imagem_do_docx_recupera(self):
        with tempfile.TemporaryDirectory() as td:
            imagem = Path(td) / "img.png"
            imagem.write_bytes(b"x")
            with mock.patch.object(E, "docx_text", return_value=""), \
                    mock.patch.object(E, "docx_largest_image", return_value=imagem), \
                    mock.patch.object(E, "extract_with_vision",
                                      return_value=(json.dumps([_item()]), "image_vision")), \
                    mock.patch.object(E, "_try_bank_slips_vision", return_value=[_slip()]):
                rec = E._extract_docx(Path("b.docx"))[0]
        self.assertEqual((rec["barcode"], rec["due_date"]), (CODIGO, VENCIMENTO))


class ReleituraRealTest(unittest.TestCase):

    def _ler(self, texto=None, erro=None):
        cliente = mock.Mock()
        if erro:
            cliente.messages.create.side_effect = erro
        else:
            resposta = cliente.messages.create.return_value
            resposta.content = [mock.Mock(type="text", text=texto)]
            resposta.stop_reason = "end_turn"
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "x"}), \
                mock.patch("anthropic.Anthropic", return_value=cliente), \
                mock.patch.object(E, "_vision_source_block",
                                  return_value=({"type": "document"}, "pdf_vision")):
            return _RELEITURA_BOLETOS(Path("g.pdf"))

    def test_converte_a_resposta(self):
        resposta = json.dumps([
            {"linha_digitavel": LINHA, "vencimento": "02/01/2027", "valor": "8.303,00"},
            {"linha_digitavel": QUEBRADA, "vencimento": "2027-01-02", "valor": None},
        ])
        self.assertEqual(self._ler(resposta), [
            {"barcode": CODIGO, "due_date": VENCIMENTO, "amount": VALOR},
            {"barcode": None, "due_date": None, "amount": None},
        ])

    def test_falha_e_resposta_ilegivel_devolvem_vazio_com_aviso(self):
        for caso in ({"erro": RuntimeError("fora")}, {"texto": "não sei"}):
            with self.subTest(caso=list(caso)), self.assertLogs(E.log, "WARNING"):
                self.assertEqual(self._ler(**caso), [])


if __name__ == "__main__":
    unittest.main()

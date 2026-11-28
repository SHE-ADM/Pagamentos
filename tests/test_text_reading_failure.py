"""Leitura de texto que falha (conta 2678, 2026-11-25) e o que a cerca.

Travas:
  1. `extract_fields_with_claude` / `extract_with_vision` RELEEM uma vez o JSON malformado;
  2. NAO ha contingencia por regex: a falha vai ao Vision e, falhando tambem, vira registro de
     falha — nenhum valor, vencimento, fornecedor ou CNPJ e deduzido do texto;
  3. o codigo IMPRESSO no texto so entra no registro do Vision quando o valor o confirma;
  4. a linha digitavel quebrada escolhe o bloco certo.
"""
import json
import sys
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "pdf-contas-pagar" / "scripts"
sys.path.insert(0, str(_SCRIPTS_DIR))

import extract_pdf as E  # noqa: E402

LINHA = "00190.00009 01476.665003 00081.086175 9 16540000071614"
BARCODE_44 = "00199165400000716140000001476665000008108617"


# Linha digitavel de arrecadacao impressa no PDF real da conta 1101.
LINHA_ARRECADACAO = "85800000000-3 51000123202-8 60917454603-5 38037423190-4"


def _codigo(texto):
    """Codigo de 44 digitos da linha digitavel impressa no texto."""
    return E.normalize_barcode_allow_misread(E.extract_linha_digitavel(texto))

JSON_OK = '{"amount": 716.14, "document_type": "boleto"}'
JSON_QUEBRADO = '{"barcode": "0019 4".replace(" ",""), "amount": 716.14}'


def _resp(text):
    r = mock.MagicMock()
    r.stop_reason = "end_turn"
    r.content = [mock.MagicMock(type="text", text=text)]
    return r


class RetryDoJsonMalformadoTest(unittest.TestCase):
    def _run(self, respostas):
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test"}), \
                mock.patch("anthropic.Anthropic") as Anthropic:
            create = Anthropic.return_value.messages.create
            create.side_effect = [_resp(t) for t in respostas]
            try:
                return E.extract_fields_with_claude("texto"), create
            except json.JSONDecodeError:
                return None, create

    def test_json_malformado_e_retentado_e_aproveita_a_segunda_leitura(self):
        data, create = self._run([JSON_QUEBRADO, JSON_OK])
        self.assertEqual(create.call_count, 2)
        self.assertEqual(data["amount"], 716.14)

    def test_json_valido_nao_gasta_segunda_chamada(self):
        _, create = self._run([JSON_OK])
        self.assertEqual(create.call_count, 1)

    def test_truncagem_nao_e_retentada(self):
        # max_tokens != JSON malformado: repetir a mesma leitura estouraria o teto de novo.
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test"}), \
                mock.patch("anthropic.Anthropic") as Anthropic:
            create = Anthropic.return_value.messages.create
            trunc = _resp(JSON_OK)
            trunc.stop_reason = "max_tokens"
            create.side_effect = [trunc, _resp(JSON_OK)]
            with self.assertRaises(E.VisionTruncatedError):
                E.extract_fields_with_claude("texto")
        self.assertEqual(create.call_count, 1)

    def test_erro_de_api_nao_e_retentado(self):
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test"}), \
                mock.patch("anthropic.Anthropic") as Anthropic:
            create = Anthropic.return_value.messages.create
            create.side_effect = RuntimeError("boom")
            with self.assertRaises(RuntimeError):
                E.extract_fields_with_claude("texto")
        self.assertEqual(create.call_count, 1)

    def test_esgotadas_as_tentativas_propaga_o_erro(self):
        data, create = self._run([JSON_QUEBRADO] * E.JSON_PARSE_ATTEMPTS)
        self.assertIsNone(data)  # JSONDecodeError propagou
        self.assertEqual(create.call_count, E.JSON_PARSE_ATTEMPTS)


class RetryNoCaminhoVisualTest(unittest.TestCase):
    def _run(self, respostas):
        bloco = ({"type": "document"}, "pdf_vision")
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test"}), \
                mock.patch.object(E, "_vision_source_block", return_value=bloco), \
                mock.patch("anthropic.Anthropic") as Anthropic:
            create = Anthropic.return_value.messages.create
            create.side_effect = [_resp(t) for t in respostas]
            raw, src = E.extract_with_vision(Path("scan.pdf"))
        return E.build_records(Path("scan.pdf"), raw, src), create

    def test_json_malformado_e_relido(self):
        recs, create = self._run([JSON_QUEBRADO, JSON_OK])
        self.assertEqual(create.call_count, 2)
        self.assertEqual(recs[0]["amount"], 716.14)

    def test_json_valido_nao_gasta_segunda_chamada(self):
        _, create = self._run([JSON_OK])
        self.assertEqual(create.call_count, 1)

    def test_esgotadas_as_tentativas_vira_registro_de_falha(self):
        recs, create = self._run([JSON_QUEBRADO] * E.JSON_PARSE_ATTEMPTS)
        self.assertEqual(create.call_count, E.JSON_PARSE_ATTEMPTS)
        self.assertEqual(recs[0]["extraction_source"], "falha")


class LinhaQuebradaTest(unittest.TestCase):
    CAMPOS = "00190.00009 01476.665003 00081.086175 9"
    FINAL = "16540000071614"

    def test_ignora_cnpj_sem_mascara_no_meio(self):
        txt = f"{self.CAMPOS}\nCNPJ 12345678000190\n{self.FINAL}\n"
        self.assertEqual(_codigo(txt), BARCODE_44)

    def test_bloco_unico_segue_mesmo_sem_fechar_o_dv(self):
        txt = f"{self.CAMPOS}\nBANCO 001-9\n16540000716140\n"
        self.assertTrue(E.extract_linha_digitavel(txt).endswith("16540000716140"))

    # Blocos em que os dois criterios DIVERGEM: o CNPJ acima e rejeitado por ambos de uma vez.
    FECHA_DV_IMPLAUSIVEL = "10049999999999"
    PLAUSIVEL_SEM_DV = "16540000716140"

    def _criterios(self, bloco):
        bc = E.normalize_barcode_allow_misread(self.CAMPOS + bloco)
        return (not E.barcode_dv_refuted(bc), E.amount_from_barcode(bc) is not None)

    def _escolhido(self, primeiro, segundo):
        # O ruido antes do 1o bloco e o que leva ao padrao de linha QUEBRADA: com o bloco colado
        # nos campos, os padroes contiguos casam antes e a escolha nem e exercida.
        texto = f"{self.CAMPOS}\nBANCO 001-9\n{primeiro}\n{segundo}\n"
        return E.extract_linha_digitavel(texto)[-14:]

    def test_dv_vence_a_plausibilidade_e_a_posicao(self):
        # Sanidade (anti-vacuidade): cada bloco atende a exatamente um criterio.
        self.assertEqual(self._criterios(self.FECHA_DV_IMPLAUSIVEL), (True, False))
        self.assertEqual(self._criterios(self.PLAUSIVEL_SEM_DV), (False, True))
        self.assertEqual(self._escolhido(self.PLAUSIVEL_SEM_DV, self.FECHA_DV_IMPLAUSIVEL),
                         self.FECHA_DV_IMPLAUSIVEL)

    def test_plausibilidade_desempata_entre_blocos_que_fecham_o_dv(self):
        self.assertEqual(self._criterios(self.FINAL), (True, True))
        self.assertEqual(self._escolhido(self.FECHA_DV_IMPLAUSIVEL, self.FINAL), self.FINAL)

    def test_bloco_fora_da_janela_nao_entra(self):
        txt = f"{self.CAMPOS}\n{'x' * 90}\n{self.FINAL}\n"
        self.assertIsNone(E.extract_linha_digitavel(txt))


class FalhaDaLeituraDeTextoTest(unittest.TestCase):
    """`_extract_records` EXECUTADO: o Claude falha no texto e o PDF segue para o Vision."""

    # Cheio de "iscas" que a contingencia antiga gravaria: 001-9, CNPJ, data e total impressos.
    TEXTO = ("001-9\nCOMPROVANTE DE ENTREGA DA MERCADORIA\n"
             "Beneficiario ACME COMERCIO LTDA CNPJ 12.345.678/0001-90\n"
             f"VENCIMENTO 08/12/2026\nValor do Documento R$ 716,14\n{LINHA}\n")
    ERRO = json.JSONDecodeError("Expecting ',' delimiter", "x", 0)

    @staticmethod
    def _vision(**campos):
        dados = {"document_type": "boleto", "amount": 716.14, "due_date": "2026-12-01", **campos}
        return {"return_value": (json.dumps(dados), "pdf_vision")}

    def _patches(self, texto, vision, erro=None):
        return (mock.patch.object(E, "is_scanned_pdf", return_value=False),
                mock.patch.object(E, "extract_with_pdfplumber", return_value=(texto, "pdf_text")),
                mock.patch.object(E, "extract_fields_with_claude", side_effect=erro or self.ERRO),
                mock.patch.object(E, "_try_barcode_vision", return_value=None),
                mock.patch.object(E, "extract_with_vision", **vision))

    def _extrai(self, vision, texto=None, erro=None):
        a, b, c, d, e = self._patches(texto or self.TEXTO, vision, erro)
        with a, b, c, d, e as chamada:
            return E._extract_records(Path("boleto.pdf")), chamada

    def _assert_falha_sem_dado_deduzido(self, recs):
        self.assertEqual([r["extraction_source"] for r in recs], ["falha"])
        for campo in ("amount", "due_date", "supplier_name", "supplier_cnpj",
                      "invoice_number", "barcode"):
            self.assertIsNone(recs[0][campo], campo)
        self.assertIn("Leitura do texto pelo modelo falhou", recs[0]["processing_notes"])

    def test_vision_tambem_falhando_nao_deduz_nada_do_texto(self):
        recs, vision = self._extrai({"side_effect": ValueError("imagem ruim")})
        vision.assert_called_once()
        self._assert_falha_sem_dado_deduzido(recs)

    def test_vision_sem_valor_mantem_a_falha_com_o_motivo_original(self):
        recs, _ = self._extrai(self._vision(amount=None))
        self._assert_falha_sem_dado_deduzido(recs)

    def test_resposta_sem_documento_tambem_vai_ao_vision(self):
        a, b, _, d, e = self._patches(self.TEXTO, self._vision())
        with a, b, mock.patch.object(E, "extract_fields_with_claude", return_value=[]), d, e as v:
            recs = E._extract_records(Path("boleto.pdf"))
        v.assert_called_once()
        self.assertEqual(recs[0]["extraction_source"], "pdf_vision")

    def test_api_indisponivel_no_vision_adia_o_documento(self):
        recs, _ = self._extrai({"side_effect": E.ApiUnavailableError("sem credito")})
        self.assertEqual(recs[0]["extraction_source"], "erro_api")

    def test_vision_confirmado_pelo_valor_adota_o_codigo_do_texto(self):
        ruim = "00199165400000716140000001476665000008108610"   # DV refutado: e descartado
        self.assertTrue(E.barcode_dv_refuted(ruim))
        recs, _ = self._extrai(self._vision(barcode=ruim))
        rec = recs[0]
        self.assertEqual(rec["extraction_source"], "pdf_vision")
        self.assertEqual(rec["barcode"], BARCODE_44)
        self.assertEqual(rec["due_date"], "2026-12-08")
        self.assertNotIn(E.BARCODE_DISCARDED_NOTE_PREFIX, rec["processing_notes"] or "")
        self.assertNotIn("DIVERGE", rec["processing_notes"] or "")

    def test_codigo_adotado_define_o_vencimento_quando_o_vision_leu_outro(self):
        # Sem codigo na leitura do Vision: a data so pode mudar por causa da adocao.
        texto = self.TEXTO.replace("VENCIMENTO 08/12/2026\n", "")
        recs, _ = self._extrai(self._vision(barcode=None), texto=texto)
        self.assertEqual(recs[0]["due_date"], "2026-12-08")

    def test_data_impressa_no_texto_segue_vencendo_o_fator_do_codigo(self):
        texto = self.TEXTO.replace("08/12/2026", "18/12/2026")   # prorrogacao impressa
        recs, _ = self._extrai(self._vision(barcode=None), texto=texto)
        self.assertEqual(recs[0]["barcode"], BARCODE_44)
        self.assertEqual(recs[0]["due_date"], "2026-12-18")

    def test_fator_do_codigo_descartado_nao_sobrevive_como_data_lida(self):
        # Fator 1684 no codigo do Vision (DV refutado) empurrava a data para 07/01/2027 e a nota
        # dizia que aquela data fora "lida no documento".
        ruim = BARCODE_44[:5] + "1684" + BARCODE_44[9:]
        self.assertTrue(E.barcode_dv_refuted(ruim))
        texto = self.TEXTO.replace("VENCIMENTO", "VENCTO")   # sem data impressa reconhecida
        for lida in ("2026-12-08", None):
            with self.subTest(lida=lida):
                recs, _ = self._extrai(self._vision(barcode=ruim, due_date=lida), texto=texto)
                rec = recs[0]
                self.assertEqual(rec["barcode"], BARCODE_44)
                self.assertEqual(rec["due_date"], "2026-12-08")
                notas = rec["processing_notes"] or ""
                self.assertNotIn("2027-01-07", notas)
                self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, notas)
                self.assertIn("081226", rec["invoice_number"])   # sintetico refeito

    def test_sem_data_lida_nem_no_codigo_fica_presumida_e_marcada(self):
        # Codigo do texto a vista (fator 0): nao ha data a derivar depois de desfazer o fator ruim.
        rec = {"document_type": "boleto", "amount": 716.14, "due_date": "2027-01-07",
               "barcode": None, "invoice_number": None, "payment_method": "boleto",
               "processing_notes": " | ".join((
                   E.barcode_discarded_note("DV não confere na leitura visual"),
                   E.due_date_corrected_note(None, "2027-01-07")))}
        E._undo_discarded_barcode_due_date(rec)
        self.assertIsNone(rec["due_date"])
        E._settle_due_date_dependents(rec)
        self.assertIsNotNone(rec["due_date"])
        self.assertIn(E.DUE_DATE_ABSENT_NOTE, rec["processing_notes"])

    @staticmethod
    def _linha_vencendo_em(data):
        """Linha digitavel com DV geral valido, R$ 716,14 e o fator da data pedida."""
        fator = (data - date(2025, 2, 22)).days + 1000
        livre = BARCODE_44[19:]
        corpo = f"0019{fator:04d}0000071614{livre}"
        soma, peso = 0, 2
        for ch in reversed(corpo):
            soma += int(ch) * peso
            peso = 2 if peso == 9 else peso + 1
        dv = 11 - soma % 11
        dv = 1 if dv in (0, 10, 11) else dv
        return (f"{corpo[:4]}{livre[0]}.{livre[1:5]}0 {livre[5:10]}.{livre[10:15]}0 "
                f"{livre[15:20]}.{livre[20:25]}0 {dv} {fator:04d}0000071614")

    def test_data_presumida_nao_vence_o_fator_de_boleto_atrasado(self):
        # Data relativa a hoje: o defeito so aparece com o fator no PASSADO, dentro dos 60 dias.
        vencimento = date.today() - timedelta(days=10)
        linha = self._linha_vencendo_em(vencimento)
        texto = self.TEXTO.replace(LINHA, linha).replace("VENCIMENTO", "VENCTO")
        self.assertEqual(E.due_date_from_barcode(_codigo(texto)), vencimento.isoformat())
        self.assertFalse(E.barcode_dv_refuted(_codigo(texto)))                       # sanidade
        bom = _codigo(texto)
        ruim = bom[:-1] + str((int(bom[-1]) + 1) % 10)
        self.assertTrue(E.barcode_dv_refuted(ruim))
        for codigo_do_vision in (None, ruim):
            with self.subTest(codigo=codigo_do_vision):
                recs, _ = self._extrai(self._vision(barcode=codigo_do_vision, due_date=None),
                                       texto=texto)
                rec = recs[0]
                self.assertEqual(rec["barcode"], bom)
                self.assertEqual(rec["due_date"], vencimento.isoformat())
                self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, rec["processing_notes"] or "")
                self.assertNotIn("conforme lido no documento", rec["processing_notes"] or "")
                self.assertIn(vencimento.strftime("%d%m%y"), rec["invoice_number"])

    def test_boleto_a_vista_com_data_impressa_nao_fica_marcado_como_presumido(self):
        # Fator 0: o codigo nao da data; a impressa vale e a marca de "presumida" tem de sair.
        linha = self._linha_vencendo_em(date(2025, 2, 22) - timedelta(days=1000))
        self.assertTrue(linha.endswith("00000000071614"))                    # sanidade: fator 0
        texto = self.TEXTO.replace(LINHA, linha)
        recs, _ = self._extrai(self._vision(barcode=None, due_date=None), texto=texto)
        self.assertEqual(recs[0]["due_date"], "2026-12-08")
        self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, recs[0]["processing_notes"] or "")

    def test_limpar_a_data_presumida_tira_a_data_e_a_marca_juntas(self):
        # Data e marca sao um estado so: uma sem a outra descreve um registro que nao existe.
        rec = {"due_date": "2026-11-27", "processing_notes": f"outra | {E.DUE_DATE_ABSENT_NOTE}"}
        E._clear_presumed_due_date(rec)
        self.assertEqual((rec["due_date"], rec["processing_notes"]), (None, "outra"))
        lida = {"due_date": "2026-12-08", "processing_notes": "outra"}
        E._clear_presumed_due_date(lida)
        self.assertEqual(lida["due_date"], "2026-12-08")

    def test_arrecadacao_mantem_a_data_limite_apesar_da_marca_de_presumida(self):
        linha = "".join(c for c in LINHA_ARRECADACAO if c.isdigit())
        rec = {"amount": 51.0, "barcode": None, "document_type": "tributo",
               "due_date": "2026-09-17", "invoice_number": "x", "payment_method": "boleto",
               "processing_notes": E.DUE_DATE_ABSENT_NOTE}
        E._adopt_text_barcode(rec, f"TOTAL A RECOLHER 51,00\n{linha}\n")
        self.assertEqual((rec["barcode"], rec["due_date"]), (linha, "2026-09-17"))

    def test_codigo_adotado_define_pagamento_por_boleto(self):
        recs, _ = self._extrai(self._vision(document_type="outro", payment_method="pix"))
        self.assertEqual((recs[0]["document_type"], recs[0]["payment_method"]),
                         ("boleto", "boleto"))

    def test_arrecadacao_descartada_no_vision_e_relida(self):
        linha = "".join(c for c in LINHA_ARRECADACAO if c.isdigit())
        barras = E.arrecadacao_44(linha)
        embaralhado = barras[:3] + str((int(barras[3]) + 1) % 10) + barras[4:]   # DV geral errado
        self.assertTrue(E.arrecadacao_dv_refuted(embaralhado))                    # sanidade
        texto = "GUIA DE ARRECADACAO SEM LINHA NO TEXTO " * 4
        a, b, c, _, e = self._patches(texto, self._vision(
            amount=51.0, document_type="tributo", barcode=embaralhado))
        with a, b, c, mock.patch.object(E, "_try_barcode_vision", return_value=linha) as dedicada, e:
            recs = E._extract_records(Path("guia.pdf"))
        dedicada.assert_called_once()
        self.assertEqual(recs[0]["barcode"], linha)

    def test_valor_divergente_nao_adota_o_codigo_e_avisa(self):
        recs, _ = self._extrai(self._vision(amount=7161.4))
        rec = recs[0]
        self.assertIsNone(rec["barcode"])
        self.assertEqual(rec["amount"], 7161.4)
        self.assertEqual(rec["due_date"], "2026-12-01")
        self.assertIn("DIVERGE do código de barras impresso no texto (R$ 716.14)",
                      rec["processing_notes"])

    def test_codigo_do_texto_com_dv_refutado_nao_entra(self):
        texto = self.TEXTO.replace("16540000071614", "16540000716140")
        self.assertTrue(E.barcode_dv_refuted(_codigo(texto)))   # sanidade
        recs, _ = self._extrai(self._vision(amount=7161.4), texto=texto)
        self.assertIsNone(recs[0]["barcode"])
        self.assertNotIn("DIVERGE", recs[0]["processing_notes"] or "")

    def test_varios_pagaveis_lidos_pelo_vision_nao_herdam_o_codigo_do_texto(self):
        itens = [{"document_type": "boleto", "amount": 716.14},
                 {"document_type": "boleto", "amount": 716.14}]
        recs, _ = self._extrai({"return_value": (json.dumps(itens), "pdf_vision")})
        self.assertEqual([r["barcode"] for r in recs], [None, None])

    def test_arrecadacao_impressa_no_texto_e_adotada_quando_o_valor_confirma(self):
        linha = LINHA_ARRECADACAO
        texto = ("DOCUMENTO DE ARRECADACAO - DAR MODELO 1 - AUT\n"
                 "SERVICO DE REGISTRO DO COMERCIO - CAPITAL\n"
                 f"22 - DATA VENCTO. 17/09/2026\nTOTAL A RECOLHER 51,00\n{linha}\n")
        recs, _ = self._extrai(self._vision(amount=51.0, document_type="tributo"), texto=texto)
        self.assertEqual(recs[0]["barcode"], "".join(c for c in linha if c.isdigit()))

    def test_extracao_de_topo_sem_leitura_nenhuma_nao_gera_csv_e_registra_o_motivo(self):
        a, b, c, d, e = self._patches(self.TEXTO, {"side_effect": ValueError("imagem ruim")})
        with tempfile.TemporaryDirectory() as td, a, b, c, d, e:
            pdf = Path(td) / "boleto.pdf"
            pdf.write_bytes(b"%PDF-1.4")
            self.assertIsNone(E.extract_to_csv(pdf, Path(td) / "out"))
            logs = list((Path(td) / "out").glob("*_errors.log"))
            self.assertEqual(len(logs), 1)
            self.assertIn("Leitura do texto pelo modelo falhou", logs[0].read_text("utf-8"))

    def test_erro_inesperado_preserva_o_traceback_e_json_invalido_nao(self):
        for erro, com_traceback in ((KeyError("campo"), True), (self.ERRO, False)):
            with self.subTest(erro=type(erro).__name__):
                with self.assertLogs(E.log, "WARNING") as logs:
                    self._extrai({"side_effect": ValueError("x")}, erro=erro)
                alvo = [r for r in logs.records if "Leitura do texto pelo Claude" in r.getMessage()]
                self.assertEqual(len(alvo), 1)
                self.assertEqual(bool(alvo[0].exc_info), com_traceback)


class CorrecoesDoTextoNoRegistroDoVisionTest(unittest.TestCase):
    """`_extract_records` EXECUTADO: o registro passa a vir do Vision, as regras do texto ficam."""

    CREDOR = ("Beneficiario SECURITIZADORA XPTO SA CNPJ 11.222.333/0001-81\n"
              "Beneficiario Final INDUSTRIA CREDORA LTDA CNPJ 45.175.261/0001-80\n")
    GUIA = "".join(c for c in LINHA_ARRECADACAO if c.isdigit())

    def _extrai(self, texto, **vision):
        dados = {"document_type": "boleto", "amount": 716.14, "due_date": "2026-12-08",
                 "supplier_name": "SECURITIZADORA XPTO SA", "supplier_cnpj": "11222333000181",
                 **vision}
        with mock.patch.object(E, "is_scanned_pdf", return_value=False), \
                mock.patch.object(E, "extract_with_pdfplumber",
                                  return_value=(texto, "pdf_text")), \
                mock.patch.object(E, "extract_fields_with_claude",
                                  side_effect=json.JSONDecodeError("x", "x", 0)), \
                mock.patch.object(E, "_try_barcode_vision", return_value=None), \
                mock.patch.object(E, "extract_with_vision",
                                  return_value=(json.dumps(dados), "pdf_vision")):
            return E._extract_records(Path("b.pdf"))[0]

    def _boleto(self, data="18/12/2026"):
        return f"{self.CREDOR}VENCIMENTO {data}\nValor do Documento R$ 716,14\n{LINHA}\n"

    def _guia(self, extra=""):
        return ("DOCUMENTO DE ARRECADACAO ESTADUAL - GUIA\nDATA DE VENCIMENTO 09/11/2026\n"
                f"{extra}TOTAL A RECOLHER 51,00\n{LINHA_ARRECADACAO}\n")

    def _guia_vision(self, texto=None, **campos):
        dados = {"document_type": "tributo", "amount": 51.0, "due_date": "2026-11-09",
                 "payment_deadline": "2026-11-12", **campos}
        return self._extrai(texto or self._guia(), **dados)

    def _codigos_da_guia(self):
        barras = E.arrecadacao_44(self.GUIA)
        ruim = barras[:3] + str((int(barras[3]) + 1) % 10) + barras[4:]
        self.assertTrue(E.arrecadacao_dv_refuted(ruim))                  # sanidade
        return {"refutado": ruim, "ausente": None, "igual": self.GUIA}

    def test_beneficiario_final_vence_o_cedente(self):
        for codigo in (BARCODE_44, None):
            with self.subTest(codigo=codigo):
                rec = self._extrai(self._boleto(), barcode=codigo)
                self.assertEqual((rec["supplier_name"], rec["supplier_cnpj"]),
                                 ("INDUSTRIA CREDORA LTDA", "45175261000180"))

    def test_beneficiario_final_vale_mesmo_sem_codigo_no_texto(self):
        rec = self._extrai(f"{self.CREDOR}COBRANCA REFERENTE AO PEDIDO DE COMPRA\n")
        self.assertEqual(rec["supplier_cnpj"], "45175261000180")

    def test_data_impressa_vence_quando_o_vision_ja_leu_o_mesmo_codigo(self):
        rec = self._extrai(self._boleto(), barcode=BARCODE_44)
        self.assertEqual(rec["due_date"], "2026-12-18")
        self.assertIn("181226", rec["invoice_number"])                   # sintetico refeito

    def test_data_impressa_de_outro_codigo_nao_entra(self):
        outro = E.normalize_barcode_allow_misread(
            FalhaDaLeituraDeTextoTest._linha_vencendo_em(date(2027, 1, 7)))
        rec = self._extrai(self._boleto(), barcode=outro, due_date="2027-01-07")
        self.assertEqual((rec["barcode"], rec["due_date"]), (outro, "2027-01-07"))

    def test_valor_divergente_com_o_mesmo_codigo_nao_aplica_a_data(self):
        rec = self._extrai(self._boleto(), barcode=BARCODE_44, amount=999.0)
        self.assertEqual(rec["due_date"], "2026-12-08")

    def test_guia_mantem_a_data_limite_do_modelo(self):
        for caso, codigo in self._codigos_da_guia().items():
            with self.subTest(codigo=caso):
                rec = self._guia_vision(barcode=codigo)
                self.assertEqual((rec["barcode"], rec["due_date"]), (self.GUIA, "2026-11-12"))

    def test_guia_data_limite_do_texto_vence_a_do_modelo(self):
        texto = self._guia("Documento valido para pagamento 13/11/2026\n")
        for caso, codigo in self._codigos_da_guia().items():
            with self.subTest(codigo=caso):
                self.assertEqual(self._guia_vision(texto, barcode=codigo)["due_date"],
                                 "2026-11-13")

    def test_guia_sem_data_lida_usa_o_vencimento_impresso(self):
        rec = self._guia_vision(barcode=None, due_date=None, payment_deadline=None)
        self.assertEqual(rec["due_date"], "2026-11-09")
        self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, rec["processing_notes"] or "")

    def test_guia_sem_data_lida_prefere_a_data_limite_do_modelo(self):
        rec = self._guia_vision(barcode=None, due_date=None)
        self.assertEqual(rec["due_date"], "2026-11-12")

    def test_sem_vencimento_do_modelo_a_data_impressa_e_a_contraprova(self):
        rec = self._guia_vision(barcode=None, due_date=None, payment_deadline="2126-11-12")
        self.assertEqual(rec["due_date"], "2026-11-09")

    def test_sem_nenhuma_referencia_a_data_limite_do_modelo_nao_entra(self):
        texto = self._guia().replace("DATA DE VENCIMENTO 09/11/2026\n", "")
        for lida in (None, "N/A"):
            with self.subTest(lida=lida):
                rec = self._guia_vision(texto, barcode=None, due_date=lida,
                                        payment_deadline="2126-11-12")
                self.assertNotEqual(rec["due_date"], "2126-11-12")
                self.assertIn("sem vencimento lido para conferir", rec["processing_notes"])

    def test_vencimento_invalido_do_modelo_cede_a_referencia_impressa(self):
        rec = self._guia_vision(barcode=None, due_date="N/A", payment_deadline="2126-11-12")
        self.assertEqual(rec["due_date"], "2026-11-09")

    def test_data_limite_aceita_pelo_builder_sem_referencia_e_desfeita(self):
        for limite in ("2126-11-12", "2016-11-12"):
            with self.subTest(limite=limite):
                rec = self._guia_vision(barcode=self.GUIA, due_date=None, payment_deadline=limite)
                self.assertEqual(rec["due_date"], "2026-11-09")
                self.assertIn("DESCARTADA", rec["processing_notes"])

    def test_vencimento_do_modelo_e_a_referencia_antes_do_impresso(self):
        # Contra o impresso (09/11) o prazo seria recusado; contra o lido pelo modelo, aceito.
        rec = self._guia_vision(barcode=None, due_date="2027-06-01",
                                payment_deadline="2027-06-05")
        self.assertEqual(rec["due_date"], "2027-06-05")

    def test_concessionaria_usa_o_vencimento_impresso(self):
        # Segmento 3 (energia): "Vencimento" e o prazo da conta.
        corpo = "836" + "00000005100" + "1" * 29
        soma, peso = 0, 2
        sem_dv = corpo[:3] + corpo[3:43]
        for ch in reversed(sem_dv):
            prod = int(ch) * peso
            soma += prod if prod < 10 else prod - 9
            peso = 1 if peso == 2 else 2
        codigo = corpo[:3] + str((10 - soma % 10) % 10) + corpo[3:43]
        linha = "".join(codigo[i:i + 11] + "0" for i in range(0, 44, 11))
        self.assertEqual(E.amount_from_arrecadacao(linha), 51.0)           # sanidade
        texto = f"CONTA DE ENERGIA ELETRICA\nVENCIMENTO 20/12/2026\n{linha}\n"
        for lido in (None, linha):
            with self.subTest(codigo=lido is not None):
                rec = self._extrai(texto, document_type="fatura", amount=51.0, barcode=lido,
                                   due_date="2026-11-01")
                self.assertEqual(rec["due_date"], "2026-12-20")

    def test_tipo_nao_tributario_com_codigo_de_guia_mantem_a_data_limite(self):
        self.assertEqual(self._guia_vision(barcode=None, document_type="fatura")["due_date"],
                         "2026-11-12")

    def test_codigo_de_guia_com_tipo_generico_nao_troca_a_data_pelo_rotulo(self):
        rec = self._guia_vision(barcode=None, document_type="fatura", due_date="2026-11-20",
                                payment_deadline=None)
        self.assertEqual(rec["due_date"], "2026-11-20")

    def test_troca_da_data_lida_pela_impressa_nunca_e_silenciosa(self):
        rec = self._extrai(self._boleto(), barcode=BARCODE_44)
        self.assertIn("Vencimento gravado 2026-12-18 pelo texto impresso, no lugar da leitura "
                      "visual (2026-12-08)", rec["processing_notes"])

    def test_guia_sem_data_lida_avisa_que_a_data_veio_do_texto(self):
        for lida in (None, "N/A"):
            with self.subTest(lida=lida):
                rec = self._guia_vision(barcode=None, due_date=lida, payment_deadline=None)
                self.assertEqual(rec["due_date"], "2026-11-09")
                self.assertIn("leitura visual (sem data)", rec["processing_notes"])

    def test_sem_troca_nao_ha_aviso(self):
        rec = self._extrai(self._boleto("08/12/2026"), barcode=BARCODE_44)
        self.assertNotIn("pelo texto impresso", rec["processing_notes"] or "")

    def test_data_limite_que_prevalece_nao_deixa_aviso_do_texto(self):
        rec = self._guia_vision(barcode=None, due_date=None)
        self.assertEqual(rec["due_date"], "2026-11-12")
        self.assertNotIn("pelo texto impresso", rec["processing_notes"] or "")

    def test_duas_datas_sob_vencimento_nao_sobrepoem_o_vision(self):
        texto = "PROXIMO VENCIMENTO 07/01/2027\n" + self._boleto("08/12/2026")
        rec = self._extrai(texto, barcode=BARCODE_44)
        self.assertEqual(rec["due_date"], "2026-12-08")
        self.assertIn("não aplicado", rec["processing_notes"])

    def test_data_anterior_ao_fator_confirmado_nao_sobrepoe(self):
        rec = self._extrai(self._boleto("20/11/2026"), barcode=BARCODE_44)
        self.assertEqual(rec["due_date"], "2026-12-08")

    def test_campo_beneficiario_final_vazio_nao_toma_o_pagador(self):
        texto = ("Sacador / Beneficiario Final\n"
                 "Pagador EMPRESA PAGADORA LTDA CNPJ 47.273.047/0001-20\n"
                 f"VENCIMENTO 08/12/2026\n{LINHA}\n")
        rec = self._extrai(texto, barcode=BARCODE_44)
        self.assertEqual(rec["supplier_cnpj"], "11222333000181")

    def test_varios_registros_do_vision_nao_herdam_o_beneficiario_final(self):
        itens = [{"document_type": "boleto", "amount": 716.14,
                  "supplier_cnpj": "11222333000181"}] * 2
        with mock.patch.object(E, "is_scanned_pdf", return_value=False), \
                mock.patch.object(E, "extract_with_pdfplumber",
                                  return_value=(self._boleto(), "pdf_text")), \
                mock.patch.object(E, "extract_fields_with_claude",
                                  side_effect=json.JSONDecodeError("x", "x", 0)), \
                mock.patch.object(E, "_try_barcode_vision", return_value=None), \
                mock.patch.object(E, "extract_with_vision",
                                  return_value=(json.dumps(itens), "pdf_vision")):
            recs = E._extract_records(Path("b.pdf"))
        self.assertEqual([r["supplier_cnpj"] for r in recs], ["11222333000181"] * 2)

    def test_data_limite_implausivel_e_recusada_com_uma_nota_so(self):
        for caso, codigo in self._codigos_da_guia().items():
            with self.subTest(codigo=caso):
                rec = self._guia_vision(barcode=codigo, payment_deadline="2126-11-12")
                self.assertEqual(rec["due_date"], "2026-11-09")
                self.assertEqual(rec["processing_notes"].count("Data-limite da guia DESCARTADA"),
                                 1)

    def test_tributo_com_codigo_bancario_nao_troca_a_data_lida_pelo_rotulo(self):
        rec = self._extrai(self._boleto("01/12/2026"), barcode=BARCODE_44,
                           document_type="tributo")
        self.assertEqual(rec["due_date"], "2026-12-08")


class DocxNaoTrocaOTextoPelaImagemTest(unittest.TestCase):
    """🔴 A figura de um Word pode ser OUTRO documento: com pagavel no texto, ela nao e lida."""

    TEXTO = f"BOLETO\n{LINHA}\n"

    def _run(self, **claude):
        with mock.patch.object(E, "docx_text", return_value=self.TEXTO), \
                mock.patch.object(E, "extract_fields_with_claude", **claude), \
                mock.patch.object(E, "docx_largest_image") as imagem, \
                mock.patch.object(E, "extract_with_vision") as vision:
            recs = E._extract_docx(Path("b.docx"))
        imagem.assert_not_called()
        vision.assert_not_called()
        return recs

    def test_leitura_falha_e_final(self):
        recs = self._run(side_effect=json.JSONDecodeError("x", "x", 0))
        self.assertEqual([r["extraction_source"] for r in recs], ["falha"])

    def test_sem_valor_no_texto_segue_visivel_como_texto(self):
        texto = LINHA.replace("16540000071614", "16540000000000")   # codigo sem valor
        with mock.patch.object(self.__class__, "TEXTO", f"BOLETO\n{texto}\n"):
            recs = self._run(return_value={"document_type": "boleto"})
        self.assertEqual(recs[0]["extraction_source"], "docx_text")
        self.assertIsNone(recs[0]["amount"])


class GuiaPropriaDoVisionTest(unittest.TestCase):
    """Duas guias DIFERENTES de mesmo valor: a lida pelo Vision, em 44 ou 48, e preservada."""

    GUIA_A = "856000000010500000010000000000000000000000000010"   # impressa no texto
    GUIA_B_44 = "85650000001500000010000000000000000000000008"

    def test_outra_guia_valida_nao_e_substituida(self):
        self.assertFalse(E.arrecadacao_dv_refuted(self.GUIA_B_44))              # sanidade
        self.assertEqual(E.amount_from_arrecadacao(self.GUIA_B_44), 150.0)
        self.assertEqual(E.amount_from_arrecadacao(self.GUIA_A), 150.0)
        rec = {"amount": 150.0, "barcode": self.GUIA_B_44, "due_date": "2026-12-08",
               "document_type": "tributo", "processing_notes": None}
        E._adopt_text_barcode(rec, f"GUIA\n{self.GUIA_A}\n")
        self.assertEqual(rec["barcode"], self.GUIA_B_44)
        self.assertIn("difere do impresso no texto", rec["processing_notes"])

    def test_sem_codigo_proprio_a_guia_do_texto_e_adotada(self):
        # Anti-vacuidade: o texto acima E adotavel quando o Vision nao trouxe codigo.
        rec = {"amount": 150.0, "barcode": None, "due_date": "2026-12-08",
               "document_type": "tributo", "processing_notes": None}
        E._adopt_text_barcode(rec, f"GUIA\n{self.GUIA_A}\n")
        self.assertEqual(rec["barcode"], self.GUIA_A)


class DataPresumidaNoTextoBemSucedidoTest(unittest.TestCase):
    """O modelo le o texto mas nao devolve data nem codigo; a linha e recuperada depois."""

    def _recs(self, linha, **campos):
        texto = f"BOLETO DE COBRANCA\nVENCTO ver codigo\n{linha}\n"
        dados = {"document_type": "boleto", "amount": 716.14, **campos}
        with mock.patch.object(E, "extract_fields_with_claude", return_value=dados), \
                mock.patch.object(E, "_try_barcode_vision", return_value=None):
            return E._build_records_text(Path("b.pdf"), texto, "pdf_text")[0]

    def test_o_fator_de_boleto_atrasado_vence_a_data_presumida(self):
        vencimento = date.today() - timedelta(days=10)
        linha = FalhaDaLeituraDeTextoTest._linha_vencendo_em(vencimento)
        rec = self._recs(linha)
        self.assertEqual(rec["due_date"], vencimento.isoformat())
        self.assertNotIn(E.DUE_DATE_ABSENT_NOTE, rec["processing_notes"] or "")
        self.assertNotIn("conforme lido no documento", rec["processing_notes"] or "")
        self.assertIn(vencimento.strftime("%d%m%y"), rec["invoice_number"])

    def test_codigo_sem_data_utilizavel_mantem_a_presumida_marcada(self):
        # Valor do codigo diferente do lido: o fator nao e confiavel.
        linha = FalhaDaLeituraDeTextoTest._linha_vencendo_em(date.today() - timedelta(days=10))
        rec = self._recs(linha, amount=999.0)
        self.assertEqual(rec["due_date"], date.today().isoformat())
        self.assertEqual((rec["processing_notes"] or "").count(E.DUE_DATE_ABSENT_NOTE), 1)

    def test_sem_data_presumida_o_numero_sintetico_do_builder_nao_e_refeito(self):
        linha = FalhaDaLeituraDeTextoTest._linha_vencendo_em(date(2026, 12, 8))
        with mock.patch.object(E, "_settle_due_date_dependents") as refaz:
            self._recs(linha, due_date="2026-12-08")
        refaz.assert_not_called()

    def test_data_lida_pelo_modelo_nao_e_apagada(self):
        linha = FalhaDaLeituraDeTextoTest._linha_vencendo_em(date(2026, 12, 8))
        self.assertEqual(self._recs(linha, due_date="2026-12-18")["due_date"], "2026-12-18")


class CodigoProprioDoVisionTest(unittest.TestCase):
    def test_outro_codigo_valido_de_mesmo_valor_nao_e_substituido(self):
        outro = E.normalize_barcode_allow_misread(
            FalhaDaLeituraDeTextoTest._linha_vencendo_em(date(2027, 1, 7)))
        rec = {"amount": 716.14, "barcode": outro, "due_date": "2027-01-07",
               "document_type": "boleto", "processing_notes": None}
        self.assertFalse(E.barcode_dv_refuted(outro))                      # sanidade
        E._adopt_text_barcode(rec, f"BOLETO\n{LINHA}\n")
        self.assertEqual((rec["barcode"], rec["due_date"]), (outro, "2027-01-07"))
        self.assertIn("difere do impresso no texto", rec["processing_notes"])


class CercaMarkdownTest(unittest.TestCase):
    def test_remove_cercas_como_antes(self):
        for bruto in ('```json\n{"a": 1}\n```', '```\n{"a": 1}```', '  {"a": 1}  ',
                      '{"a": 1}\n\n```', '```json{"a": 1}   ```  '):
            self.assertEqual(E._strip_json_fences(bruto), '{"a": 1}', repr(bruto))

    def test_resposta_com_longa_sequencia_de_espacos_nao_degrada(self):
        inicio = time.perf_counter()
        E._strip_json_fences('{"a": "' + " " * 40000 + 'x"}')
        self.assertLess(time.perf_counter() - inicio, 1.0)


class NaoHaContingenciaPorRegexTest(unittest.TestCase):
    def test_nenhum_extrator_por_regex_de_valor_data_ou_fornecedor(self):
        # Reintroduzir qualquer um destes devolve dado deduzido do texto ao caminho de falha.
        for nome in ("build_record_regex", "extract_amount", "extract_date", "extract_cnpj",
                     "extract_supplier_name", "extract_invoice_number", "classify_document"):
            self.assertFalse(hasattr(E, nome), nome)


if __name__ == "__main__":
    unittest.main()

"""Download do Storage (ausente x erro) e a linha de arrecadacao escondida por numero longo."""
import io
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT / "skills" / "pdf-contas-pagar" / "scripts"))

import error_log_guard as G  # noqa: E402
import extract_pdf as E  # noqa: E402
import febraban as F  # noqa: E402
import supabase_rest as SR  # noqa: E402

# Linha digitavel impressa no PDF real da conta 1101.
LINHA = "85800000000-3 51000123202-8 60917454603-5 38037423190-4"
DIGITOS = "".join(c for c in LINHA if c.isdigit())
# Resposta medida no Storage real em 2026-11-28 para uma chave inexistente.
AUSENTE = b'{"statusCode":"404","error":"not_found","message":"Object not found"}'


def _http(codigo, corpo):
    return urllib.error.HTTPError("https://x.invalid", codigo, "x", {}, io.BytesIO(corpo))


class StorageDownloadTest(unittest.TestCase):
    def _baixa(self, efeito):
        with patch.object(SR.urllib.request, "urlopen", side_effect=efeito):
            return SR.storage_download("https://x.invalid", {}, "b", "a b.pdf")

    def test_objeto_existente(self):
        self.assertEqual(self._baixa([io.BytesIO(b"abc")])[:2], ("ok", b"abc"))

    def test_objeto_inexistente_e_ausente(self):
        for erro in (_http(400, AUSENTE), _http(404, b'{"code":"NoSuchKey"}')):
            with self.subTest(codigo=erro.code):
                self.assertEqual(self._baixa(erro)[0], "ausente")

    def test_bucket_ou_rota_errados_nao_sao_ausencia(self):
        bucket = b'{"statusCode":"404","error":"Bucket not found","message":"Bucket not found"}'
        for erro in (_http(400, bucket), _http(404, b""), _http(404, b'{"error":"not_found"}')):
            with self.subTest(codigo=erro.code):
                self.assertEqual(self._baixa(erro)[0], "erro")

    def test_o_resto_e_erro_e_nunca_ausente(self):
        for efeito in (_http(500, b"x"), _http(400, b'{"error":"Duplicate"}'), OSError("rede")):
            with self.subTest(efeito=str(efeito)):
                estado, dados, detalhe = self._baixa(efeito)
                self.assertEqual((estado, dados), ("erro", None))
                self.assertTrue(detalhe)

    def test_a_guarda_usa_o_bucket_configurado(self):
        class _Ctrl:
            base, headers = "https://x.invalid", {}

        with patch.dict("os.environ", {"SUPABASE_STORAGE_BUCKET": "outro"}), \
                patch.object(G, "storage_download",
                             return_value=("ausente", None, "")) as baixa:
            self.assertEqual(G.stored_state(_Ctrl(), "a.pdf"), ("ausente", None))
        self.assertEqual(baixa.call_args.args[2], "outro")


class ArrecadacaoAposNumeroLongoTest(unittest.TestCase):
    def test_sanidade_a_linha_real_confere_nos_cinco_dvs(self):
        self.assertTrue(F.arrecadacao_line_is_consistent(DIGITOS))

    def test_um_digito_trocado_em_qualquer_bloco_reprova(self):
        for posicao in (5, 17, 29, 41):
            with self.subTest(posicao=posicao):
                self.assertFalse(F.arrecadacao_line_is_consistent(self._trocado(posicao)))

    def test_dv_de_bloco_errado_reprova_mesmo_com_o_dv_geral_certo(self):
        for posicao in (11, 23, 35, 47):                       # o DV de cada bloco
            linha = self._trocado(posicao)
            with self.subTest(posicao=posicao):
                self.assertFalse(F.arrecadacao_dv_refuted(linha))          # sanidade
                self.assertFalse(F.arrecadacao_line_is_consistent(linha))

    @staticmethod
    def _trocado(posicao):
        return (DIGITOS[:posicao] + str((int(DIGITOS[posicao]) + 1) % 10)
                + DIGITOS[posicao + 1:])

    def test_numero_longo_antes_nao_esconde_a_linha(self):
        for ruido in ("123456789012", "12345678901234567890", "000000000001 234567890123"):
            texto = f"PROTOCOLO {ruido} {LINHA} FIM"
            with self.subTest(ruido=ruido):
                self.assertEqual(E._text_arrecadacao_barcode(texto), DIGITOS)

    def test_tabela_numerica_nao_vira_pagavel(self):
        bloco = "81234567890-1"
        tabela = f"999999999999 {bloco} {bloco} {bloco} {bloco}"
        # Sanidade: a 2a passada ACHA um candidato de 48 comecando por 8; so os DVs o barram.
        candidatos = ["".join(c for c in m.group(1) if c.isdigit())
                      for m in E._ARRECADACAO_OVERLAP_RE.finditer(tabela)]
        self.assertTrue(any(F.is_boleto_barcode(c) for c in candidatos), candidatos)
        self.assertIsNone(E._text_arrecadacao_barcode(tabela))

    def test_numero_colado_sem_separador_continua_fora(self):
        self.assertIsNone(E._text_arrecadacao_barcode("1234" + DIGITOS + "99"))


if __name__ == "__main__":
    unittest.main()

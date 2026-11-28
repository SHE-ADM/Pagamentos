"""
Conferência pós-reprocessamento de `scripts/reprocess_message.py`.

🔴 O QUE ELA COBRE — o sufixo do `gmail_message_id` (#1, #2, ...) é POSICIONAL e
`register_financial` faz UPSERT por essa chave. Reprocessar um e-mail cuja leitura anterior
gravou MENOS contas que anexos desloca as posições: o mesmo id passa a descrever OUTRO
documento, e o que está preso ao ID — curadoria e anexo já vinculado — viaja junto. Medido em
22/09/2026 na recuperação das 6 parcelas da NF 1724: 5 contas com o anexo do documento anterior
(reconciliadas pela migration 144).

A conferência é read-only e só RELATA; o teste prova que ela relata de fato — um verificador
que nunca vê a divergência que existe para ver é decoração.
"""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT / "skills" / "email-reader" / "scripts"))

import reprocess_message as RM  # noqa: E402

MID = "<abc_123$x@otimotex.com.br>"   # com '_' de propósito: é curinga no LIKE


class _Ctrl:
    base = "https://exemplo.supabase.co"
    headers = {}


def _conta(id_, inv, arquivo, anexos, mid=MID, sufixo=""):
    return {"id": id_, "invoice_number": inv, "source_file": arquivo,
            "gmail_message_id": mid + sufixo,
            "financial_account_attachment": [{"storage_key": k, "deleted_at": d}
                                             for k, d in anexos]}


def _resposta(contas):
    """Contexto que faz `urlopen` devolver estas contas (a função usa urllib direto)."""
    payload = json.dumps(contas).encode()

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    return patch.object(RM.urllib.request, "urlopen", lambda *a, **k: _Resp(payload))


class ConferenciaPosReprocessoTest(unittest.TestCase):

    def test_tudo_certo_nao_relata(self):
        contas = [_conta(1, "NF1-10", "b1.pdf", [("b1.pdf", None)]),
                  _conta(2, "NF2-10", "b2.pdf", [("b2.pdf", None)], sufixo="#1")]
        with _resposta(contas):
            self.assertEqual(RM._conferir_contas(_Ctrl(), MID), 0)

    def test_anexo_EXTRA_nao_e_divergencia(self):
        # 🔴 Anti-regressão medida: acumular anexo é comportamento CORRETO — a dedup entre
        # e-mails vincula a 2ª via à conta existente (invariante do CLAUDE.md) e o reprocesso
        # regrava o PDF com sufixo _N. Tratar o extra como divergência acusava 26 dos 867
        # e-mails do acervo (40 contas), todas falsas.
        contas = [_conta(1, "NF1-10", "b1.pdf", [("b1.pdf", None), ("b1_2.pdf", None)])]
        with _resposta(contas):
            self.assertEqual(RM._conferir_contas(_Ctrl(), MID), 0)

    def test_conta_sem_o_proprio_anexo_e_relatada(self):
        # O caso real do incidente da NF 1724: a conta ficou só com o anexo do documento que o
        # id descrevia ANTES do reprocessamento.
        contas = [_conta(1, "NF1-10", "b1.pdf", [("b6.pdf", None)])]
        with _resposta(contas):
            self.assertEqual(RM._conferir_contas(_Ctrl(), MID), 1)

    def test_conta_sem_source_file_nao_e_relatada(self):
        # Conta vinda do CORPO do e-mail: não há "próprio anexo" a conferir, e comparar contra
        # None fazia QUALQUER anexo vivo (upload manual, 2ª via por dedup) virar divergência.
        contas = [_conta(1, "NF1-10", None, [("manual/1/comprovante.pdf", None)])]
        with _resposta(contas):
            self.assertEqual(RM._conferir_contas(_Ctrl(), MID), 0)

    def test_anexo_removido_nao_conta_como_alheio(self):
        # Soft delete (padrão da 079): o vínculo apagado não é divergência.
        contas = [_conta(1, "NF1-10", "b1.pdf",
                         [("b6.pdf", "2026-09-22T20:00:00+00:00"), ("b1.pdf", None)])]
        with _resposta(contas):
            self.assertEqual(RM._conferir_contas(_Ctrl(), MID), 0)

    def test_conta_de_outro_email_nao_entra(self):
        # O '_' do Message-ID é curinga no LIKE e a consulta traz vizinhos: o corte exato é
        # feito no cliente. Sem ele, a conta abaixo (outro e-mail) viraria divergência falsa.
        contas = [_conta(1, "NF1-10", "b1.pdf", [("b1.pdf", None)]),
                  _conta(9, "XX-1", "outro.pdf", [("zzz.pdf", None)],
                         mid="<abcX123$x@otimotex.com.br>")]
        with _resposta(contas):
            self.assertEqual(RM._conferir_contas(_Ctrl(), MID), 0)

    def test_falha_de_consulta_nao_derruba(self):
        # Best-effort: o reprocessamento já terminou; a conferência não pode falhar por cima.
        def _boom(*a, **k):
            raise OSError("rede fora")

        with patch.object(RM.urllib.request, "urlopen", _boom):
            self.assertEqual(RM._conferir_contas(_Ctrl(), MID), 0)


class GuardaDeLimpezaTest(unittest.TestCase):
    def test_restaura_a_limpeza_mesmo_com_excecao(self):
        ctrl = _Ctrl()
        original = ctrl.delete_errors = MagicMock()
        with self.assertRaises(RuntimeError):
            with RM.holding_error_cleanup(ctrl):
                raise RuntimeError("boom")
        self.assertIs(ctrl.delete_errors, original)


class ErrosDoReprocessoTest(unittest.TestCase):
    """`main()` EXECUTADO: só sai o erro antigo que a execução resolveu."""

    CORPO = {"id": 11, "source_file": None, "error_type": "falha_processamento"}
    ARQUIVO = {"id": 12, "source_file": "a.pdf", "error_type": "extracao_falhou"}
    API = {"id": 13, "source_file": "a.pdf", "error_type": RM.R.API_ERROR_TYPE}

    def _run(self, status, antigos=None, listagem_falha=False, erro_nao_gravado=False,
             registrados="a.pdf", lidos="a.pdf", disco=None, controle_falha=False,
             storage=None, chamadas=None):
        antigos = [self.CORPO, self.ARQUIVO, self.API] if antigos is None else antigos
        chamadas = [] if chamadas is None else chamadas
        storage = {"a.pdf": b"%PDF a"} if storage is None else storage
        disco = {"a.pdf": b"%PDF a"} if disco is None else disco

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout=None):
            metodo, url = req.get_method(), req.full_url
            chamadas.append((metodo, url))
            if "/storage/v1/object/attachments/" in url:
                nome = url.rsplit("/", 1)[1]
                if nome not in storage:
                    raise OSError("objeto ausente")
                return _Resp(storage[nome])
            if metodo == "GET" and "email_processing_errors" in url:
                if listagem_falha:
                    raise OSError("rede")
                return _Resp(json.dumps(antigos).encode())
            if metodo == "GET" and "email_control?select=attachment_names" in url:
                if controle_falha:
                    raise OSError("rede")
                linhas = [{"attachment_names": registrados}] if registrados is not None else []
                return _Resp(json.dumps(linhas).encode())
            return _Resp(b"[]")

        ctrl = _Ctrl()
        ctrl._available = True
        mail = MagicMock()
        mail.uid.return_value = ("OK", [b"7"])
        ctrl.register_error = lambda *a, **k: not erro_nao_gravado
        limpeza = ctrl.delete_errors = MagicMock()

        def processa(*args, **kwargs):
            chamadas.append(("PROCESS", ""))   # marca QUANDO o e-mail e reprocessado
            kwargs["ctrl"].register_error({}, "extracao_falhou", "x")
            # O leitor real limpa o marcador de API ao concluir.
            kwargs["ctrl"].delete_errors(MID, RM.R.API_ERROR_TYPE)
            return {"status": status, "attachment_names": lidos}

        with tempfile.TemporaryDirectory() as td:
            for nome, conteudo in disco.items():
                (Path(td) / nome).write_bytes(conteudo)
            with (
                patch.object(RM.R, "SupabaseControl", return_value=ctrl),
                patch.object(RM.R, "_connect_imap", return_value=mail),
                patch.object(RM.R, "process_message", side_effect=processa) as proc,
                patch.object(RM.R, "PDF_INBOX", Path(td)),
                patch.object(RM.urllib.request, "urlopen", urlopen),
                patch.object(sys, "argv", ["x", "--message-id", MID]),
            ):
                RM.main()
        proc.assert_called_once()
        limpeza.assert_not_called()                      # suspensa: quem decide e o script
        self.assertIs(ctrl.delete_errors, limpeza)       # e restaurada depois
        deletes = [url for metodo, url in chamadas if metodo == "DELETE"]
        self.assertLessEqual(len(deletes), 1)
        if deletes:
            self.assertNotIn("gmail_message_id", deletes[0])
        apagados = ([int(i) for i in deletes[0].split("id=in.(")[1].rstrip(")").split(",")]
                    if deletes else [])
        return apagados, chamadas

    def test_email_resolvido_com_tudo_relido_apaga_os_antigos(self):
        for status in ("extraído", "recebido", "duplicidade", "ignorado"):
            with self.subTest(status=status):
                self.assertEqual(self._run(status)[0], [11, 12, 13])

    def test_lista_os_erros_antes_de_reprocessar(self):
        # Depois do reprocessamento a listagem traria o erro que a propria execucao gravou.
        _, chamadas = self._run("extraído")
        passos = ["LISTA" if m == "GET" and "email_processing_errors" in u else m
                  for m, u in chamadas]
        self.assertLess(passos.index("LISTA"), passos.index("PROCESS"))

    def test_pendente_apaga_so_o_erro_do_arquivo_relido(self):
        self.assertEqual(self._run("pendente")[0], [12])

    def test_anexo_nao_baixado_preserva_o_dele_e_os_do_email(self):
        # Download de link que falhou: o corpo respondeu, mas o documento nao foi relido.
        self.assertEqual(self._run("recebido", lidos=None)[0], [])
        outro = {"id": 14, "source_file": "link.pdf", "error_type": "extracao_falhou"}
        self.assertEqual(self._run("extraído", antigos=[self.CORPO, self.ARQUIVO, outro],
                                   registrados="a.pdf | link.pdf")[0], [12])

    def test_anexo_so_registrado_e_nao_relido_preserva_os_do_email(self):
        self.assertEqual(self._run("extraído", registrados="a.pdf | b.pdf")[0], [12])

    def test_nome_com_sufixo_e_o_mesmo_conteudo_conta_como_relido(self):
        disco = {"a_1.pdf": b"%PDF a"}
        self.assertEqual(self._run("extraído", lidos="a_1.pdf", disco=disco)[0], [11, 12, 13])

    def test_mesmo_nome_com_outro_documento_nao_conta(self):
        # O link 1 falhou e o link 2 foi salvo com o nome que era do 1.
        self.assertEqual(self._run("extraído", disco={"a.pdf": b"%PDF outro"})[0], [])

    def test_sem_copia_no_storage_nao_conta_como_relido(self):
        self.assertEqual(self._run("extraído", storage={})[0], [])

    def test_sem_storage_e_sem_arquivo_novo_nada_casa(self):
        self.assertEqual(self._run("extraído", storage={}, disco={})[0], [])

    def test_copia_do_storage_e_lida_antes_de_reprocessar(self):
        # O retrato tem de ser o da leitura anterior, nao o que a execucao atual publicar.
        _, chamadas = self._run("extraído")
        passos = ["STORAGE" if "/storage/" in u else m for m, u in chamadas]
        self.assertLess(passos.index("STORAGE"), passos.index("PROCESS"))

    def test_dois_anexos_relidos(self):
        conteudo = {"a.pdf": b"%PDF a", "b.pdf": b"%PDF b"}
        self.assertEqual(self._run("extraído", registrados="a.pdf | b.pdf",
                                   lidos="a.pdf | b.pdf", disco=conteudo,
                                   storage=conteudo)[0], [11, 12, 13])

    def test_email_sem_registro_anterior_usa_os_arquivos_dos_erros(self):
        self.assertEqual(self._run("extraído", registrados=None)[0], [11, 12, 13])

    def test_falha_ao_ler_os_anexos_anteriores_preserva_os_do_email(self):
        self.assertEqual(self._run("extraído", controle_falha=True)[0], [12])

    def test_email_sem_anexo_resolvido_pelo_corpo(self):
        self.assertEqual(self._run("recebido", antigos=[self.CORPO], registrados=None,
                                   lidos=None)[0], [11])

    def test_sem_erro_antigo_nada_e_apagado(self):
        self.assertEqual(self._run("pendente", antigos=[])[0], [])

    def test_listagem_que_falha_nao_apaga_nada(self):
        self.assertEqual(self._run("extraído", listagem_falha=True)[0], [])

    def test_erro_novo_nao_gravado_preserva_os_antigos(self):
        self.assertEqual(self._run("extraído", erro_nao_gravado=True)[0], [])

    def test_falha_preserva_tudo(self):
        self.assertEqual(self._run("falha")[0], [])

    def test_sem_status_nao_altera_o_email_nem_apaga_erro_e_sai_com_1(self):
        # Excecao dentro do process_message: gravar status nulo violaria a coluna.
        chamadas: list = []
        with self.assertRaises(SystemExit) as saida:
            self._run(None, chamadas=chamadas)
        self.assertEqual(saida.exception.code, 1)
        metodos = [m for m, _ in chamadas]
        self.assertNotIn("PATCH", metodos)
        self.assertNotIn("DELETE", metodos)
        self.assertTrue(any("financial_account_control" in u for _, u in chamadas),
                        "a conferencia das contas tem de rodar mesmo assim")


if __name__ == "__main__":
    unittest.main()

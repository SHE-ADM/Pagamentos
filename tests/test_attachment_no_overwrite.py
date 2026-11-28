"""O anexo NUNCA sobrescreve um objeto do bucket (2026-11-28).

O nome do arquivo vem do remetente, assunto, data e do que ja ha no disco LOCAL. Numa maquina
sem o cache (a base e compartilhada dev+prod) dois documentos diferentes ganham o mesmo nome, e
o `x-upsert` fazia a conta antiga passar a exibir o anexo do outro.
"""
import hashlib
import http.client
import io
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "email-reader" / "scripts"))

import read_emails as R  # noqa: E402

ANTIGO = b"%PDF documento antigo"
NOVO = b"%PDF documento novo"


def _com_hash(nome, dados):
    stem, ext = nome.rsplit(".", 1)
    return f"{stem}_{hashlib.sha256(dados).hexdigest()[:12]}.{ext}"


class _Bucket:
    """Storage em memoria: sem `x-upsert: true`, envio para chave existente e recusado."""

    def __init__(self, objetos=None, falha_post=(), falha_get=()):
        self.objetos = dict(objetos or {})
        self.falha_post, self.falha_get = set(falha_post), set(falha_get)
        self.upserts, self.urls = [], []

    def urlopen(self, req, timeout=None):
        self.urls.append(req.full_url)
        nome = urllib.parse.unquote(req.full_url.rsplit("/", 1)[1])
        if req.get_method() == "POST":
            self.upserts.append(req.headers.get("X-upsert"))
            if nome in self.falha_post:
                raise OSError("rede")
            if nome in self.objetos and req.headers.get("X-upsert") != "true":
                raise urllib.error.HTTPError(req.full_url, 400, "Duplicate", {},
                                             io.BytesIO(b'{"error":"Duplicate"}'))
            self.objetos[nome] = req.data
            return io.BytesIO(b"{}")
        if nome in self.falha_get or nome not in self.objetos:
            raise OSError("indisponivel")
        return io.BytesIO(self.objetos[nome])


def _ctrl(disponivel=True):
    ctrl = R.SupabaseControl.__new__(R.SupabaseControl)
    ctrl.base, ctrl.key, ctrl._available = "https://x.invalid", "k", disponivel
    return ctrl


class UploadSemSobrescreverTest(unittest.TestCase):
    def _publica(self, bucket, nome="boleto.pdf", dados=NOVO, ctrl=None):
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        origem = Path(pasta.name) / nome
        origem.write_bytes(dados)
        with patch.object(R.urllib.request, "urlopen", bucket.urlopen):
            return origem, (ctrl or _ctrl()).upload_attachment(origem)

    def test_nome_livre_publica_com_o_mesmo_nome(self):
        bucket = _Bucket()
        origem, publicado = self._publica(bucket)
        self.assertEqual(publicado, origem)
        self.assertEqual(bucket.objetos, {"boleto.pdf": NOVO})

    def test_mesmo_conteudo_e_idempotente(self):
        bucket = _Bucket({"boleto.pdf": NOVO})
        origem, publicado = self._publica(bucket)
        self.assertEqual(publicado, origem)
        self.assertEqual(list(bucket.objetos), ["boleto.pdf"])
        self.assertEqual([p.name for p in origem.parent.iterdir()], ["boleto.pdf"])

    def test_nome_ocupado_por_outro_documento_nao_e_sobrescrito(self):
        bucket = _Bucket({"boleto.pdf": ANTIGO})
        origem, publicado = self._publica(bucket)
        esperado = _com_hash("boleto.pdf", NOVO)
        self.assertEqual(publicado.name, esperado)
        self.assertEqual(publicado.read_bytes(), NOVO)          # copia local com o nome novo
        self.assertEqual(origem.read_bytes(), NOVO)             # original preservado
        self.assertEqual(bucket.objetos, {"boleto.pdf": ANTIGO, esperado: NOVO})

    def test_reprocessar_o_documento_renomeado_nao_cria_terceiro_objeto(self):
        esperado = _com_hash("boleto.pdf", NOVO)
        bucket = _Bucket({"boleto.pdf": ANTIGO, esperado: NOVO})
        _, publicado = self._publica(bucket)
        self.assertEqual(publicado.name, esperado)
        self.assertEqual(len(bucket.objetos), 2)

    def test_sem_conseguir_conferir_o_nome_nao_e_usado(self):
        for falhas in ({"falha_post": ["boleto.pdf"], "falha_get": ["boleto.pdf"]},
                       {"falha_get": ["boleto.pdf"]},
                       {"falha_post": ["boleto.pdf"]}):
            with self.subTest(falhas=sorted(falhas)):
                bucket = _Bucket({"boleto.pdf": ANTIGO}, **falhas)
                _, publicado = self._publica(bucket)
                self.assertEqual(publicado.name, _com_hash("boleto.pdf", NOVO))
                self.assertEqual(bucket.objetos["boleto.pdf"], ANTIGO)

    def test_resposta_perdida_com_objeto_gravado_mantem_o_nome(self):
        bucket = _Bucket({"boleto.pdf": NOVO}, falha_post=["boleto.pdf"])
        origem, publicado = self._publica(bucket)
        self.assertEqual(publicado, origem)

    def test_nada_sobe_e_o_nome_ocupado_continua_fora(self):
        alternativo = _com_hash("boleto.pdf", NOVO)
        bucket = _Bucket({"boleto.pdf": ANTIGO}, falha_post=[alternativo])
        _, publicado = self._publica(bucket)
        self.assertEqual(publicado.name, alternativo)
        self.assertEqual(bucket.objetos, {"boleto.pdf": ANTIGO})

    def test_nunca_pede_upsert(self):
        bucket = _Bucket({"boleto.pdf": ANTIGO})
        self._publica(bucket)
        self.assertEqual(bucket.upserts, ["false", "false"])

    def test_nome_com_caractere_especial_confere_o_objeto_certo(self):
        bucket = _Bucket({"a b#1.pdf": NOVO})
        origem, publicado = self._publica(bucket, nome="a b#1.pdf")
        self.assertEqual(publicado, origem)
        self.assertTrue(all(u.endswith("/a%20b%231.pdf") for u in bucket.urls), bucket.urls)

    def test_sem_supabase_nao_toca_em_nada(self):
        bucket = _Bucket()
        origem, publicado = self._publica(bucket, ctrl=_ctrl(disponivel=False))
        self.assertEqual((publicado, bucket.objetos, bucket.upserts), (origem, {}, []))

    def test_leitura_local_que_falha_levanta_em_vez_de_usar_o_nome(self):
        bucket = _Bucket({"boleto.pdf": ANTIGO})
        with patch.object(Path, "read_bytes", side_effect=PermissionError("bloqueado")):
            with self.assertRaises(OSError):
                self._publica(bucket)
        self.assertEqual(bucket.upserts, [])

    def test_copia_local_que_falha_levanta_em_vez_de_usar_o_nome_ocupado(self):
        bucket = _Bucket({"boleto.pdf": ANTIGO})
        with patch.object(Path, "with_name", return_value=Path("pasta/que/nao/existe.pdf")):
            with self.assertRaises(OSError):
                self._publica(bucket)


class _CorpoQueQuebra:
    def __init__(self, erro):
        self.erro = erro

    def read(self, *args):
        raise self.erro

    def close(self):
        pass


class RecusaComCorpoIlegivelTest(unittest.TestCase):
    """Conexao cortada ao ler o corpo da recusa nao pode escapar do envio."""

    def test_a_conferencia_do_conteudo_segue(self):
        for erro in (ConnectionResetError("reset"), http.client.IncompleteRead(b"")):
            with self.subTest(erro=type(erro).__name__):
                bucket = _Bucket({"boleto.pdf": NOVO})

                def urlopen(req, timeout=None, _erro=erro, _bucket=bucket):
                    if req.get_method() == "POST":
                        raise urllib.error.HTTPError(req.full_url, 400, "Duplicate", {},
                                                     _CorpoQueQuebra(_erro))
                    return _bucket.urlopen(req, timeout)

                with tempfile.TemporaryDirectory() as td, \
                        patch.object(R.urllib.request, "urlopen", urlopen):
                    origem = Path(td) / "boleto.pdf"
                    origem.write_bytes(NOVO)
                    self.assertEqual(_ctrl().upload_attachment(origem), origem)


class ObjetoReaproveitadoTest(unittest.TestCase):
    """O objeto reaproveitado guarda a data antiga: a purga pode apaga-lo antes da conta."""

    def _publica_e_vincula(self, objetos, apaga_no_meio):
        bucket, vinculos = _Bucket(objetos), []

        def urlopen(req, timeout=None):
            if "/storage/" in req.full_url:
                return bucket.urlopen(req, timeout)
            vinculos.append(req.full_url)
            return io.BytesIO(b"")

        ctrl = _ctrl()
        ctrl.headers = {}
        with tempfile.TemporaryDirectory() as td, \
                patch.object(R.urllib.request, "urlopen", urlopen):
            origem = Path(td) / "boleto.pdf"
            origem.write_bytes(NOVO)
            ctrl.upload_attachment(origem)
            if apaga_no_meio:
                bucket.objetos.clear()
            envios = len(bucket.upserts)
            self.assertTrue(ctrl.register_attachment(1, "boleto.pdf"))
        self.assertEqual(len(vinculos), 1)
        return bucket, len(bucket.upserts) - envios

    def test_apagado_entre_o_envio_e_a_conta_e_recriado_sem_upsert(self):
        bucket, _ = self._publica_e_vincula({"boleto.pdf": NOVO}, apaga_no_meio=True)
        self.assertEqual(bucket.objetos, {"boleto.pdf": NOVO})
        self.assertNotIn("true", bucket.upserts)

    def test_objeto_criado_neste_run_nao_gera_chamada_extra(self):
        _, extras = self._publica_e_vincula({}, apaga_no_meio=False)
        self.assertEqual(extras, 0)


class _Controle:
    """Publica com outro nome, como o real faz quando o nome esta ocupado."""

    def __init__(self):
        self.contas, self.anexos, self.erros = [], [], []

    def upload_attachment(self, pdf_path):
        novo = pdf_path.with_name("boleto_abc123.pdf")
        novo.write_bytes(pdf_path.read_bytes())
        return novo

    def company_cnpj(self):
        return None

    def register_financial(self, payload):
        self.contas.append(payload)
        return len(self.contas)

    def register_attachment(self, account_id, file_name, size_bytes=0, uploaded_by=None):
        self.anexos.append((account_id, file_name, size_bytes))
        return True

    def resolve_user(self, sender_email):
        return None

    def register_error(self, email_rec, error_type, error_message, raw_payload=None):
        self.erros.append(error_type)
        return True

    def unique_invoice_number(self, base):
        return base

    def find_financial_duplicate(self, payload, skip_settled=False):
        return None

    def resolve_supplier(self, payload):
        return 249

    def supplier_defaults(self, sk_supplier):
        return (0, 0)


class NomePublicadoValeDaliEmDianteTest(unittest.TestCase):
    """`extract_and_store_accounts` EXECUTADO com um anexo que muda de nome."""

    def test_extracao_conta_anexo_e_email_usam_o_nome_publicado(self):
        ctrl, extraidos = _Controle(), []

        def extrai(pdf_path, pdf_passwords=None):
            extraidos.append(pdf_path.name)
            return pdf_path.name, None

        def linhas(csv_path):
            return [{"source_file": csv_path, "document_type": "boleto", "amount": "10.00",
                     "supplier_name": "FORNEC X", "invoice_number": "123456",
                     "due_date": "2026-12-08", "extraction_source": "pdf_text"}]

        with tempfile.TemporaryDirectory() as td:
            origem = Path(td) / "boleto.pdf"
            origem.write_bytes(NOVO)
            outro = Path(td) / "outro.xml"
            salvos = [origem]
            email = {"subject": "boleto", "sender_email": "a@b.com",
                     "received_at": "2026-11-28T10:00:00+00:00",
                     "attachment_names": f"boleto.pdf | {outro.name}"}
            with patch.object(R, "run_extraction", extrai), \
                    patch.object(R, "read_extracted_rows", linhas):
                R.extract_and_store_accounts(salvos, "<m>", ctrl, email_rec=email)

        self.assertEqual(extraidos, ["boleto_abc123.pdf"])
        self.assertEqual([p.name for p in salvos], ["boleto_abc123.pdf"])
        self.assertEqual(email["attachment_names"], "boleto_abc123.pdf | outro.xml")
        self.assertEqual([c["source_file"] for c in ctrl.contas], ["boleto_abc123.pdf"])
        self.assertEqual(ctrl.anexos, [(1, "boleto_abc123.pdf", len(NOVO))])

    def _roda_com_publicacao_parcial(self, extrai):
        class _FalhaNoPrimeiro(_Controle):
            def upload_attachment(self, pdf_path):
                if pdf_path.name == "a.pdf":
                    raise OSError("disco cheio")
                return pdf_path.with_name(f"{pdf_path.stem}_h{pdf_path.suffix}")

        ctrl = _FalhaNoPrimeiro()
        salvos = [Path("a.pdf"), Path("b.pdf"), Path("c.pdf")]
        email = {"attachment_names": "a.pdf | b.pdf | c.pdf", "subject": "x"}
        with patch.object(R, "run_extraction", extrai):
            try:
                R.extract_and_store_accounts(salvos, "<m>", ctrl, email_rec=email)
            except RuntimeError:
                pass
        return ctrl, salvos, email

    def test_anexo_nao_publicado_sai_das_listas_e_os_demais_seguem(self):
        extraidos = []

        def extrai(pdf_path, pdf_passwords=None):
            extraidos.append(pdf_path.name)
            return None, "x"

        ctrl, salvos, email = self._roda_com_publicacao_parcial(extrai)
        self.assertEqual(extraidos, ["b_h.pdf", "c_h.pdf"])
        self.assertEqual([p.name for p in salvos], extraidos)
        self.assertEqual(email["attachment_names"], "b_h.pdf | c_h.pdf")
        self.assertEqual(len(ctrl.erros), 3)                  # o nao publicado + 2 extracoes

    def test_excecao_na_extracao_nao_deixa_nome_sem_conferir(self):
        # O `process_message` grava o email_control com o `rec` mesmo quando algo levanta.
        def extrai(pdf_path, pdf_passwords=None):
            raise RuntimeError("quebrou no primeiro")

        _, _, email = self._roda_com_publicacao_parcial(extrai)
        self.assertEqual(email["attachment_names"], "b_h.pdf | c_h.pdf")

    def test_nenhum_publicado_deixa_o_email_sem_nomes(self):
        class _Falha(_Controle):
            def upload_attachment(self, pdf_path):
                raise OSError("x")

        ctrl, salvos, email = _Falha(), [Path("a.pdf")], {"attachment_names": "a.pdf"}
        R.extract_and_store_accounts(salvos, "<m>", ctrl, email_rec=email)
        self.assertEqual((salvos, email["attachment_names"], ctrl.erros),
                         ([], None, ["extracao_falhou"]))


if __name__ == "__main__":
    unittest.main()

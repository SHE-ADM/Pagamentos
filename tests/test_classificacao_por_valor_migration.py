"""Guarda das migrations 158/159 — plano e centro pela conta de mesmo valor.

O COMPORTAMENTO e' provado pelas sondas das proprias migrations (executadas no banco, em
subtransacao desfeita). Estes testes travam o que uma edicao ou uma migration posterior poderia
afrouxar sem passar por elas: a trigger so na inclusao e ativa, a ordem do "mais recente", a
exclusao da cancelada, a preservacao do par no UPSERT e a presenca das sondas.
"""

import re
import unittest
from pathlib import Path

_MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase" / "migrations"
_FN = "fn_set_classification_by_amount"
_TRG = "trg_fac_classification_by_amount"
_TABELA = "financial_account_control"


def _sem_comentarios(sql: str) -> str:
    # So o SQL executavel: um comentario citando a regra nao pode satisfazer a guarda.
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


def _codigo(path: Path) -> str:
    return _sem_comentarios(path.read_text(encoding="utf-8"))


def _estado_trigger(sql: str):
    """Reproduz, em ordem, os eventos sobre a trigger: (definicao vigente ou None, desligada).

    `DISABLE TRIGGER ALL/USER` so conta na tabela fato; reabilitar desfaz o desligamento.
    """
    eventos = re.finditer(
        rf"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+(?P<criada>{_TRG}\s+[^;]+?\s+ON)\b"
        rf"|(?P<removida>DROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?{_TRG})\b"
        rf"|\b(?P<acao>DISABLE|ENABLE)\s+(?:(?:ALWAYS|REPLICA)\s+)?TRIGGER\s+{_TRG}\b"
        rf"|ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:public\.)?{_TABELA}\s+"
        rf"(?P<acao_geral>DISABLE|ENABLE)\s+TRIGGER\s+(?:ALL|USER)\b",
        sql, re.IGNORECASE)
    definicao, desligada = None, False
    for evento in eventos:
        if evento["criada"]:
            definicao, desligada = " ".join(evento["criada"].split()), False
        elif evento["removida"]:
            definicao = None
        else:
            desligada = (evento["acao"] or evento["acao_geral"]).upper() == "DISABLE"
    return definicao, desligada


_ARQUIVOS = sorted(_MIGRATIONS.glob("*.sql"))
_CODE_158 = _codigo(_MIGRATIONS / "158_classificacao_por_valor.sql")
_CODE_159 = _codigo(_MIGRATIONS / "159_classificacao_por_valor_reprocessamento.sql")
# Todas as migrations em ordem: quem vale no banco e' a ULTIMA definicao, nao a da 158.
_TODAS = "\n".join(_codigo(p) for p in _ARQUIVOS)

# O marcador do corpo pode ser $$ ou nomeado ($function$): preso ao $$, uma redefinicao
# nomeada passaria despercebida e a guarda mediria a versao antiga.
_DEFINICOES = [m.group(0) for m in re.finditer(
    rf"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:public\.)?{_FN}\b.*?AS\s+(\$\w*\$).*?\1",
    _TODAS, re.IGNORECASE | re.DOTALL)]
_FUNCTION = _DEFINICOES[-1] if _DEFINICOES else ""


class MigrationClassificacaoPorValorTest(unittest.TestCase):
    def test_sanidade_do_recorte(self):
        self.assertGreaterEqual(len(_DEFINICOES), 2)  # 158 e 159
        self.assertIn("NEW.chart_account_id", _FUNCTION)
        self.assertNotIn("DO $$", _FUNCTION)

    def test_trigger_ativa_e_so_na_inclusao(self):
        definicao, desligada = _estado_trigger(_TODAS)
        self.assertEqual(definicao, f"{_TRG} BEFORE INSERT ON")
        self.assertFalse(desligada, "a trigger terminou desligada")

    def test_funcao_nao_e_removida_depois(self):
        self.assertNotRegex(_TODAS, rf"(?i)DROP\s+FUNCTION\s+(IF\s+EXISTS\s+)?(public\.)?{_FN}\b")

    def test_referencia_e_a_mais_recente_nao_cancelada_e_classificada(self):
        for trecho in (r"f\.sk_supplier = NEW\.sk_supplier", r"f\.amount = NEW\.amount",
                       r"f\.status_id <> 9", r"f\.cost_center_id > 0", r"f\.chart_account_id > 0",
                       r"ORDER\s+BY f\.created_at DESC, f\.id DESC\s+LIMIT\s+1"):
            with self.subTest(trecho=trecho):
                self.assertRegex(_FUNCTION, trecho)

    def test_upsert_de_conta_existente_preserva_o_par_antes_da_referencia(self):
        preserva = re.search(
            r"WHERE\s+f\.gmail_message_id = NEW\.gmail_message_id;\s+IF FOUND THEN\s+"
            r"NEW\.cost_center_id\s+:= v_cost_center;\s+"
            r"NEW\.chart_account_id\s+:= v_chart_account;\s+RETURN NEW;",
            _FUNCTION)
        self.assertIsNotNone(preserva, "o ramo de preservacao sumiu ou mudou de forma")
        self.assertLess(preserva.start(), _FUNCTION.index("f.amount = NEW.amount"))

    def test_sem_referencia_grava_zero(self):
        self.assertIn("COALESCE(v_cost_center, 0)", _FUNCTION)
        self.assertIn("COALESCE(v_chart_account, 0)", _FUNCTION)

    def test_so_fornecedor_marcado(self):
        self.assertRegex(_FUNCTION, r"s\.classification_by_amount")
        self.assertRegex(_FUNCTION, r"SECURITY DEFINER\s+SET search_path = public, pg_temp")

    def test_marca_so_nasce_junto_com_a_coluna(self):
        # Reexecutar a 158 nao pode religar a marca desligada de proposito.
        bloco = re.search(r"IF NOT EXISTS \(SELECT 1 FROM information_schema\.columns.*?END IF;",
                          _CODE_158, re.DOTALL)
        self.assertIsNotNone(bloco)
        self.assertIn("SET    classification_by_amount = true", bloco.group(0))
        self.assertEqual(_CODE_158.count("SET    classification_by_amount = true"), 1)

    def test_a_trigger_so_escreve_centro_e_plano(self):
        # Sem valor igual, SO os dois campos ficam em branco: nenhuma outra coluna da conta muda.
        escritos = set(re.findall(r"\bNEW\.(\w+)\s*:?=(?!=)", re.sub(
            r"(?m)^\s*(?:WHERE|AND)\b.*$", "", _FUNCTION)))
        self.assertEqual(escritos, {"cost_center_id", "chart_account_id"})
        self.assertNotRegex(_FUNCTION, r"(?i)\bINTO\s+(STRICT\s+)?NEW\b|\bNEW\s*:=")

    def test_sondas_presentes_e_desfeitas(self):
        for codigo, sondas in ((_CODE_158, range(1, 9)), (_CODE_159, range(1, 5))):
            for sonda in sondas:
                self.assertIn(f"'P{sonda}:", codigo)
            self.assertIn("ERRCODE = 'P0099'", codigo)


class GuardaDaTriggerTest(unittest.TestCase):
    """A propria guarda, contra mutantes sinteticos."""

    _CRIA = f"CREATE TRIGGER {_TRG}\n  BEFORE INSERT ON public.{_TABELA};\n"
    _OK = (f"{_TRG} BEFORE INSERT ON", False)

    def _estado(self, depois: str):
        return _estado_trigger(_sem_comentarios(self._CRIA + depois))

    def test_mutantes_sao_acusados(self):
        for depois in (
            f"DROP TRIGGER {_TRG} ON public.{_TABELA};",
            f"CREATE OR REPLACE TRIGGER {_TRG} BEFORE INSERT OR UPDATE ON public.{_TABELA};",
            f"ALTER TABLE public.{_TABELA} DISABLE TRIGGER {_TRG};",
            f"ALTER TABLE public.{_TABELA} DISABLE TRIGGER ALL;",
            f"ALTER TABLE {_TABELA} DISABLE TRIGGER USER;",
        ):
            with self.subTest(depois=depois):
                self.assertNotEqual(self._estado(depois), self._OK)

    def test_estados_legitimos_nao_sao_acusados(self):
        for depois in (
            "",
            f"ALTER TABLE {_TABELA} DISABLE TRIGGER USER;\nALTER TABLE {_TABELA} ENABLE TRIGGER USER;",
            "ALTER TABLE public.supplier DISABLE TRIGGER ALL;",
            f"-- DROP TRIGGER {_TRG};\n/* ALTER TABLE {_TABELA} DISABLE TRIGGER ALL; */",
        ):
            with self.subTest(depois=depois):
                self.assertEqual(self._estado(depois), self._OK)


if __name__ == "__main__":
    unittest.main()

"""
conftest.py — rede de segurança da suíte do pipeline Python.

🔴 NENHUM teste pode enviar e-mail de alerta de verdade. O alerta ativo do leitor
(`skills/email-reader/scripts/reader_alert.py`) é ligado pela variável `READER_ALERT_TO`, e o
`read_emails.py` carrega o `.env` da raiz ao ser importado. Se um dia alguém puser essa variável
no `.env` do ambiente de desenvolvimento, todo teste que executa `run_reader` com e-mail adiado
passaria a falar SMTP com o servidor real.

O fixture abaixo remove a variável durante CADA teste (vale também para `unittest.TestCase`).
O teste que precisa do alerta ligado define a variável por conta própria, com `mock.patch.dict`.
"""

import importlib
import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "pdf-contas-pagar" / "scripts"


@pytest.fixture(autouse=True)
def _reader_alert_disabled(monkeypatch):
    monkeypatch.delenv("READER_ALERT_TO", raising=False)


@pytest.fixture(autouse=True)
def _due_date_reread_disabled(monkeypatch):
    """Nenhum teste paga as releituras dedicadas (data e linhas dos boletos): o `.env` real
    carrega a chave da API. O teste que as exercita aplica o próprio `mock.patch.object`."""
    # 🔴 Importa o extrator AQUI, não só se já estiver carregado: teste que o importa apenas
    # dentro do corpo (ou módulo coletado depois) chegaria à API paga sem esta neutralização.
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    module = importlib.import_module("extract_pdf")
    monkeypatch.setattr(module, "_try_due_date_vision", lambda _path: None)
    monkeypatch.setattr(module, "_try_bank_slips_vision", lambda _path: [])


# 🔴 Relógio fixo, OPT-IN: teste cujo oráculo é uma data de 2026 não pode depender do "hoje" da
# máquina. O fator de vencimento só vale a <= 730 dias da referência (`febraban`) e a data
# presumida é o dia da extração; medido com o relógio adiantado, 6 casos de guia de SP
# quebram entre jun/2028 e jun/2029, sem nenhuma mudança de código.
FIXED_NOW = "2026-12-04T12:00:00+00:00"


@pytest.fixture
def fixed_clock(monkeypatch):
    from datetime import datetime as real_datetime

    fixed = real_datetime.fromisoformat(FIXED_NOW)

    class _FixedDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    for name in ("extract_pdf", "febraban", "read_emails"):
        module = sys.modules.get(name)
        if module is not None and hasattr(module, "datetime"):
            monkeypatch.setattr(module, "datetime", _FixedDatetime)
    return fixed

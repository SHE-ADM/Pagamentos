"""Executa os wrappers REAIS do Agendador (`scheduler/run_*.ps1`) em uma arvore temporaria.

O script Python de cada tarefa e substituido por um falso (nada e lido, enviado nem gravado) e
o Event Log por um arquivo. A pasta temporaria tem ESPACO no nome, como a raiz do projeto no
ambiente de desenvolvimento.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")

# Fake task script: records its arguments and exits with FAKE_EXIT.
FAKE_SCRIPT = """\
import os, pathlib, sys
root = pathlib.Path(__file__).resolve().parents[3]
(root / "ran.txt").write_text(" ".join(sys.argv[1:]), encoding="utf-8")
print("fake stdout line")
print("fake stderr line", file=sys.stderr)
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""

# Replaces the Windows Event Log so the test never touches the machine.
EVENT_STUB = """
function Write-EventLog {
    param($LogName, $Source, $EventId, $EntryType, $Message)
    Add-Content -Path (Join-Path (Split-Path -Parent $PSScriptRoot) "event.txt") -Value "$EventId $Message"
}
"""

SOURCE_PROBE = "[System.Diagnostics.EventLog]::SourceExists($src)"
PYTHON_ROOT_LITERAL = "C:\\Python"
RUN_BLOCK_ANCHOR = "$proc = Start-Process"


class _WrapperCase:
    """Shared scenarios. Concrete classes describe one runner each."""

    wrapper_name: str
    script_rel: str
    log_dir_rel: str
    log_name: str
    event_id: int
    param_block_end = "[switch]$DryRun\n)\n"
    default_args = ""
    switch_args: tuple[str, ...] = ("-DryRun",)
    switch_expected = "--dry-run"
    fixed_temp_names = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "raiz com espaco"
        (self.root / "scheduler").mkdir(parents=True)
        script = self.root / self.script_rel
        script.parent.mkdir(parents=True)
        script.write_text(FAKE_SCRIPT, encoding="utf-8")
        self.log_dir = self.root / self.log_dir_rel
        self.wrapper = self.root / "scheduler" / self.wrapper_name
        self._install_wrapper()

    def _install_wrapper(self, *, hide_python: bool = False, broken_python: bool = False):
        source = (ROOT / "scheduler" / self.wrapper_name).read_text(encoding="utf-8-sig")
        source = source.replace("\r\n", "\n")
        # Parser sanity: a rewrite that no longer matches would silently test nothing.
        for anchor in (self.param_block_end, SOURCE_PROBE, PYTHON_ROOT_LITERAL, RUN_BLOCK_ANCHOR):
            self.assertIn(anchor, source)
        source = source.replace(self.param_block_end, self.param_block_end + EVENT_STUB, 1)
        source = source.replace(SOURCE_PROBE, "$true")
        if hide_python:
            source = source.replace(PYTHON_ROOT_LITERAL, "Z:\\nao-existe\\Python")
        if broken_python:
            # Detection succeeds, but the process cannot be started.
            source = source.replace(
                RUN_BLOCK_ANCHOR,
                '$PYTHON = "Z:\\nao-existe\\python.exe"\n    ' + RUN_BLOCK_ANCHOR, 1)
        self.wrapper.write_text(source, encoding="utf-8-sig")

    def _run(self, *args: str, env: dict[str, str] | None = None):
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(self.wrapper), *args],
            capture_output=True, timeout=120, env={**os.environ, **(env or {})},
            stdin=subprocess.DEVNULL,
        )

    def test_python_probe_forwards_the_requested_arguments(self):
        # The probe must test the interpreter that will run the task. If the arguments are
        # dropped, an invalid one goes unnoticed and the default Python is tested instead.
        probe = (
            "$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:WRAPPER,"
            " [ref]$null, [ref]$null);"
            " $fn = $ast.Find({ param($n)"
            " $n -is [System.Management.Automation.Language.FunctionDefinitionAst]"
            " -and $n.Name -eq 'Test-PythonUsable' }, $true);"
            " Invoke-Expression $fn.Extent.Text;"
            " \"valid=$(Test-PythonUsable $env:PY @())\";"
            " \"invalid=$(Test-PythonUsable $env:PY @('--opcao-inexistente'))\""
        )
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", probe],
            capture_output=True, timeout=120, stdin=subprocess.DEVNULL, text=True,
            env={**os.environ, "WRAPPER": str(self.wrapper), "PY": sys.executable},
        )
        self.assertIn("valid=True", result.stdout, result.stderr)
        self.assertIn("invalid=False", result.stdout, result.stderr)

    def _read(self, path: Path) -> str:
        return path.read_text(encoding="utf-8-sig", errors="replace")

    def _log(self) -> str:
        path = self.log_dir / self.log_name.format(today=date.today())
        self.assertTrue(path.exists(), "o log da execucao nao foi criado")
        return self._read(path)

    def _events(self) -> str:
        path = self.root / "event.txt"
        return self._read(path) if path.exists() else ""

    def _assert_failed_before_running(self, result, log_fragment: str):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.root / "ran.txt").exists(), "o script nao pode iniciar")
        self.assertIn(log_fragment, self._log())
        self.assertTrue(self._events().startswith(f"{self.event_id} "), self._events())

    def test_success_with_space_in_path_logs_output_and_exits_zero(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._read(self.root / "ran.txt"), self.default_args)
        log = self._log()
        self.assertIn("fake stdout line", log)
        self.assertIn("[STDERR] fake stderr line", log)
        self.assertIn("Fim OK", log)
        self.assertEqual(self._events(), "")

    def test_wrapper_parameter_reaches_the_script(self):
        result = self._run(*self.switch_args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._read(self.root / "ran.txt"), self.switch_expected)

    def test_script_failure_propagates_exit_code_and_raises_event(self):
        result = self._run(env={"FAKE_EXIT": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("CRASH / ERRO (exit: 1)", self._log())
        self.assertTrue(self._events().startswith(f"{self.event_id} "), self._events())

    def test_missing_python_is_logged_and_raises_event(self):
        self._install_wrapper(hide_python=True)
        system32 = str(Path(os.environ["SystemRoot"]) / "System32")
        result = self._run(env={"PATH": system32, "LOCALAPPDATA": str(self.root / "vazio")})
        self._assert_failed_before_running(result, "Python compat")

    def test_process_start_failure_never_exits_zero(self):
        self._install_wrapper(broken_python=True)
        result = self._run()
        self._assert_failed_before_running(result, "nao foi possivel iniciar")

    def test_locked_temp_file_fails_without_running_the_script(self):
        if not self.fixed_temp_names:
            self.skipTest("temporarios por processo: execucoes simultaneas sao permitidas")
        # A second run while one is in progress finds the temp file held open.
        self.log_dir.mkdir(parents=True)
        with open(self.log_dir / "_stdout.tmp", "w", encoding="utf-8"):
            result = self._run()
        self._assert_failed_before_running(result, "nao foi possivel iniciar")


windows_only = unittest.skipUnless(
    os.name == "nt" and POWERSHELL, "wrappers do Agendador rodam apenas no Windows")


@windows_only
class RunCobrancaTest(_WrapperCase, unittest.TestCase):
    wrapper_name = "run_cobranca.ps1"
    script_rel = "skills/cobranca-vencidos/scripts/run.py"
    log_dir_rel = "logs/cobranca"
    log_name = "cobranca_{today:%Y%m%d}.log"
    event_id = 1002


@windows_only
class RunReaderTest(_WrapperCase, unittest.TestCase):
    wrapper_name = "run_reader.ps1"
    script_rel = "skills/email-reader/scripts/read_emails.py"
    log_dir_rel = "logs/scheduler"
    log_name = "reader_{today:%Y%m%d}.log"
    event_id = 1001
    param_block_end = "[int]$Days = 1\n)\n"
    default_args = "--days 1"
    switch_args = ("-Days", "7")
    switch_expected = "--days 7"

    def test_api_unavailable_exit_keeps_its_own_event(self):
        result = self._run(env={"FAKE_EXIT": "3"})
        self.assertEqual(result.returncode, 3)
        self.assertTrue(self._events().startswith("1002 "), self._events())
        self.assertIn("ADIADOS", self._log())


@windows_only
class RunBackupTest(_WrapperCase, unittest.TestCase):
    wrapper_name = "run_backup.ps1"
    script_rel = "skills/backup-supabase/scripts/run.py"
    log_dir_rel = "logs/backup"
    log_name = "backup_{today:%Y%m%d}.log"
    event_id = 1003


@windows_only
class RunBaixaTest(_WrapperCase, unittest.TestCase):
    wrapper_name = "run_baixa.ps1"
    script_rel = "skills/baixa-automatica/scripts/run.py"
    log_dir_rel = "logs/baixa"
    log_name = "baixa_{today:%Y%m%d}.log"
    event_id = 1004


@windows_only
class RunGatilhosTest(_WrapperCase, unittest.TestCase):
    wrapper_name = "run_gatilhos.ps1"
    script_rel = "skills/roadmap-gatilhos/scripts/run.py"
    log_dir_rel = "logs/gatilhos"
    log_name = "gatilhos_{today:%Y%m}.log"
    event_id = 1005
    fixed_temp_names = False


if __name__ == "__main__":
    unittest.main()

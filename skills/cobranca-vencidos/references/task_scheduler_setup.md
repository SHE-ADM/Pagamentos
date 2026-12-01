# Windows Task Scheduler -- Setup

A tarefa `\Sheild\Pagamentos - Cobrança Vencidos` roda todos os dias às 10:00. Ela chama
`scheduler\run_cobranca.ps1`, que localiza o Python, executa `run.py`, grava o log e sinaliza
falha. Não aponte a tarefa direto para o `run.py`: perde-se o log diário e o Event Log.

---

## Pré-requisitos

- Dependências no `py -3`: `py -3 -m pip install -r server\requirements.txt`
- Firebird Client nativo (ou `py -3 -m pip install firebirdsql`)
- `.env` na raiz do projeto ([env_reference.md](env_reference.md))

O wrapper escolhe o interpretador nesta ordem: `py -3.12`, `-3.13`, `-3.11`, `-3.10`, `-3`;
depois `python` do PATH; depois as pastas padrão de instalação. Em máquina com mais de uma
versão, instale as dependências **na versão que aparece na linha `Python :` do log** (e no
argumento escolhido pelo `py`), não apenas na padrão.

---

## Registrar a tarefa

PowerShell **como Administrador**, na raiz do projeto:

```powershell
.\scheduler\setup-cobranca-task.ps1
```

O script cria ou substitui a tarefa com: execução diária às 10:00, privilégios elevados, só com
rede disponível, executa quando um disparo foi perdido, limite de 30 minutos e sem instâncias
simultâneas.

---

## Verificar

```powershell
Get-ScheduledTaskInfo -TaskPath "\Sheild\" -TaskName "Pagamentos - Cobrança Vencidos"

# Simulação, sem enviar e-mail
.\scheduler\run_cobranca.ps1 -DryRun
```

🔴 Iniciar a tarefa (`Start-ScheduledTask`) ou rodar o wrapper sem `-DryRun` **envia e-mails
reais** quando `DEV_MODE=false`.

---

## Logs e resultado

| Onde | Conteúdo |
|---|---|
| `logs\cobranca\cobranca_AAAAMMDD.log` | saída de cada execução pelo wrapper, retida por 30 dias |
| `logs\cobranca_vencidos.log` | log do Python, rotação diária, 30 arquivos |
| Event Log (Application), origem `Pagamentos-Cobranca`, ID 1002 | falha da execução |

Exit code `0` = execução concluída (clientes sem e-mail não reprovam); diferente de zero =
falha operacional.

Se o log disser `nao foi possivel iniciar a cobranca`, há outra execução em andamento ou um
temporário (`logs\cobranca\_stdout.tmp`, `_stderr.tmp`) preso por outro processo.

---

## Remover

```powershell
Unregister-ScheduledTask -TaskPath "\Sheild\" -TaskName "Pagamentos - Cobrança Vencidos" -Confirm:$false
```

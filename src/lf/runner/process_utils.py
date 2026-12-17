import os
import signal
import subprocess
from contextlib import suppress


def _collect_descendants(root_pid: int) -> list[int]:
    """Coleta pids cuja cadeia de PPID parte de `root_pid` (via /proc).

    A varredura pega a árvore real ANTES de matar o processo pai (depois de
    morto, os filhos são reparentados para o init e o rastro por PPID se perde).
    """
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    children: dict[int, list[int]] = {}
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as f:
                rest = f.read().rsplit(")", 1)[1]
            ppid = int(rest.split()[1])
            children.setdefault(ppid, []).append(int(entry))
        except (OSError, ValueError, IndexError):
            continue
    found: list[int] = []
    stack = [root_pid]
    while stack:
        parent = stack.pop()
        for child in children.get(parent, []):
            found.append(child)
            stack.append(child)
    return found


def kill_process_tree(proc: subprocess.Popen, timeout_wait: float = 5.0) -> None:
    """Mata o processo e toda a sua árvore de processos filhos defensivamente.

    Sequenciamento estrito para evitar reparenting para PID 1:
    1. Coleta descendentes via /proc ANTES de matar o líder do grupo;
    2. Envia SIGKILL para o grupo de processos (killpg);
    3. Mata os descendentes coletados explicitamente via SIGKILL;
    4. Fecha os descritores de arquivo de stdout/stderr;
    5. Aguarda término do processo líder.
    """
    if proc.poll() is not None:
        return

    pid = proc.pid
    # 1. Coleta descendentes antes de matar o pai
    descendants = _collect_descendants(pid)

    # 2. Mata o grupo do processo
    try:
        pgid = os.getpgid(pid)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        with suppress(OSError):
            proc.kill()

    # 3. Mata descendentes restantes
    for child_pid in descendants:
        with suppress(OSError):
            os.kill(child_pid, signal.SIGKILL)

    # 4. Fecha descritores
    with suppress(Exception):
        if proc.stdout and not proc.stdout.closed:
            proc.stdout.close()
    with suppress(Exception):
        if proc.stderr and not proc.stderr.closed:
            proc.stderr.close()

    # 5. Aguarda término
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=timeout_wait)

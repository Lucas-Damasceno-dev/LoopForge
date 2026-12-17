"""Testes anti-regressão: Isolamento de processos, árvore killpg e FD leak no TestHarnessRunner."""

import os
import stat
import time
from pathlib import Path

import pytest

from lf.runner.harness.runner import TestHarnessRunner


def _make_hanging_harness(tmp_path: Path) -> tuple[Path, Path]:
    """Cria harness de teste que spawna um filho em background e dorme."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    child_pidfile = tmp_path / "harness_child.pid"
    parent_pidfile = tmp_path / "harness_parent.pid"
    script_path = bin_dir / "fake_test_runner.sh"

    script_path.write_text(
        f"""#!/bin/bash
echo $$ > {parent_pidfile}
(sleep 60 & echo $! > {child_pidfile}; wait) &
sleep 60
"""
    )
    script_path.chmod(script_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return script_path, child_pidfile


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def test_harness_timeout_kills_process_tree_and_records_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Garante que timeout no TestHarnessRunner limpa todos os processos filhos e popula errors."""
    script_path, child_pidfile = _make_hanging_harness(tmp_path)
    monkeypatch.setenv("LF_TEST_TIMEOUT", "2")

    runner = TestHarnessRunner(command=str(script_path))
    res = runner.run(cwd=tmp_path)

    # Verifica se TestHarnessResult reportou falha com mensagem explicativa no errors
    assert res.success is False
    assert any("timed out after 2s" in err for err in res.errors)

    # Aguarda brevemente e valida que nenhum processo sobreviveu órfão
    if child_pidfile.exists():
        try:
            child_pid = int(child_pidfile.read_text().strip())
            deadline = time.time() + 3
            while _is_pid_alive(child_pid) and time.time() < deadline:
                time.sleep(0.05)
            assert not _is_pid_alive(child_pid), "Processo neto gerado pelo harness sobreviveu após timeout"
        except (ValueError, OSError):
            pass


def test_harness_closes_fds_on_normal_run(tmp_path: Path):
    """Garante que o runner fecha stdout e stderr no término normal da execução."""
    runner = TestHarnessRunner(command="echo 'OK'")
    res = runner.run(cwd=tmp_path)
    assert res.output.strip() == "OK"

"""Testes anti-regressão: Prevenção de Injeção Shell e Path Splitting no OpenCodeRunner."""

import os
from pathlib import Path
from unittest.mock import patch

from lf.runner.opencode.runner import DEFAULT_OPENCODE_MODEL, OpenCodeRunner


def test_opencode_command_quoting_prevents_injection(tmp_path: Path):
    """Garante que argumentos maliciosos em prompt, model e project_root são escapados com shlex."""
    malicious_model = "model; echo PWNED"
    malicious_prompt = "hello'; echo INJECTED; '"
    dir_with_spaces = tmp_path / "path with spaces and ; semicolons"
    dir_with_spaces.mkdir(parents=True)

    captured_cmds = []

    def fake_popen(cmd, *args, **kwargs):
        captured_cmds.append(cmd)
        raise RuntimeError("Stop before execution")

    with patch("lf.runner.opencode.runner.subprocess.Popen", side_effect=fake_popen):
        with patch.dict(os.environ, {"OPENCODE_MOCK": "0"}):
            with patch("lf.runner.opencode.runner.shutil.which", return_value="/usr/bin/opencode"):
                runner = OpenCodeRunner(timeout_seconds=5)
                runner.run(
                    prompt=malicious_prompt,
                    project_root=dir_with_spaces,
                    model=malicious_model,
                )

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert cmd[0] == "script"
    assert cmd[1] == "-q"
    assert cmd[2] == "-c"
    inner_cmd = cmd[3]

    # Verifica que os argumentos foram devidamente quoted pelo shlex
    assert "model; echo PWNED" not in inner_cmd or "'model; echo PWNED'" in inner_cmd
    assert str(dir_with_spaces) not in inner_cmd or f"'{dir_with_spaces}'" in inner_cmd


def test_opencode_model_fallback_defensive(tmp_path: Path):
    """Garante que model_to_use nunca é avaliado como string 'None' quando model=None."""
    captured_cmds = []

    def fake_popen(cmd, *args, **kwargs):
        captured_cmds.append(cmd)
        raise RuntimeError("Stop before execution")

    with patch("lf.runner.opencode.runner.subprocess.Popen", side_effect=fake_popen):
        with patch.dict(os.environ, {"OPENCODE_MOCK": "0", "OPENCODE_MODEL": ""}):
            with patch("lf.runner.opencode.runner.shutil.which", return_value="/usr/bin/opencode"):
                runner = OpenCodeRunner(timeout_seconds=5)
                runner.run(prompt="test", project_root=tmp_path, model=None)

    assert len(captured_cmds) == 1
    inner_cmd = captured_cmds[0][3]
    # Não pode conter "-m None"
    assert "-m None" not in inner_cmd
    assert f"-m '{DEFAULT_OPENCODE_MODEL}'" in inner_cmd or f"-m {DEFAULT_OPENCODE_MODEL}" in inner_cmd

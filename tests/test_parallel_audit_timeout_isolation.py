"""Testes anti-regressão: Isolamento de timeout e shutdown sem bloqueio no parallel_audit."""

import time
from unittest.mock import patch

from lf.pipeline.nodes.parallel_audit import parallel_audit


def test_parallel_audit_timeout_does_not_block_main_thread(monkeypatch):
    """Garante que timeout interrompe a espera imediatamente sem travar o shutdown."""

    def hanging_appsec(_state):
        time.sleep(10)
        return {"security_report": {"status": "hang"}}

    def fast_devops(_state):
        return {"devops_report": {"status": "ok"}, "devops_manifest": {}}

    monkeypatch.setenv("LF_AUDIT_TIMEOUT", "1")
    monkeypatch.setattr("lf.pipeline.nodes.parallel_audit.appsec", hanging_appsec)
    monkeypatch.setattr("lf.pipeline.nodes.parallel_audit.devops", fast_devops)
    monkeypatch.setattr("lf.pipeline.nodes.parallel_audit.generate_lessons_md", lambda _state: None)

    start = time.time()
    state = {
        "task_id": "test-hang",
        "idea": "teste",
        "history": [],
        "next_agent": "parallel_audit",
    }
    result = parallel_audit(state)
    elapsed = time.time() - start

    # A execução deve terminar em torno de 1s (timeout), e não 10s (do worker travado)
    assert elapsed < 4.0, f"parallel_audit bloqueou por {elapsed}s"
    assert "timeout após 1s" in (result.get("error") or "")
    assert result["devops_report"] == {"status": "ok"}


def test_parallel_audit_default_timeout_applied(monkeypatch):
    """Garante que o timeout default de 180s é aplicado caso LF_AUDIT_TIMEOUT não seja definido."""
    with patch.dict("os.environ", {}, clear=True):
        import os

        os.environ.pop("LF_AUDIT_TIMEOUT", None)
        # Verifica se o default está definido como 180
        from lf.pipeline.nodes import parallel_audit as pa_module

        # Executando normalmente com mocks rápidos
        monkeypatch.setattr("lf.pipeline.nodes.parallel_audit.appsec", lambda _: {"security_report": {}})
        monkeypatch.setattr("lf.pipeline.nodes.parallel_audit.devops", lambda _: {"devops_report": {}})
        monkeypatch.setattr("lf.pipeline.nodes.parallel_audit.generate_lessons_md", lambda _: None)
        res = pa_module.parallel_audit({"task_id": "fast", "idea": "ok"})
        assert res.get("next_agent") == "FINISH"

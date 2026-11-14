"""Testes anti-regressão: Prevenção de FD leak, índice e desacoplamento de stats no SQLiteLLMCache."""

import sqlite3
from pathlib import Path

from lf.pipeline.cache import SQLiteLLMCache, _open_cache_conn
from lf.runner.opencode.llm import get_llm_cache


def test_open_cache_conn_closes_connection(tmp_path: Path):
    """Garante que _open_cache_conn sempre fecha o descritor de arquivo SQLite."""
    import pytest

    db_file = tmp_path / "test_cache.sqlite"
    with _open_cache_conn(db_file) as conn:
        assert isinstance(conn, sqlite3.Connection)
        saved_conn = conn

    # Ao tentar executar qualquer operação em conexão fechada, sqlite3 levanta ProgrammingError
    with pytest.raises(sqlite3.ProgrammingError, match="Cannot operate on a closed database"):
        saved_conn.execute("SELECT 1")


def test_cache_schema_creates_index_on_created_at(tmp_path: Path):
    """Garante que o índice idx_cache_created_at existe para otimizar eviction por TTL."""
    db_file = tmp_path / "test_cache_idx.sqlite"
    SQLiteLLMCache(db_path=db_file)

    with _open_cache_conn(db_file) as conn:
        indices = [row[1] for row in conn.execute("PRAGMA index_list(cache)").fetchall()]

    assert "idx_cache_created_at" in indices


def test_cache_get_preserves_hit_when_stats_update_fails(tmp_path: Path):
    """Garante que falha no UPDATE cache_stats não descarta um hit válido já recuperado."""
    db_file = tmp_path / "test_cache_stats_fail.sqlite"
    cache = SQLiteLLMCache(db_path=db_file)
    cache.set(prompt="teste prompt", response="resposta esperada", model="mock-model")

    # Modifica cache_stats para tabela somente leitura ou corrompida via trigger para forçar erro no UPDATE
    with _open_cache_conn(db_file) as conn:
        conn.execute(
            """
            CREATE TRIGGER fail_stats_update BEFORE UPDATE ON cache_stats
            BEGIN
                SELECT RAISE(FAIL, 'locked or error');
            END;
            """
        )
        conn.commit()

    # O get deve retornar o resultado recuperado mesmo com erro no update de estatísticas
    hit = cache.get(prompt="teste prompt", model="mock-model")
    assert hit == "resposta esperada"


def test_get_llm_cache_singleton():
    """Garante que get_llm_cache reutiliza a mesma instância do cache."""
    cache1 = get_llm_cache()
    cache2 = get_llm_cache()
    assert cache1 is cache2

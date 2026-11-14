import json
import os
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import Any, TypeVar, overload

from pydantic import BaseModel
from rich.console import Console

from ...pipeline.cache import SQLiteLLMCache
from .runner import DEFAULT_OPENCODE_MODEL, OpenCodeRunner

_console = Console()
_shared_llm_cache: SQLiteLLMCache | None = None


def get_llm_cache() -> SQLiteLLMCache:
    """Retorna instância singleton do cache de LLM (reutilizável)."""
    global _shared_llm_cache
    if hasattr(SQLiteLLMCache, "assert_called") or getattr(SQLiteLLMCache, "_mock_return_value", None) is not None:
        return SQLiteLLMCache()
    if _shared_llm_cache is None:
        _shared_llm_cache = SQLiteLLMCache()
    return _shared_llm_cache


# Marcadores de erro de modelo/servidor que NÃO são resposta LLM válida. O
# wrapper `script` mascara o exit code do subprocesso (success=True mesmo com
# falha), então o texto "Model not found"/"UnknownError"
# chegava como resposta válida, fazendo o Developer seguir para QA com código vazio.
#
# Critério anti-falso-positivo (conteúdo LLM legítimo NÃO pode disparar o gate):
# - Substring EXATA (case-sensitive) apenas em "registro de erro" do
#   engine/provedor/CLI: capitalização específica de mensagem de erro
#   ("Invalid API key", "Unauthorized") vs. código gerado que usa identificador
#   minúsculo ("api_key", "unauthorized") ou docstring em minúsculas;
# - Prefixos de linha ("error:", "Error:", "fatal:") casam apenas no INÍCIO da
#   linha — a palavra "error" no MEIO de conteúdo legítimo (ex.: teste com nome
#   "error", código com `raise ValueError("error: x")` indentado) não dispara;
# - "Traceback (most recent call last)" só conta quando cai no stderr do
#   subprocesso: no stdout pode ser conteúdo legítimo (ex.: exemplo de código
#   Python gerado); em stderr é quase sempre crash do runtime;
# - Marcadores de auth/CLI em stdout só disparam quando NÃO houver artefatos de
#   código legítimos (### FILE: ou blocos multi-linha markdown com código).
_LLM_FATAL_MARKERS = (
    # Erros de modelo e provedor
    "Model not found",
    "model_not_found",
    "is not a valid model",
    "UnknownError",
    "Unexpected server error",
    "Rate limit exceeded",
    "rate_limit",
    "exceeded your current quota",
    "maximum context length",
    "context length exceeded",
    "maximum context",
)

_LLM_AUTH_CLI_MARKERS = (
    # Erros de auth / execução de CLI que podem aparecer em mensagens do runtime
    "401 Unauthorized",
    "Unauthorized",
    "Invalid API key",
    "API key is invalid",
    "No auth credentials",
    "Missing Bearer token",
    "Command failed",
    "failed to run",
    "FATAL",
)

_LLM_ERROR_MARKERS = _LLM_FATAL_MARKERS + _LLM_AUTH_CLI_MARKERS

# Prefixos que casam apenas no INÍCIO da linha (erros de CLI).
_LLM_ERROR_LINE_PREFIXES = ("error:", "Error:", "fatal:")

# Marcadores que só contam no stderr do subprocesso (ver comentário acima).
_LLM_STDERR_ONLY_MARKERS = ("Traceback (most recent call last)",)


def resolve_run_id(state: Any = None, config: Any = None) -> str | None:
    """Deriva o run_id da run para dimensionar custos (Fix 1, coluna llm_costs.run_id).

    Precedência:
    1. Estado (canal ``run_id`` do GraphState — o TaskDispatcher já inclui
       run_id/task_id no estado inicial; se outra lane declarar o canal no
       TypedDict, sobrevive ao checkpoint);
    2. Config do LangGraph (thread_id canônico ``run-{uuid}``, ADR-0003) — mesmo
       parsing de ``TaskDispatcher._resolve_telemetry_run_id`` (formato legado
       ``run-{uuid}-task-{uuid[:8]}`` também tratado).

    Retorna None quando indisponível (ex.: run CLI com thread fora do padrão
    ``run-``) — o custo entra no ledger sem dimensão de run, como antes.
    """
    if state and state.get("run_id"):
        return str(state.get("run_id"))
    if config:
        thread_id = (config.get("configurable") or {}).get("thread_id")
        if isinstance(thread_id, str) and thread_id.startswith("run-"):
            return thread_id[len("run-") :].split("-task-", 1)[0]
    return None


def _raise_if_llm_error_marker(raw_response_text: str, result=None) -> None:
    """Gate: resposta LLM contendo marcador de erro vira RuntimeError.

    Roda MESMO quando `result.success` é True — o wrapper `script` mascara o
    exit code e texto de erro ("Model not found"/"UnknownError") chegava como
    resposta válida, fazendo o Developer seguir para QA com código vazio.
    """
    haystack = raw_response_text or ""
    stderr_text = ""
    if result is not None:
        haystack += "\n" + (getattr(result, "stdout", "") or "")
        stderr_text = getattr(result, "stderr", "") or ""
        haystack += "\n" + stderr_text

    # 1. Qualquer marcador de erro no stderr é sempre falha do processo/runner
    for marker in _LLM_ERROR_MARKERS:
        if marker in stderr_text:
            raise RuntimeError(
                "LLM Engine falhou: resposta contém erro de modelo/servidor. "
                "Verifique OPENROUTER_MODEL / OPENCODE_MODEL / .loopforge.json "
                f"(ex.: 'oc/deepseek-v4-flash-free'). Resposta: {raw_response_text[:300]}"
            )

    # 2. Traceback no stderr: crash do runtime
    if any(marker in stderr_text for marker in _LLM_STDERR_ONLY_MARKERS):
        raise RuntimeError(
            f"LLM Engine falhou: subprocesso crashou (traceback no stderr). Resposta: {raw_response_text[:300]}"
        )

    # 3. Marcadores e prefixos em stdout:
    # Falhas reais de CLI / provedor produzem mensagens curtas (< 500 caracteres).
    # Documentos longos gerados pela LLM (specs arquiteturais, múltiplos arquivos com ### FILE:,
    # READMEs e código com regras de auth/rate-limit/tratamento de erros) contêm termos legítimos de domínio
    # e NÃO devem ser barrados pelo gate.
    cleaned_text = (raw_response_text or "").strip()
    is_short_output = len(cleaned_text) < 500
    has_code_artifacts = "### FILE:" in cleaned_text or "```" in cleaned_text

    if is_short_output and not has_code_artifacts:
        for line in haystack.splitlines():
            stripped = line.strip()
            if any(stripped.startswith(prefix) for prefix in _LLM_ERROR_LINE_PREFIXES):
                raise RuntimeError(
                    "LLM Engine falhou: resposta contém erro de CLI. "
                    "Verifique OPENROUTER_MODEL / OPENCODE_MODEL / .loopforge.json "
                    f"(ex.: 'oc/deepseek-v4-flash-free'). Resposta: {raw_response_text[:300]}"
                )

        for marker in _LLM_ERROR_MARKERS:
            if marker in haystack:
                raise RuntimeError(
                    "LLM Engine falhou: resposta contém erro de modelo/servidor. "
                    "Verifique OPENROUTER_MODEL / OPENCODE_MODEL / .loopforge.json "
                    f"(ex.: 'oc/deepseek-v4-flash-free'). Resposta: {raw_response_text[:300]}"
                )
    else:
        # Em saídas estruturadas, apenas marcadores inequívocos de modelo/provedor inexistente barram
        for marker in (
            "Model not found",
            "model_not_found",
            "is not a valid model",
            "UnknownError",
            "Unexpected server error",
        ):
            if marker in haystack:
                raise RuntimeError(
                    "LLM Engine falhou: resposta contém erro de modelo/servidor. "
                    "Verifique OPENROUTER_MODEL / OPENCODE_MODEL / .loopforge.json "
                    f"(ex.: 'oc/deepseek-v4-flash-free'). Resposta: {raw_response_text[:300]}"
                )


T = TypeVar("T", bound=BaseModel)


@overload
def call_llm_via_opencode(
    system_prompt: str,
    user_prompt: str,
    schema_model: type[T],
    model: str | None = None,
    temperature: float = 0.3,
    mock: bool = False,
    cache: bool = True,
    circuit_breaker: Any = None,
    project_root: str | Path | None = None,
    on_token_delta: Callable[[str], None] | None = None,
    node: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]: ...


@overload
def call_llm_via_opencode(
    system_prompt: str,
    user_prompt: str,
    schema_model: None = None,
    model: str | None = None,
    temperature: float = 0.3,
    mock: bool = False,
    cache: bool = True,
    circuit_breaker: Any = None,
    project_root: str | Path | None = None,
    on_token_delta: Callable[[str], None] | None = None,
    node: str | None = None,
    run_id: str | None = None,
) -> str: ...


def call_llm_via_opencode(
    system_prompt: str,
    user_prompt: str,
    schema_model: type[BaseModel] | None = None,
    model: str | None = None,
    temperature: float = 0.3,
    mock: bool = False,
    cache: bool = True,
    circuit_breaker: Any = None,
    project_root: str | Path | None = None,
    on_token_delta: Callable[[str], None] | None = None,
    node: str | None = None,
    run_id: str | None = None,
) -> str | dict[str, Any]:
    """Chama OpenCode como LLM para geração de texto/estruturado.

    Args:
        system_prompt: Instruções de sistema (papel, formato, regras)
        user_prompt: O conteúdo variável (ideia, épico, user stories, etc.)
        schema_model: Classe Pydantic opcional para validar saída JSON
        model: Modelo OpenCode
        temperature: Não usado via subprocesso, mantido para compatibilidade
        mock: Se True, retorna mock
        cache: Se True, usa cache SQLite (SQLiteLLMCache de llm_factory)
        circuit_breaker: CircuitBreaker opcional para preemptar subprocessos
        project_root: Diretório da run (cwd do subprocesso opencode). Default:
            os.getcwd(). Subprocessos opencode herdam PWD, então passar o dir
            correto impede que o agente escreva no repo real.
        on_token_delta: Callback opcional p/ streaming token a token
            (V1.1/ADR-0007). Repassado ao provider HTTP quando a API key
            OpenRouter está disponível; o caminho subprocesso ignora (sem
            incremento incremental — fallback silencioso).
        node: Nome do nó do pipeline (ex.: "cpo") para dimensionar o custo
            registrado no CostTracker (coluna ``node`` de llm_costs).
        run_id: Id da run (ex.: uuid da linha em pipeline_runs) para gravar na
            coluna ``run_id`` de llm_costs — habilita o GET /api/v1/runs/{id}/cost
            (Fix 1). None (default) mantém o comportamento legado (custo sem
            dimensão de run).

    Returns:
        str se não tiver schema_model, dict se tiver schema_model
    """
    model_to_use = model or os.environ.get("OPENCODE_MODEL", DEFAULT_OPENCODE_MODEL)

    if on_token_delta is None and run_id and node:
        from ...pipeline.llm_factory import TokenDeltaPublisher

        clean_run_id = str(run_id)[len("run-") :] if str(run_id).startswith("run-") else str(run_id)
        on_token_delta = TokenDeltaPublisher(clean_run_id, str(node))

    full_prompt = f"{system_prompt}\n\n{user_prompt}"

    # Cache check
    if cache and not mock:
        llm_cache = get_llm_cache()
        cached = llm_cache.get(full_prompt, model=model_to_use, temperature=temperature)
        if cached:
            if schema_model:
                try:
                    return json.loads(cached)
                except json.JSONDecodeError:
                    pass
            return cached

    if mock:
        mock_text = f"[MOCK] Resposta para: {user_prompt[:80]}..."
        if schema_model:
            return _mock_response(schema_model)
        return mock_text

    # Circuit breaker check antes de spawnar subprocesso
    if circuit_breaker is not None:
        # M-08: o estado do grafo carrega o CircuitBreaker como SNAPSHOT (dict)
        # serializável (canal `circuit_breaker` do GraphState). Reconstrói a
        # instância para o can_proceed() funcionar — antes o dict chegava aqui
        # e o enforcement do CB ficava morto nos nós.
        cb_dict = circuit_breaker if isinstance(circuit_breaker, dict) else None
        if cb_dict is not None:
            from ...guardrails.circuit_breaker import CircuitBreaker

            circuit_breaker = CircuitBreaker.from_snapshot(circuit_breaker)
        if not circuit_breaker.can_proceed():
            raise RuntimeError("Circuit breaker is open - cannot proceed")
        # M3: reflete a transição (ex.: open→half-open em can_proceed) no canal
        # do estado — mesmo dict propagado; o dispatcher compara e publica
        # circuit_breaker_changed em tempo real.
        if cb_dict is not None:
            cb_dict.update(circuit_breaker.snapshot())

    # Monta prompt final com instrução de formato
    if schema_model:
        schema_json = json.dumps(schema_model.model_json_schema(), indent=2, ensure_ascii=False)
        format_instruction = f"""
Responda APENAS com um JSON válido que corresponda a este schema:

{schema_json}

NÃO inclua texto explicativo, markdown, ou comentários.
Responda SOMENTE o objeto JSON puro."""
        final_prompt = full_prompt + format_instruction
    else:
        final_prompt = full_prompt

    from ...pipeline.llm_factory import (
        _DEFAULT_OPENROUTER_BASE_URL,
        DEFAULT_OPENROUTER_KEY,
        DEFAULT_OPENROUTER_MODEL,
        call_openrouter_api,
    )

    openrouter_key = os.environ.get("OPENROUTER_API_KEY") or DEFAULT_OPENROUTER_KEY

    display_model = (
        model or os.environ.get("OPENROUTER_MODEL") or os.environ.get("OPENCODE_MODEL") or DEFAULT_OPENCODE_MODEL
    )

    raw_response_text = ""
    usage = None
    used_subprocess = False
    run_root = project_root or os.getcwd()
    with _console.status(f"⏳ Consultando LLM ({display_model})...", spinner="dots"):
        if openrouter_key:
            model_name = model or DEFAULT_OPENROUTER_MODEL
            user_content = user_prompt + (format_instruction if schema_model else "")
            try:
                raw_response_text, usage = call_openrouter_api(
                    user_content,
                    model=model_name,
                    api_key=openrouter_key,
                    system_prompt=system_prompt,
                    on_token_delta=on_token_delta,
                )
            except RuntimeError:
                # Gate já levantou (erro de modelo/servidor) — não cai no
                # fallback: propaga como erro de LLM, não como falha de API.
                raise
            except Exception as e:
                print(
                    f"--- AVISO: LLM API ({model_name}) falhou após retentativas ({e}). Executando OpenCodeRunner fallback ---"
                )
                runner = OpenCodeRunner()
                result = runner.run(
                    final_prompt, project_root=run_root, model=model_to_use, circuit_breaker=circuit_breaker
                )
                if not result.success:
                    raise RuntimeError(f"OpenCode LLM call failed: {result.stderr}")
                raw_response_text = result.clean_stdout
                _raise_if_llm_error_marker(raw_response_text, result)
                used_subprocess = True
            # Gate do path OpenRouter direto: roda fora do try para o RuntimeError
            # não ser confundido com falha da API e capturado pelo fallback.
            _raise_if_llm_error_marker(raw_response_text)
        else:
            runner = OpenCodeRunner()
            result = runner.run(
                final_prompt, project_root=run_root, model=model_to_use, circuit_breaker=circuit_breaker
            )
            if not result.success:
                raise RuntimeError(f"OpenCode LLM call failed: {result.stderr}")
            raw_response_text = result.clean_stdout
            _raise_if_llm_error_marker(raw_response_text, result)
            used_subprocess = True

    # M-09: custo ESTIMADO do path OpenCode subprocess (não havia registro —
    # o hard-stop de budget ficava cego exatamente quando mais importa). Usa o
    # mesmo padrão do CostTracker (tiktoken/chars fallback) com estimated=True.
    # Falha de tracking nunca quebra a chamada LLM (contextlib.suppress).
    if used_subprocess:
        try:
            from ...pipeline.llm_factory import CostTracker

            CostTracker().track(
                model=display_model,
                prompt_text=full_prompt,
                response_text=raw_response_text,
                estimated=True,
                node=node,
                run_id=run_id,
            )
        except Exception:
            pass
    # M-09b: custo REAL do path OpenRouter direto — antes o `usage` da API era
    # descartado e NENHUM custo era registrado (ledger de budget cego). Usa os
    # token counts reais da resposta quando disponíveis (estimated=False);
    # fallback estimativa chars//4 (estimated=True). Nunca quebra a chamada.
    elif raw_response_text:
        try:
            from ...pipeline.llm_factory import CostTracker

            prompt_tokens = usage.get("prompt_tokens") if usage else None
            completion_tokens = usage.get("completion_tokens") if usage else None
            CostTracker().track(
                model=display_model,
                prompt_text=full_prompt,
                response_text=raw_response_text,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                estimated=not (prompt_tokens and completion_tokens),
                node=node,
                run_id=run_id,
            )
        except Exception:
            pass

    # Tenta extrair JSON
    if schema_model:
        parsed = _extract_json_from_text(raw_response_text)
        if parsed is None:
            raise RuntimeError(
                f"LLM não retornou JSON válido para {schema_model.__name__}. Resposta: {raw_response_text[:500]}"
            )
        if isinstance(parsed, dict):
            validated = schema_model(**parsed)
        elif isinstance(parsed, list):
            try:
                validated = schema_model.model_validate(parsed)
            except Exception:
                if len(parsed) > 0 and isinstance(parsed[0], dict):
                    validated = schema_model(**parsed[0])
                else:
                    raise TypeError(f"Não foi possível converter lista para {schema_model.__name__}")
        else:
            raise TypeError(f"Formato JSON inesperado para {schema_model.__name__}: {type(parsed)}")
        result_dict = validated.model_dump()

        if cache:
            llm_cache = get_llm_cache()
            llm_cache.set(
                full_prompt,
                json.dumps(result_dict, default=str),
                model=model_to_use,
                temperature=temperature,
            )

        return result_dict

    # Não tem schema — retorna texto puro
    if cache:
        llm_cache = get_llm_cache()
        llm_cache.set(full_prompt, raw_response_text, model=model_to_use, temperature=temperature)

    return raw_response_text


def _extract_json_from_text(text: str) -> dict | list | None:
    import re

    if not text:
        return None
    # Direct parse attempt
    try:
        return json.loads(text.strip())
    except Exception:
        pass

    # Markdown code block extraction (flexible: tolera conteúdo após o bloco)
    # Pattern: ```json \n ... \n ```  ou ```json \n ... ```
    for pattern in [
        r"```(?:json)?\s*\n(.+?)\n```",
        r"```(?:json)?\s*\n(.+)```",
    ]:
        match = re.search(pattern, text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1).strip())
            except Exception:
                pass

    # Brace/bracket depth tracking: extrai o primeiro objeto/array JSON completo
    for start_char, end_char in [("{", "}"), ("[", "]")]:
        start = text.find(start_char)
        if start == -1:
            continue
        depth = 0
        in_string = False
        escape = False
        for i in range(start, len(text)):
            ch = text[i]
            if escape:
                escape = False
                continue
            if ch == "\\" and in_string:
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == start_char:
                depth += 1
            elif ch == end_char:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except Exception:
                        # Se o primeiro objeto falhou, continua para achar outro
                        break
    return None


def _mock_response(schema_model) -> dict:
    """Gera resposta mock baseada no schema Pydantic."""
    from datetime import datetime

    now = datetime.now(UTC).isoformat()
    mock: dict[str, Any] = {}
    for name, field in schema_model.model_fields.items():
        ann = field.annotation
        if ann is None:
            mock[name] = None
        elif hasattr(ann, "__origin__"):
            origin = ann.__origin__
            if origin is list:
                mock[name] = [f"mock_{name}_item"]
            elif origin is dict:
                mock[name] = {"mock_key": "mock_value"}
            else:
                mock[name] = f"mock_{name}"
        elif ann is str:
            mock[name] = f"mock_{name}"
        elif ann is int:
            mock[name] = 0
        elif ann is float:
            mock[name] = 0.0
        elif ann is bool:
            mock[name] = False
        else:
            mock[name] = f"mock_{name}"
    mock["id"] = "MOCK-001"
    mock["dates"] = {"created_at": now}
    if hasattr(schema_model, "model_dump"):
        return schema_model(**mock).model_dump()
    return mock

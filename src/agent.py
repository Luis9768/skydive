"""Gemini-powered Computer Use agent with fast failover, compound typing, zoom refinement and grid recovery."""

import os
import random
import time
from typing import Callable, Optional

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field, ValidationError

from src import telemetry
from src.models import COORDINATE_ACTIONS, AgentAction, StepRecord
from src.screen import ScreenFrame, annotate_grid_bytes, crop_zoom

DEFAULT_MODEL = "gemini-3.5-flash-lite"
MIN_REQUEST_TIMEOUT_MS = 10_000  # API minimum deadline
ESCALATION_MODEL = "gemini-3.5-flash"
# Order matters: a different fast "lite" pool first (keeps latency low when the primary is
# overloaded), then bigger models. Probed 2026-12-29: 3.1-flash-lite answered in ~0.5s while
# 3.5-flash / 3.6-flash were returning 503 (high demand).
FALLBACK_MODELS = ("gemini-3.1-flash-lite", "gemini-3.5-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite")
REFINE_MODEL = DEFAULT_MODEL
RETRYABLE_CODES = (429, 500, 502, 503, 504)
# Whole-call budget across all fallback models: a slow/overloaded API must not freeze a step
# for a minute (each model could otherwise take the full HTTP timeout).
CALL_BUDGET_SECONDS = 30.0

SYSTEM_PROMPT = """Você é um agente autônomo de controle de computador ("Computer Use") no Windows.
Observe a captura de tela atual, a lista de janelas abertas, os fatos conhecidos sobre este computador, o scratchpad (memória persistente), o objetivo completo do usuário e o histórico recente, e retorne a PRÓXIMA única ação em JSON.

### Elementos da Janela Ativa (UI Automation) — PRIORIDADE MÁXIMA PARA CLIQUES
- Quando o prompt trouxer "Elementos da janela ativa", cada linha é `[id] Tipo 'nome' (x,y)` lida da estrutura real do programa.
- Se o alvo estiver na lista, use `element_id` (e repita o nome em `target_label`): o clique cai no centro EXATO do elemento. Não precisa preencher x/y.
- Use x/y pela imagem só quando o alvo NÃO estiver na lista (ex: tela remota do AnyDesk, imagens, vídeos, canvas).

### Sistema de Coordenadas (0 a 1000)
- `x = 0` esquerda, `x = 1000` direita; `y = 0` topo, `y = 1000` base.
- Preencha `target_label` com o rótulo/texto exato do elemento alvo e mire no **centro geométrico** dele.
- Marque `small_target = true` para alvos pequenos (ícones, X de fechar, botões minúsculos, itens de lista apertados): um zoom de refino corrige a mira antes do clique.
- Se a imagem tiver uma grade vermelha numerada (modo de recuperação), use os números da grade para corrigir a mira.

### Ações Determinísticas (PREFIRA SEMPRE às de mouse!)
0. **Abrir aplicativo/pasta/site**: use `open_app` com o nome em `text` (ex: "Calculadora", "AnyDesk", "Excel", "Downloads"). É instantâneo; NÃO navegue pelo Menu Iniciar nem procure ícones na Área de Trabalho para abrir apps.
1. **Volume**: use `set_volume` com `volume_percent` exato (ex: 25) ou `set_mute`. NUNCA clique ou arraste sliders/barras de volume.
2. **Janelas**: use `focus_window`, `minimize_window` e `maximize_window` com `window_title` (ou nome do processo como `"chrome.exe"`) em vez de botões de janela.
3. **Atalhos de teclado** (`hotkey`) são mais confiáveis que cliques: nova aba `ctrl+t`, fechar aba `ctrl+w`, barra de endereço `ctrl+l`, play/pause no YouTube `k` ou `space`, tela cheia `f`, busca na página `ctrl+f`.
4. **Digite direto em campos com `type` + `(x, y)`**: clique + texto (+ `clear_before_typing` / `press_enter`) em UM passo.

### Tarefas Longas, Memória e Apps Web
1. Avalie o passo anterior em `previous_step_eval` (`success`, `failed`, `uncertain`).
2. Use `scratchpad_note` para guardar códigos lidos na tela, caminhos ou etapas concluídas.
3. Use `learned_fact` para registrar UMA descoberta reutilizável sobre este computador (onde fica algo, qual atalho funciona). Só fatos verificados na tela.
4. Verifique abas e janelas já abertas (ex: WhatsApp Web no Chrome/Edge) antes de abrir algo novo.
5. Só retorne `done` quando TODAS as partes do objetivo estiverem concluídas e VERIFICADAS na tela. Antes de `done`, confira se o resultado visível está CORRETO (ex: 12 + 30 deve mostrar 42); se estiver errado, corrija (ex: limpe com `esc` e refaça). Seja honesto no `summary`.
6. `press_enter` só quando o campo realmente precisa de Enter (busca, formulário). Em calculadoras, `=` já calcula e Enter repetiria a conta.

### Segurança
- Marque `is_irreversible = true` apenas para ações destrutivas/irreversíveis (excluir arquivos, enviar e-mails/mensagens, confirmar compras, fechar sem salvar).
- `pixels alterados` mede quanto da tela mudou: mudanças pequenas (ex: 0.10%) podem ser um sucesso (um dígito, um ícone). Confirme olhando a tela; só com ALERTA de tela sem mudança troque de estratégia (atalho, focus_window, outro alvo).
- Para digitar uma sequência (ex: '12+30=' na Calculadora) use `type`, não `hotkey`.
"""

REFINE_PROMPT = """A imagem é uma AMPLIAÇÃO de uma pequena região da tela.
Alvo procurado: "{label}".
Se o alvo estiver visível nesta imagem, retorne `found=true` e o ponto CENTRAL dele em coordenadas
normalizadas 0..1000 DESTA imagem ampliada (x=0 esquerda, y=0 topo). Se não estiver visível, `found=false`."""


class RefinedPoint(BaseModel):
    found: bool = Field(description="True se o alvo está visível na ampliação.")
    x: Optional[int] = Field(default=None, ge=0, le=1000)
    y: Optional[int] = Field(default=None, ge=0, le=1000)


class ComputerUseAgent:
    """Manages Gemini API calls with instant failover, scratchpad, zoom refinement and history."""

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: Optional[str] = None,
        max_history: int = 12,
        request_timeout_ms: int = 12_000,
        client: Optional[genai.Client] = None,
    ) -> None:
        self.client = client or self.create_client(api_key, request_timeout_ms)
        self.model = model
        self._working_model: Optional[str] = None  # fallback that answered while primary failed
        self.max_history = max_history
        self.history: list[StepRecord] = []
        self.scratchpad: list[str] = []
        self.learned_facts: list[str] = []

    @staticmethod
    def create_client(api_key: Optional[str] = None, request_timeout_ms: int = 12_000) -> genai.Client:
        """Build a Gemini client (reusable across tasks to skip connection setup)."""
        resolved_key = api_key or os.getenv("GEMINI_API_KEY")
        if not resolved_key:
            raise ValueError(
                "GEMINI_API_KEY não encontrada. Configure no arquivo .env ou variável de ambiente."
            )
        # The API rejects (400) any deadline under 10s: never go below that.
        request_timeout_ms = max(MIN_REQUEST_TIMEOUT_MS, request_timeout_ms)
        # SDK retries disabled: our own loop switches model immediately on 5xx/429.
        return genai.Client(
            api_key=resolved_key,
            http_options=types.HttpOptions(
                timeout=request_timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def reset(self) -> None:
        """Clear step history, scratchpad and learned facts for a new task (client is reused)."""
        self.history.clear()
        self.scratchpad.clear()
        self.learned_facts.clear()

    def record_step(
        self,
        step_number: int,
        action: AgentAction,
        executed: bool,
        note: str = "",
        visual_diff_pct: Optional[float] = None,
    ) -> None:
        """Append an executed/skipped step and persist any scratchpad note / learned fact."""
        if action.scratchpad_note:
            cleaned = action.scratchpad_note.strip()
            if cleaned and (not self.scratchpad or self.scratchpad[-1] != cleaned):
                self.scratchpad.append(cleaned)
        if executed and action.learned_fact:
            fact = action.learned_fact.strip()
            if fact and fact not in self.learned_facts:
                self.learned_facts.append(fact)
        self.history.append(
            StepRecord(
                step_number=step_number,
                action=action,
                executed=executed,
                note=note,
                visual_diff_pct=visual_diff_pct,
            )
        )

    def _format_scratchpad(self) -> str:
        if not self.scratchpad:
            return "Nenhuma anotação persistente ainda."
        return "\n".join(f"- {note}" for note in self.scratchpad[-15:])

    def _format_history(self) -> str:
        if not self.history:
            return "Nenhum passo executado ainda."
        recent = self.history[-self.max_history :]
        lines: list[str] = []
        for item in recent:
            act = item.action
            coords = f" ({act.x}, {act.y})" if act.x is not None and act.y is not None else ""
            detail = ""
            if act.text:
                detail = f" text={act.text!r}"
            elif act.keys:
                detail = f" keys={act.keys}"
            elif act.window_title:
                detail = f" window={act.window_title!r}"
            elif act.scroll_amount is not None and act.action == "scroll":
                detail = f" amount={act.scroll_amount}"
            elif act.volume_percent is not None:
                detail = f" volume={act.volume_percent}%"
            if act.element_id is not None:
                detail += f" elemento=#{act.element_id}"
            if act.target_label:
                detail += f" alvo={act.target_label!r}"
            diff_info = (
                f" | pixels alterados={item.visual_diff_pct:.2f}%"
                if item.visual_diff_pct is not None
                else ""
            )
            status = "EXECUTADO" if item.executed else "PULADO"
            lines.append(
                f"- Passo {item.step_number} [{status}]: {act.action}{coords}{detail} | "
                f"Motivo: {act.thought} | Resultado: {item.note}{diff_info}"
            )
        return "\n".join(lines)

    def _build_config(
        self,
        thinking_level: Optional[types.ThinkingLevel],
        schema: type[BaseModel] = AgentAction,
        system_instruction: Optional[str] = SYSTEM_PROMPT,
    ) -> types.GenerateContentConfig:
        thinking_cfg = (
            types.ThinkingConfig(thinking_level=thinking_level)
            if thinking_level is not None
            else None
        )
        return types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.0,
            thinking_config=thinking_cfg,
        )

    def _note_working(self, model: str, candidates: list[str]) -> None:
        if model != candidates[0] or self._working_model:
            self._working_model = model if model != self.model else None

    def _generate_structured(
        self,
        candidates: list[str],
        contents: list[object],
        schema: type[BaseModel],
        system_instruction: Optional[str],
        check_abort: Optional[Callable[[], None]] = None,
        source: str = "visao",
    ) -> BaseModel:
        """Try each model once (fast failover). Per model:
        - MINIMAL thinking first; a 400 about thinking retries the SAME model once without it;
        - an invalid/empty JSON retries the same model once;
        - 429/5xx/timeouts jump straight to the next model (one short backoff only on 429).
        """
        last_exc: Optional[Exception] = None
        slept_for_429 = False
        deadline = time.monotonic() + CALL_BUDGET_SECONDS
        for candidate_model in candidates:
            if last_exc is not None and time.monotonic() >= deadline:
                break  # budget exhausted: report the last error instead of trying more models
            level: Optional[types.ThinkingLevel] = types.ThinkingLevel.MINIMAL
            parse_retry_used = False
            thinking_retry_used = False
            while True:
                if check_abort is not None:
                    check_abort()
                t_call = time.perf_counter()
                response = None
                try:
                    response = self.client.models.generate_content(
                        model=candidate_model,
                        contents=contents,
                        config=self._build_config(level, schema, system_instruction),
                    )
                    if response.parsed is not None and isinstance(response.parsed, schema):
                        parsed_ok = response.parsed
                    elif response.text:
                        parsed_ok = schema.model_validate_json(response.text)
                    else:
                        raise ValueError("O Gemini retornou uma resposta vazia.")
                    telemetry.record_call(
                        source, candidate_model, True, (time.perf_counter() - t_call) * 1000,
                        getattr(response, "usage_metadata", None),
                    )
                    self._note_working(candidate_model, candidates)
                    return parsed_ok
                except (ValidationError, ValueError) as exc:
                    telemetry.record_call(
                        source, candidate_model, False, (time.perf_counter() - t_call) * 1000,
                        getattr(response, "usage_metadata", None), "json",
                    )
                    last_exc = exc
                    if not parse_retry_used:
                        parse_retry_used = True
                        continue
                    break  # next model
                except errors.APIError as exc:
                    last_exc = exc
                    code = getattr(exc, "code", None)
                    telemetry.record_call(
                        source, candidate_model, False, (time.perf_counter() - t_call) * 1000, None, str(code)
                    )
                    if code == 400 and level is not None and not thinking_retry_used:
                        thinking_retry_used = True
                        level = None
                        continue
                    if code in RETRYABLE_CODES or code == 404:  # 404: model id unavailable
                        if code == 429 and not slept_for_429:
                            slept_for_429 = True
                            time.sleep(0.4 + random.uniform(0.0, 0.3))
                        break  # instant failover to next model
                    raise
                except Exception as exc:  # network timeouts, connection resets
                    telemetry.record_call(
                        source, candidate_model, False, (time.perf_counter() - t_call) * 1000, None,
                        "timeout" if "timed out" in str(exc).lower() else type(exc).__name__,
                    )
                    last_exc = exc
                    break
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Falha ao consultar o modelo Gemini.")

    def next_action(
        self,
        goal: str,
        frame: ScreenFrame,
        step_number: int,
        max_steps: int,
        window_context: str = "",
        escalate: bool = False,
        memory_tips: Optional[list[str]] = None,
        known_facts: Optional[list[str]] = None,
        check_abort: Optional[Callable[[], None]] = None,
        ui_elements: str = "",
    ) -> AgentAction:
        """Send screenshot (with optional grid on escalation) and context to Gemini."""
        stagnation_hint = (
            "\nALERTA DE ESTAGNAÇÃO: Os últimos passos não mudaram a tela. "
            "Use a grade vermelha para ajustar a mira ou mude de estratégia (focus_window / atalho).\n"
            if escalate
            else ""
        )
        facts_block = (
            "Fatos conhecidos sobre este computador:\n"
            + "\n".join(f"- {f}" for f in known_facts)
            + "\n"
            if known_facts
            else ""
        )
        tips_block = (
            "Tarefas parecidas já concluídas:\n"
            + "\n".join(f"- {t}" for t in memory_tips)
            + "\n"
            if memory_tips
            else ""
        )
        prompt_text = (
            f"Objetivo completo: {goal}\n"
            f"Passo: {step_number}/{max_steps} | Tela: {frame.width}x{frame.height}\n"
            f"{window_context}\n"
            f"{facts_block}"
            f"{tips_block}"
            + (f"Elementos da janela ativa (use element_id):\n{ui_elements}\n" if ui_elements else "")
            + f"Scratchpad:\n{self._format_scratchpad()}\n"
            f"Histórico recente:\n{self._format_history()}\n"
            f"{stagnation_hint}"
            "Retorne a próxima ação em JSON."
        )

        payload_bytes = annotate_grid_bytes(frame) if escalate else frame.image_bytes
        image_part = types.Part.from_bytes(data=payload_bytes, mime_type="image/jpeg")

        primary = ESCALATION_MODEL if escalate and self.model == DEFAULT_MODEL else self.model
        candidates = [primary] + [m for m in FALLBACK_MODELS if m != primary]
        # Google overload is bursty: once a fallback answered, keep using it for this task
        # instead of paying the failing primary's error/latency on every single step.
        if self._working_model and self._working_model in candidates and not escalate:
            candidates.remove(self._working_model)
            candidates.insert(0, self._working_model)
        result = self._generate_structured(
            candidates, [prompt_text, image_part], AgentAction, SYSTEM_PROMPT, check_abort
        )
        assert isinstance(result, AgentAction)
        return result

    @staticmethod
    def should_refine(action: AgentAction, escalate: bool) -> bool:
        """Conditional zoom: only for coordinate actions on small/hard targets or when stuck.

        Never for element_id clicks: UI Automation bounds are already exact.
        """
        if action.element_id is not None:
            return False
        has_point = action.x is not None and action.y is not None
        is_pointing = action.action in COORDINATE_ACTIONS or (action.action == "type" and has_point)
        return bool(has_point and is_pointing and action.target_label and (action.small_target or escalate))

    def refine_target(
        self,
        action: AgentAction,
        frame: ScreenFrame,
        check_abort: Optional[Callable[[], None]] = None,
    ) -> AgentAction:
        """Crop+zoom around the predicted point and re-ground the target; returns a corrected copy.

        Falls back to the original action on any error or if the target is not found.
        """
        if action.x is None or action.y is None or not action.target_label:
            return action
        try:
            zoom = crop_zoom(frame, action.x, action.y)
            if zoom is None:
                return action
            image_bytes, (left_n, top_n, width_n, height_n) = zoom
            prompt = REFINE_PROMPT.format(label=action.target_label)
            part = types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")
            candidates = [REFINE_MODEL] + [m for m in FALLBACK_MODELS if m != REFINE_MODEL]
            point = self._generate_structured(
                candidates[:2], [prompt, part], RefinedPoint, None, check_abort, source="zoom"
            )
            assert isinstance(point, RefinedPoint)
            if not point.found or point.x is None or point.y is None:
                return action
            new_x = round(left_n + point.x / 1000.0 * width_n)
            new_y = round(top_n + point.y / 1000.0 * height_n)
            return action.model_copy(
                update={"x": max(0, min(1000, new_x)), "y": max(0, min(1000, new_y))}
            )
        except Exception:
            if check_abort is not None:
                check_abort()
            return action

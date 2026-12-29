"""Pydantic schemas for structured Computer Use actions, step history, and results."""

from typing import Literal, Optional
from pydantic import BaseModel, Field, model_validator

ActionType = Literal[
    "click",
    "double_click",
    "right_click",
    "type",
    "hotkey",
    "scroll",
    "wait",
    "focus_window",
    "minimize_window",
    "maximize_window",
    "set_volume",
    "set_mute",
    "open_app",
    "done",
]

COORDINATE_ACTIONS = {"click", "double_click", "right_click"}
WINDOW_ACTIONS = {"focus_window", "minimize_window", "maximize_window"}


class AgentAction(BaseModel):
    """Structured action returned by Gemini for the next desktop step."""

    previous_step_eval: Optional[Literal["success", "failed", "uncertain"]] = Field(
        default=None,
        description=(
            "Autoavaliação do passo anterior com base na tela atual: "
            "'success', 'failed' ou 'uncertain' (null no passo 1)."
        ),
    )
    thought: str = Field(
        description=(
            "Raciocínio curto citando o texto/ícone exato do alvo na tela, "
            "por que escolheu esta ação e o que espera acontecer."
        )
    )
    action: ActionType = Field(
        description=(
            "Tipo de ação: click, double_click, right_click, type, hotkey, "
            "scroll, wait, focus_window, minimize_window, maximize_window, "
            "set_volume (volume exato, NUNCA arraste/clique em sliders de volume), set_mute, "
            "open_app (abre app/pasta/site instantaneamente pelo nome) ou done."
        )
    )
    element_id: Optional[int] = Field(
        default=None,
        description=(
            "Número [id] de um elemento da lista 'Elementos da janela ativa'. PREFIRA isto a x/y "
            "para click/double_click/right_click/type: o clique vai no centro exato do elemento."
        ),
    )
    target_label: Optional[str] = Field(
        default=None,
        description=(
            "Texto/ícone exato do elemento alvo quando a ação usa (x, y), ex: 'Botão Enviar', "
            "'ícone de lupa'. Usado para refinar a mira com zoom."
        ),
    )
    small_target: bool = Field(
        default=False,
        description=(
            "True se o alvo for pequeno ou de difícil precisão (ícone, botão minúsculo, item de "
            "lista apertado, X de fechar). Ativa um zoom de refino antes de clicar."
        ),
    )
    x: Optional[int] = Field(
        default=None,
        ge=0,
        le=1000,
        description="Coordenada X normalizada (0..1000). Opcional em 'type' para clicar no campo antes de digitar.",
    )
    y: Optional[int] = Field(
        default=None,
        ge=0,
        le=1000,
        description="Coordenada Y normalizada (0..1000). Opcional em 'type' para clicar no campo antes de digitar.",
    )
    text: Optional[str] = Field(
        default=None,
        description=(
            "Texto exato a ser digitado quando action == 'type'; ou nome do app/pasta/site "
            "quando action == 'open_app' (ex: 'Calculadora', 'AnyDesk', 'Excel')."
        ),
    )
    clear_before_typing: bool = Field(
        default=False,
        description="Se true e action == 'type', limpa o campo (Ctrl+A + Backspace) antes de digitar.",
    )
    press_enter: bool = Field(
        default=False,
        description="Se true e action == 'type', pressiona Enter logo após digitar o texto.",
    )
    keys: Optional[list[str]] = Field(
        default=None,
        description=(
            "Lista de teclas para atalho quando action == 'hotkey', "
            "ex: ['ctrl', 'c'], ['alt', 'tab'], ['win'], ['enter']."
        ),
    )
    window_title: Optional[str] = Field(
        default=None,
        description=(
            "Título parcial ou nome do processo da janela (ex: 'AnyDesk', 'Chrome', 'chrome.exe') "
            "quando action for focus_window, minimize_window ou maximize_window."
        ),
    )
    scroll_amount: Optional[int] = Field(
        default=None,
        description=(
            "Cliques da roda do mouse quando action == 'scroll' (1 clique ~ 100px). "
            "Negativo desce, positivo sobe. -7 = cerca de uma tela; -3 = um pouco; -15 = bastante."
        ),
    )
    volume_percent: Optional[int] = Field(
        default=None,
        ge=0,
        le=100,
        description="Volume exato (0..100) quando action == 'set_volume'.",
    )
    mute_on: Optional[bool] = Field(
        default=None,
        description="True para mudo, False para reativar o som, quando action == 'set_mute'.",
    )
    wait_seconds: Optional[float] = Field(
        default=None,
        ge=0.1,
        le=30.0,
        description="Segundos para aguardar quando action == 'wait'.",
    )
    scratchpad_note: Optional[str] = Field(
        default=None,
        description=(
            "Anotação curta persistente (ex: código lido na tela, caminho de pasta, etapa concluída) "
            "que você precisa lembrar nos próximos passos."
        ),
    )
    learned_fact: Optional[str] = Field(
        default=None,
        description=(
            "Fato curto e REUTILIZÁVEL que você descobriu sobre ESTE computador e que ajudaria em "
            "tarefas futuras (ex: 'O VonixPhone abre pelo atalho da Área de Trabalho', 'No Chrome, "
            "o perfil Pessoal é o 2º da tela de perfis'). Não repita fatos já conhecidos."
        ),
    )
    is_irreversible: bool = Field(
        default=False,
        description=(
            "True se a ação for potencialmente irreversível ou destrutiva "
            "(ex: excluir arquivo, enviar e-mail/mensagem, confirmar compra, fechar sem salvar)."
        ),
    )
    summary: Optional[str] = Field(
        default=None,
        description="Resumo final do que foi realizado quando action == 'done'.",
    )

    @model_validator(mode="after")
    def validate_action_fields(self) -> "AgentAction":
        """Ensure required parameters are present for the selected action type."""
        has_point = self.x is not None and self.y is not None
        if self.action in COORDINATE_ACTIONS and not has_point and self.element_id is None:
            raise ValueError(
                f"Action '{self.action}' requires 'element_id' or both 'x' and 'y' coordinates."
            )
        if self.action == "type" and not self.text:
            raise ValueError("Action 'type' requires non-empty 'text'.")
        if self.action == "hotkey" and not self.keys:
            raise ValueError("Action 'hotkey' requires a non-empty 'keys' list.")
        if self.action in WINDOW_ACTIONS and not (self.window_title and self.window_title.strip()):
            raise ValueError(f"Action '{self.action}' requires non-empty 'window_title'.")
        if self.action == "open_app" and not (self.text and self.text.strip()):
            raise ValueError("Action 'open_app' requires the app name in 'text'.")
        if self.action == "set_volume" and self.volume_percent is None:
            raise ValueError("Action 'set_volume' requires 'volume_percent' (0..100).")
        if self.action == "set_mute" and self.mute_on is None:
            self.mute_on = True
        if self.action == "scroll" and self.scroll_amount is None:
            self.scroll_amount = -7
        if self.action == "wait" and self.wait_seconds is None:
            self.wait_seconds = 1.5
        return self


class StepRecord(BaseModel):
    """Record of a single step in the autonomous execution loop."""

    step_number: int
    action: AgentAction
    executed: bool
    note: str = ""
    visual_diff_pct: Optional[float] = None


class TaskRunResult(BaseModel):
    """Structured summary returned by a completed or stopped GUI task loop."""

    exit_code: int
    success: bool
    steps_used: int
    summary: str
    last_thought: str = ""

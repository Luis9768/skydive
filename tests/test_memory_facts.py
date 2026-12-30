"""Screen-specific 'facts' (element numbers, pixels, spreadsheet rows) are never kept or used."""
from pathlib import Path

from src.memory import EpisodicMemory, is_volatile_fact, scrub_volatile


def test_volatile_facts_are_recognised() -> None:
    assert is_volatile_fact("O campo de pesquisa do YouTube pode ser acessado pelo elemento 22.")
    assert is_volatile_fact("A barra de pesquisa (element_id 23) aceita digitação.")
    assert is_volatile_fact("O perfil no seletor pode ser acessado pelo elemento com ID 13.")
    assert is_volatile_fact("As abas ficam por volta de y=26.")
    assert is_volatile_fact("A pessoa X está na linha 39.")
    assert not is_volatile_fact("No Gmail, clicar no assunto do e-mail abre a mensagem.")
    assert not is_volatile_fact("Pressionar a tecla Win abre o menu Iniciar.")
    assert scrub_volatile("clicar no campo de pesquisa (elemento 28), digitar 'Ana'") == (
        "clicar no campo de pesquisa, digitar 'Ana'"
    )


def test_memory_never_stores_or_returns_volatile_facts(tmp_path: Path) -> None:
    m = EpisodicMemory(tmp_path / "m.db")
    m.save_facts(["O botão Entrar é o elemento 24.", "No Gmail, clicar no assunto abre a mensagem."], "g")
    assert m.top_facts(10) == ["No Gmail, clicar no assunto abre a mensagem."]
    assert m.retrieve_facts("gmail botão entrar elemento") == ["No Gmail, clicar no assunto abre a mensagem."]
    m.save_episode("No WhatsApp, clicar no campo (elemento 28) e digitar Ana", "ok", [])
    tips = m.retrieve_relevant("whatsapp campo digitar")
    assert tips and "elemento" not in tips[0]

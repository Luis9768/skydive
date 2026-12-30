"""search_on_site: one tab, YouTube through its own search box, address as the safety net."""

from typing import Any

import pytest

import src.site_search as ss


def test_titles_are_read_like_a_person_would() -> None:
    t = ss.page_title("(8521) música telefone mudo - YouTube - Google Chrome")
    assert t == "musica telefone mudo youtube"
    assert ss.on_site("youtube", t) and ss.shows_results("youtube", t, "Música telefone mudo")
    assert ss.on_site("youtube", ss.page_title("YouTube - Google Chrome"))
    assert not ss.on_site("gmail", ss.page_title("Tutorial do Gmail - YouTube - Google Chrome"))
    assert ss.is_blank(ss.page_title("Nova guia - Google Chrome"))
    assert not ss.shows_results("youtube", ss.page_title("música telefone mudo - Pesquisa Google - Google Chrome"), "música telefone mudo")


class FakeBrowser:
    """Tracks tabs: browser_navigate and the typed search change the title like Chrome would."""

    def __init__(self, titles: list[str], box_works: bool = True) -> None:
        self.tabs = titles
        self.box_works = box_works
        self.keys: list[str] = []
        self.pasted: list[str] = []

    @property
    def title(self) -> str:
        return self.tabs[-1] + " - Google Chrome"

    # site in the tab title -> (home title, its search box name, title after a search)
    SITES = {
        "YouTube": ("YouTube", "Pesquisar", "{q} - YouTube"),
        "Gmail": ("Caixa de entrada - Gmail", "Pesquisar e-mails", "Resultados da pesquisa - Gmail"),
        "Google": ("Google", "Pesquisar", "{q} - Pesquisa Google"),
    }

    def site(self) -> str:
        t = self.tabs[-1]
        if t.endswith("YouTube"):
            return "YouTube"
        if t.endswith("Gmail"):
            return "Gmail"
        return "Google" if t == "Google" or t.endswith("Pesquisa Google") else ""

    def navigate(self, url: str, new_tab: bool = True) -> str:
        homes = {"https://www.youtube.com/": "YouTube", "https://mail.google.com/": "Caixa de entrada - Gmail",
                 "https://www.google.com/": "Google"}
        title = homes.get(url)
        if title is None:  # a search address
            title = "Pesquisa - Gmail" if "mail.google" in url else "resultado do endereço - YouTube"
        if new_tab:
            self.tabs.append(title)
        else:
            self.tabs[-1] = title
        return "ok"

    omnibox_focused = False
    show_box = True

    def elements(self) -> list:
        from src.ui_tree import UIElement

        els = [UIElement(1, "Barra de endereço e de pesquisa", "Campo de texto", 176, 61, 891, 85, focused=self.omnibox_focused)]
        if self.show_box and self.site():
            els.append(UIElement(2, self.SITES[self.site()][1], "Lista suspensa", 296, 113, 641, 137))
        return els

    def press(self, key: str) -> None:
        self.keys.append(key)
        typed_in_page = "click" in self.keys or "divide" in self.keys
        if key == "enter" and self.box_works and typed_in_page and self.site():
            self.tabs[-1] = self.SITES[self.site()][2].format(q=self.pasted[-1])


@pytest.fixture
def browser(monkeypatch):  # noqa: ANN001, ANN201
    def make(titles: list[str], box_works: bool = True) -> FakeBrowser:
        fb = FakeBrowser(titles, box_works)
        monkeypatch.setattr(ss, "find_window", lambda q: object())
        monkeypatch.setattr(ss, "activate_window", lambda w: True)
        monkeypatch.setattr(ss, "get_active_window_title", lambda: fb.title)
        monkeypatch.setattr(ss, "_browser_in_front", lambda: True)
        monkeypatch.setattr(ss, "browser_navigate", fb.navigate)
        monkeypatch.setattr(ss.pyautogui, "press", fb.press)
        monkeypatch.setattr(ss.pyautogui, "hotkey", lambda *k: fb.keys.append("+".join(k)))
        monkeypatch.setattr(ss, "_paste", lambda text: fb.pasted.append(text))
        monkeypatch.setattr(ss, "get_foreground_hwnd", lambda: 1)
        monkeypatch.setattr(ss, "read_window_elements", lambda *a, **k: fb.elements())
        monkeypatch.setattr(ss.pyautogui, "click", lambda x, y: fb.keys.append("click"))
        monkeypatch.setattr(ss.time, "sleep", lambda s: None)
        clock = [0.0]
        def tick() -> float:
            clock[0] += 0.5
            return clock[0]
        monkeypatch.setattr(ss.time, "monotonic", tick)
        return fb

    return make


def test_youtube_tab_already_open_is_reused_and_searched_by_the_box(browser: Any) -> None:
    fb = browser(["(8521) YouTube"])
    msg = ss.search_on_site("youtube", "música telefone mudo")
    assert fb.tabs == ["telefone mudo - YouTube"]  # one tab, searched in place, no filler word
    assert fb.keys[0] == "click" and fb.pasted == ["telefone mudo"]
    assert "caixa de busca" in msg and "nesta guia" in msg


def test_other_page_opens_youtube_in_one_new_tab_then_types(browser: Any) -> None:
    fb = browser(["Caixa de entrada - Gmail"])
    ss.search_on_site("youtube", "receita de bolo")
    assert fb.tabs == ["Caixa de entrada - Gmail", "receita de bolo - YouTube"]


def test_empty_new_tab_is_used_instead_of_opening_another(browser: Any) -> None:
    fb = browser(["Nova guia"])
    ss.search_on_site("YouTube", "receita de bolo")
    assert fb.tabs == ["receita de bolo - YouTube"]


def test_when_the_box_does_not_respond_the_same_tab_goes_by_address(browser: Any) -> None:
    fb = browser(["YouTube"], box_works=False)
    msg = ss.search_on_site("youtube", "receita de bolo")
    assert fb.tabs == ["resultado do endereço - YouTube"]  # still one tab
    assert "endereço" in msg


def test_gmail_is_searched_in_its_own_box_in_the_open_tab(browser: Any) -> None:
    fb = browser(["Caixa de entrada (3) - Gmail"])  # the account on screen, not /u/0 of an address
    msg = ss.search_on_site("e-mail", "from:Ana contrato")
    assert fb.tabs == ["Resultados da pesquisa - Gmail"] and fb.keys[0] == "click"
    assert fb.pasted == ["from:Ana contrato"] and "caixa de busca" in msg


def test_any_site_opens_its_home_then_uses_its_box(browser: Any) -> None:
    fb = browser(["Nova guia"])
    ss.search_on_site("google", "previsão do tempo")
    assert fb.tabs == ["previsão do tempo - Pesquisa Google"] and fb.keys[0] == "click"


def test_site_without_a_search_box_goes_by_address_in_the_same_tab(browser: Any) -> None:
    fb = browser(["Caixa de entrada - Gmail"])
    fb.show_box = False  # no box on the page (and no shortcut key for Gmail): never type blind
    msg = ss.search_on_site("gmail", "boleto")
    assert fb.tabs == ["Pesquisa - Gmail"] and "click" not in fb.keys and fb.pasted == []
    assert "endereço" in msg


def test_without_the_box_the_keypad_shortcut_is_used(browser: Any) -> None:
    fb = browser(["YouTube"])
    fb.show_box = False
    ss.search_on_site("youtube", "receita de bolo")
    assert "divide" in fb.keys and fb.tabs == ["receita de bolo - YouTube"]


def test_never_types_a_shortcut_into_the_address_bar(browser: Any) -> None:
    fb = browser(["YouTube"])
    fb.show_box, fb.omnibox_focused = False, True
    msg = ss.search_on_site("youtube", "receita de bolo")
    assert "divide" not in fb.keys and fb.tabs == ["resultado do endereço - YouTube"] and "endereço" in msg



def test_youtube_query_drops_filler_words_only() -> None:
    assert ss.clean_query("youtube", "música MC Kadu") == "MC Kadu"
    assert ss.clean_query("youtube", "vídeo de piada") == "de piada"
    assert ss.clean_query("youtube", "música") == "música"  # nothing else: keep as said
    assert ss.clean_query("google", "música MC Kadu") == "música MC Kadu"


def _links(*names: str):  # noqa: ANN202
    from src.ui_tree import UIElement

    return [UIElement(i, n, "Link", 600, 200 + 60 * i, 960, 240 + 60 * i) for i, n in enumerate(names)]


def test_first_video_skips_artist_card_channel_and_other_artists() -> None:
    page = _links(  # real names Chrome gave for a 'MC Kadu' search (artist card on top)
        "Mc Kadu", "Ver canal", "Mix", "YouTube Music",
        "O AMOR NÃO PAGA AS CONTAS - MC Lele JP, Ryan SP, Meno K (DJ Oreia) 5 minutos e 58 segundos",
        "START FUNK",
        "MC KADU - BONDE DO 7 - DJ GLENNER 2 minutos e 40 segundos",
        "Acessar o canal MC Kadu Oficial",
    )
    assert ss.first_video(page, "MC Kadu").name.startswith("MC KADU - BONDE DO 7")


def test_first_video_list_layout_and_no_match() -> None:
    page = _links(
        "MOSTRA ESSES PEITO NO TETO SOLAR - MC Ryan SP, MC Meno K 7 minutos e 2 segundos",
        "Acessar o canal SEGUE O FUNK",
        "Patrocinado MC Ryan SP ao vivo 1 minuto",
    )
    assert ss.first_video(page, "música mais recente MC Ryan SP").name.startswith("MOSTRA ESSES")
    assert ss.first_video(page, "receita de bolo") is None  # old page / nothing matching: vision decides
    assert ss.first_video(_links("MC Ryan SP", "Ver canal"), "MC Ryan SP") is None  # card only

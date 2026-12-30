"""Search inside a site in ONE browser tab, the way a person would.

- The tab already on that site (or an empty new tab) is reused; a new tab only when neither exists.
- YouTube is searched through its own search box, like a person: the box is found with UI
  Automation (Chrome exposes it as "Pesquisar"), clicked, the text pasted, Enter. Clicking
  works with any keyboard layout and wherever the cursor was (address bar included); the
  site's "/" shortcut is only a backup (sent from the numeric keypad: on ABNT2 the normal "/"
  is AltGr+Q, which the site ignores).
- Every typed search is checked through the tab title. If it did not take, the same search
  is opened through the site's search address in the same tab, so the request never fails
  silently and never leaves a second tab behind.
- Other sites (Gmail, Drive, Maps...) go straight to their search address, also in one tab.
"""

import platform
import re
import time
import unicodedata
import webbrowser
from typing import Callable, Optional

import pyautogui
import pyperclip

from src.app_launcher import _browser_in_front, browser_navigate, search_url, site_key
from src.ui_tree import UIElement, read_window_elements
from src.window import activate_window, find_window, get_active_window_title, get_foreground_hwnd

# Page title endings that mean "this tab is on that site" (title minus " - Google Chrome").
SITE_TITLES: dict[str, tuple[str, ...]] = {
    "youtube": ("youtube",),
    "gmail": ("gmail",),
    "drive": ("google drive",),
    "maps": ("google maps",),
    "google": ("pesquisa google", "google search", "google"),
    "imagens": ("pesquisa google", "google search", "google imagens", "google images"),
}
SITE_HOMES = {"youtube": "https://www.youtube.com/"}
TYPED_SEARCH_KEY = {"youtube": "divide"}  # backup: keypad "/" puts the cursor in the search box
SEARCH_BOX_NAMES = {"youtube": ("pesquisar", "search")}
_BOX_TYPES = {"lista suspensa", "campo de texto", "combobox", "edit"}
_ADDRESS_BAR = ("endereco", "address")
_BLANK_TITLES = {"nova guia", "nova aba", "new tab", "sem titulo", "untitled"}
_BROWSER_SUFFIX = re.compile(r"\s+[-–]\s+(google chrome|microsoft\u200b? edge|chromium)(\s+[-–].*)?$", re.I)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", text.lower())).strip()


def page_title(window_title: Optional[str] = None) -> str:
    """'(8521) música - YouTube - Google Chrome' -> 'musica youtube' style comparable text."""
    raw = get_active_window_title() if window_title is None else window_title
    raw = _BROWSER_SUFFIX.sub("", raw or "")
    raw = re.sub(r"^\(\d+\+?\)\s*", "", raw)  # unread/notification counter
    return _norm(raw)


def on_site(key: str, title: str) -> bool:
    return any(title == t or title.endswith(" " + t) for t in (_norm(x) for x in SITE_TITLES.get(key, ())))


def is_blank(title: str) -> bool:
    return title in _BLANK_TITLES or title == ""


def shows_results(key: str, title: str, query: str) -> bool:
    """YouTube results tab is titled '<query> - YouTube'."""
    words = [w for w in _norm(query).split() if len(w) >= 2]
    return on_site(key, title) and bool(words) and all(w in title.split() for w in words)


def _wait(cond: Callable[[], bool], timeout: float, step: float = 0.2) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def _paste(text: str) -> None:
    mod = "command" if platform.system() == "Darwin" else "ctrl"
    try:
        previous: Optional[str] = pyperclip.paste()
    except Exception:
        previous = None
    pyperclip.copy(text)
    time.sleep(0.03)
    pyautogui.hotkey(mod, "v")
    if previous is not None:
        time.sleep(0.1)
        try:
            pyperclip.copy(previous)
        except Exception:
            pass


def _find_box(key: str, timeout: float = 3.0) -> tuple[Optional[UIElement], bool]:
    """(the site's search box, whether the address bar has the cursor). Chrome builds its
    accessibility tree on the first request, so the page content shows from the 2nd read on."""
    names = SEARCH_BOX_NAMES.get(key, ())
    omnibox_focused = False
    end = time.monotonic() + timeout
    while True:
        omnibox_bottom = 0
        box = None
        for el in read_window_elements(get_foreground_hwnd(), max_elements=200, timeout=1.5):
            name = _norm(el.name)
            if el.control_type.lower() not in _BOX_TYPES:
                continue
            if any(a in name for a in _ADDRESS_BAR):
                omnibox_bottom = el.bottom
                omnibox_focused = el.focused
            elif name in names and el.enabled and el.right > el.left and box is None:
                box = el
        if box is not None and box.top >= omnibox_bottom:
            return box, omnibox_focused
        if time.monotonic() >= end:
            return None, omnibox_focused
        time.sleep(0.25)


def _typed_search(key: str, query: str) -> bool:
    """Click the site's search box, replace its text, Enter; True once the results tab shows."""
    if not _browser_in_front():
        return False
    mod = "command" if platform.system() == "Darwin" else "ctrl"
    box, omnibox_focused = _find_box(key)
    if box is not None:
        if omnibox_focused:
            # The address bar's suggestion list covers the top of the page: close it first so the
            # click lands on the site's box and never on a suggestion.
            pyautogui.press("esc")
            pyautogui.press("esc")
            time.sleep(0.2)
            if not _browser_in_front():
                return False
        pyautogui.click(*box.center)
    elif omnibox_focused:
        return False  # a shortcut key would be typed into the address bar
    else:
        pyautogui.press(TYPED_SEARCH_KEY[key])
    time.sleep(0.25)
    if not _browser_in_front():
        return False
    pyautogui.hotkey(mod, "a")  # the box may still hold the previous search
    _paste(query)
    time.sleep(0.05)
    if not _browser_in_front():
        return False
    pyautogui.press("enter")
    return _wait(lambda: shows_results(key, page_title(), query), 6.0)


def search_on_site(site: str, query: str, focus_browser: bool = True) -> str:
    """Search `query` on `site` in one tab of the browser in front. Returns a message for the voice."""
    return _search(site, query, focus_browser)


# A video title link on a YouTube results page ends with its length, as Chrome exposes it to
# accessibility ("... 2 minutos e 40 segundos"). The artist card, channel and sidebar links
# never do, which is what tells a playable video apart from them.
_DURATION_RE = re.compile(r"\b\d+\s+(?:segundos?|minutos?|horas?|seconds?|minutes?|hours?)\b")
_WEAK_WORDS = {
    "musica", "musicas", "mais", "recente", "recentes", "nova", "novo", "novas", "ultima", "ultimo",
    "video", "videos", "clipe", "oficial", "the", "com", "sem", "para", "pra", "uma", "dos", "das", "que",
    "famosa", "famoso", "tocada", "tocadas", "melhor", "melhores",
}


def first_video(elements: list[UIElement], query: str) -> Optional[UIElement]:
    """First playable video (reading order) whose title, or the channel link after it, has a
    meaningful word of the search. None when the page shows no such video (yet)."""
    key_words = {w for w in _norm(query).split() if len(w) >= 3 and w not in _WEAK_WORDS}
    links = [e for e in elements if e.control_type.lower() in ("link", "hiperlink", "hyperlink") and e.name.strip()]
    found: list[UIElement] = []
    for i, cur in enumerate(links):
        name = _norm(cur.name)
        if not _DURATION_RE.search(name) or "patrocinad" in name or "sponsored" in name:
            continue
        after = _norm(links[i + 1].name) if i + 1 < len(links) else ""
        if key_words and not key_words & set(f"{name} {after}".split()):
            continue
        found.append(cur)
    return min(found, key=lambda e: (e.top // 24, e.left)) if found else None


def play_first_result(key: str, query: str) -> Optional[str]:
    """On a YouTube results page in front, click the first matching video. Returns its title
    once the tab shows it, or None (then the caller falls back to vision)."""
    if key != "youtube" or not _browser_in_front():
        return None
    video = None
    end = time.monotonic() + 6.0
    while video is None and time.monotonic() < end:
        els = read_window_elements(get_foreground_hwnd(), max_elements=400, timeout=2.0, name_limit=300)
        video = first_video(els, query)
        if video is None:
            time.sleep(0.4)
    if video is None or not _browser_in_front():
        return None
    title = _DURATION_RE.split(video.name)[0].strip()
    pyautogui.click(*video.center)
    words = [w for w in _norm(title).split() if len(w) >= 3][:3]
    if _wait(lambda: on_site(key, page_title()) and all(w in page_title() for w in words), 6.0):
        return title
    return None


_YT_FILLER = {"musica", "musicas", "video", "videos", "clipe", "clip"}


def clean_query(key: str, query: str) -> str:
    """On YouTube, 'música MC Kadu' puts the artist's channel card first and the first video can
    be anyone's; 'MC Kadu' lists his songs. Drop those filler words (keeps the rest as said)."""
    if key != "youtube":
        return query.strip()
    words = query.split()
    kept = [w for w in words if _norm(w) not in _YT_FILLER]
    return " ".join(kept) if kept else query.strip()


def _search(site: str, query: str, focus_browser: bool = True) -> str:
    """Search `query` on `site` in one tab of the browser in front. Returns a message for the voice."""
    key = site_key(site)
    query = clean_query(key, query)
    url = search_url(site, query)

    if focus_browser:
        win = find_window("chrome.exe") or find_window("msedge.exe")
        if win is None or not activate_window(win):
            webbrowser.open(url)
            return f"Navegador aberto com a pesquisa de '{query}' no {key}."
        time.sleep(0.1)

    title = page_title()
    here = on_site(key, title)
    blank = is_blank(title)
    where = "nesta guia" if (here or blank) else "numa guia nova"

    if key in TYPED_SEARCH_KEY:
        if not here:
            browser_navigate(SITE_HOMES[key], new_tab=not blank)
            if not _wait(lambda: on_site(key, page_title()), 10.0):
                browser_navigate(url, new_tab=False)
                return f"O {key} demorou para abrir; pesquisa de '{query}' aberta pelo endereço, {where}."
            time.sleep(1.0)  # page shown; give its search box a moment to wake up
        if _typed_search(key, query):
            return f"Pesquisei '{query}' na caixa de busca do {key}, {where}. Resultados na tela."
        if not _browser_in_front():
            raise RuntimeError("O foco saiu do navegador durante a pesquisa; nada mais foi digitado.")
        # The box did not take it (focus in the address bar, page still loading...): same tab, by address.
        browser_navigate(url, new_tab=False)
        if _wait(lambda: on_site(key, page_title()), 8.0):
            return f"Pesquisa de '{query}' no {key} aberta {where} (a caixa de busca não respondeu, fui pelo endereço)."
        return f"Pesquisa de '{query}' no {key} enviada {where}; a página ainda está carregando."

    browser_navigate(url, new_tab=not (here or blank))
    return f"Resultados de '{query}' no {key} abertos {where}."

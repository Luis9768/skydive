"""Universal Windows/desktop launcher, fast browser navigation, and URL resolver."""

import difflib
import os
import platform
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Optional

import pyautogui
import pyperclip

from src.memory import EpisodicMemory
from src.window import activate_window, find_window, get_foreground_process

_COMMON_ALIASES: dict[str, str] = {
    "navegador": "chrome",
    "google chrome": "chrome",
    "bloco de notas": "notepad",
    "calculadora": "calc",
    "explorador": "explorer",
    "explorador de arquivos": "explorer",
    "gerenciador de arquivos": "explorer",
    "prompt de comando": "cmd",
    "terminal": "wt",
}

_WEB_SHORTCUTS: dict[str, str] = {
    "whatsapp": "https://web.whatsapp.com",
    "whatsapp web": "https://web.whatsapp.com",
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "google": "https://www.google.com",
    "chatgpt": "https://chatgpt.com",
    "globoesporte": "https://ge.globo.com",
    "globo esporte": "https://ge.globo.com",
    "globosport": "https://ge.globo.com",
    "ge": "https://ge.globo.com",
    "globo": "https://www.globo.com",
    "g1": "https://g1.globo.com",
    "instagram": "https://www.instagram.com",
    "facebook": "https://www.facebook.com",
    "netflix": "https://www.netflix.com",
    "github": "https://github.com",
    "linkedin": "https://www.linkedin.com",
    "mercadolivre": "https://www.mercadolivre.com.br",
    "mercado livre": "https://www.mercadolivre.com.br",
}

_SHORTCUT_CACHE: Optional[list[tuple[str, str, Path]]] = None
_START_APPS_CACHE: Optional[list[tuple[str, str, str]]] = None
_START_APPS_FAILED_AT = 0.0
_START_APPS_RETRY_SECONDS = 60.0


def normalize_app_name(text: str) -> str:
    """Normalize app/file/site names for resilient phonetic/fuzzy matching."""
    deaccented = "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)
    ).lower()
    phonetic = deaccented.replace("ph", "f").replace("th", "t")
    return re.sub(r"[^a-z0-9]+", "", phonetic)


def resolve_url(target: str) -> str:
    """Resolve a site name, fuzzy shortcut, domain, or search query to a full URL."""
    cleaned = target.strip()
    lower = cleaned.lower()

    if lower.startswith(("http://", "https://")):
        return cleaned

    if lower in _WEB_SHORTCUTS:
        return _WEB_SHORTCUTS[lower]

    norm_target = normalize_app_name(cleaned)
    norm_map = {normalize_app_name(k): v for k, v in _WEB_SHORTCUTS.items()}
    if norm_target in norm_map:
        return norm_map[norm_target]

    best_key = None
    best_score = 0.0
    for norm_k in norm_map:
        score = difflib.SequenceMatcher(None, norm_target, norm_k).ratio()
        if score > best_score:
            best_score = score
            best_key = norm_k
    if best_key is not None and best_score >= 0.80:
        return norm_map[best_key]

    if "." in cleaned and " " not in cleaned:
        return f"https://{cleaned}"

    encoded = urllib.parse.quote_plus(cleaned)
    return f"https://www.google.com/search?q={encoded}"


# site -> search URL template ({q} = encoded query). One navigation instead of a vision loop.
SEARCH_SITES: dict[str, str] = {
    "gmail": "https://mail.google.com/mail/u/0/#search/{q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "google": "https://www.google.com/search?q={q}",
    "imagens": "https://www.google.com/search?tbm=isch&q={q}",
    "drive": "https://drive.google.com/drive/search?q={q}",
    "maps": "https://www.google.com/maps/search/{q}",
    "mercadolivre": "https://lista.mercadolivre.com.br/{q}",
}
_SITE_ALIASES = {
    "email": "gmail", "e-mail": "gmail", "emails": "gmail", "e-mails": "gmail", "gmail": "gmail", "mail": "gmail",
    "caixa de entrada": "gmail", "youtube": "youtube", "yt": "youtube", "google": "google", "imagens": "imagens",
    "imagem": "imagens", "fotos": "imagens", "drive": "drive", "google drive": "drive", "maps": "maps",
    "google maps": "maps", "mapa": "maps", "mapas": "maps", "mercado livre": "mercadolivre",
    "mercadolivre": "mercadolivre",
}


def site_key(site: str) -> str:
    """'e-mail' -> 'gmail', 'YouTube' -> 'youtube'; unknown sites -> 'google'."""
    key = _SITE_ALIASES.get(site.strip().lower(), site.strip().lower())
    return key if key in SEARCH_SITES else "google"


def search_url(site: str, query: str) -> str:
    """Search URL for a site ('gmail', 'youtube', ...); unknown sites fall back to Google."""
    key = site_key(site)
    template = SEARCH_SITES[key]
    q = query.strip()
    if key == "mercadolivre":
        encoded = urllib.parse.quote(re.sub(r"\s+", "-", q.lower()), safe="-")
    elif key == "maps":
        encoded = urllib.parse.quote(q, safe="")
    else:
        encoded = urllib.parse.quote_plus(q)
    return template.format(q=encoded)


_NEW_TAB_PHRASES = {"", "novaaba", "novaguia", "newtab", "aba", "guia", "abanova", "guianova", "novaabavazia"}
_BROWSER_PROCS = ("chrome.exe", "msedge.exe")


def _browser_in_front() -> bool:
    if platform.system() != "Windows":
        return True
    return get_foreground_process().lower() in _BROWSER_PROCS


def browser_navigate(target: str, new_tab: bool = True) -> str:
    """Navigate in the user's open Chrome/Edge (keeping profiles/cookies) without vision steps.

    The browser must really be in the foreground before any keystroke is sent; otherwise the
    URL is handed to the OS (opens in the last-used browser window) instead of typing blindly.
    """
    cleaned = target.strip()
    only_new_tab = normalize_app_name(cleaned) in _NEW_TAB_PHRASES
    url = None if only_new_tab else resolve_url(cleaned)
    mod = "command" if platform.system() == "Darwin" else "ctrl"

    # Prefer the most recently used browser window so the logged-in profile stays intact.
    browser_win = find_window("chrome.exe") or find_window("msedge.exe")
    if browser_win is None:
        webbrowser.open(url or "https://www.google.com")
        return f"Navegador aberto em: {url or 'nova página'}"

    if not activate_window(browser_win):
        if url:
            webbrowser.open(url)
            return f"Navegador não pôde ser focado; URL entregue ao sistema: {url}"
        raise RuntimeError("Não consegui trazer o navegador para frente para abrir a aba.")

    pyautogui.hotkey(mod, "t" if (new_tab or only_new_tab) else "l")
    if only_new_tab:
        return "Nova aba aberta."
    time.sleep(0.08)
    if not _browser_in_front():
        raise RuntimeError("O foco saiu do navegador antes de digitar; navegação cancelada.")

    prev_clip: Optional[str] = None
    try:
        prev_clip = pyperclip.paste()
    except Exception:
        prev_clip = None

    pyperclip.copy(url)
    time.sleep(0.03)
    pyautogui.hotkey(mod, "v")
    time.sleep(0.04)
    if not _browser_in_front():
        raise RuntimeError("O foco saiu do navegador antes do Enter; navegação cancelada.")
    pyautogui.press("enter")

    if prev_clip is not None:
        try:
            time.sleep(0.10)
            pyperclip.copy(prev_clip)
        except Exception:
            pass

    return f"Navegou direto para: {url}"


def _desktop_roots() -> list[Path]:
    roots: list[Path] = []
    candidates = [
        Path.home() / "Desktop",
        Path.home() / "OneDrive" / "Desktop",
        Path.home() / "OneDrive" / "Área de Trabalho",
    ]
    public = os.environ.get("PUBLIC")
    if public:
        candidates.append(Path(public) / "Desktop")
    for p in candidates:
        if p.exists() and p not in roots:
            roots.append(p)
    return roots


def _shortcut_roots() -> list[Path]:
    roots: list[Path] = []
    for env_key, sub in (
        ("ProgramData", r"Microsoft\Windows\Start Menu\Programs"),
        ("APPDATA", r"Microsoft\Windows\Start Menu\Programs"),
    ):
        base = os.environ.get(env_key)
        if base:
            p = Path(base) / sub
            if p.exists():
                roots.append(p)
    roots.extend(_desktop_roots())
    return roots


def _scan_shortcuts(force_refresh: bool = False) -> list[tuple[str, str, Path]]:
    global _SHORTCUT_CACHE
    if _SHORTCUT_CACHE is not None and not force_refresh:
        return _SHORTCUT_CACHE

    entries: list[tuple[str, str, Path]] = []
    seen: set[str] = set()
    desktop_set = set(_desktop_roots())

    for root in _shortcut_roots():
        try:
            iterator = root.iterdir() if root in desktop_set else root.rglob("*")
            for item in iterator:
                is_desktop_item = root in desktop_set
                allowed_suffix = item.suffix.lower() in {".lnk", ".url", ".appref-ms"}
                if not allowed_suffix and not (is_desktop_item and item.name != "desktop.ini"):
                    continue
                stem = item.stem.strip() if item.is_file() else item.name.strip()
                norm = normalize_app_name(stem)
                if not norm or "uninstall" in stem.lower() or "desinstalar" in stem.lower():
                    continue
                key = f"{norm}:{str(item).lower()}"
                if key not in seen:
                    seen.add(key)
                    entries.append((stem, norm, item))
        except Exception:
            continue

    _SHORTCUT_CACHE = entries
    return entries


def _scan_start_apps(force_refresh: bool = False) -> list[tuple[str, str, str]]:
    """Query Windows StartApps (UWP / Store apps) once and cache."""
    global _START_APPS_CACHE, _START_APPS_FAILED_AT
    if _START_APPS_CACHE is not None and not force_refresh:
        return _START_APPS_CACHE
    if not force_refresh and time.monotonic() - _START_APPS_FAILED_AT < _START_APPS_RETRY_SECONDS:
        return []  # recent failure: don't stall every command, retry a bit later

    if platform.system() != "Windows":
        _START_APPS_CACHE = []
        return _START_APPS_CACHE

    entries: list[tuple[str, str, str]] = []
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-StartApps | ForEach-Object { \"$($_.Name)`t$($_.AppID)\" }",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if "\t" not in line:
                    continue
                name, app_id = line.split("\t", 1)
                norm = normalize_app_name(name)
                if norm and app_id.strip():
                    entries.append((name.strip(), norm, app_id.strip()))
    except Exception:
        entries = []

    if entries:
        _START_APPS_CACHE = entries
    else:
        # Never cache a failure permanently (old bug): retry after a cool-down.
        _START_APPS_FAILED_AT = time.monotonic()
    return entries


def prewarm_caches() -> None:
    """Scan Start Menu/Desktop shortcuts and Store apps in the background (first command is instant)."""
    import threading

    def _work() -> None:
        try:
            _scan_shortcuts()
            _scan_start_apps()
        except Exception:
            pass

    threading.Thread(target=_work, name="jarvis-prewarm", daemon=True).start()


def _tokenize_norm(text: str) -> list[str]:
    deaccented = "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)
    ).lower()
    phonetic = deaccented.replace("ph", "f").replace("th", "t")
    return [tok for tok in re.split(r"[^a-z0-9]+", phonetic) if len(tok) >= 2]


def _find_best_match(
    query_norm: str, candidates: list[tuple[str, str, object]], raw_query: str = ""
) -> Optional[tuple[str, str, object]]:
    if not query_norm or not candidates:
        return None

    for item in candidates:
        if item[1] == query_norm:
            return item

    # Reverse containment ("candidate inside query") only for names of 4+ chars, otherwise a
    # shortcut like "Go" would match almost any request.
    substr_hits = [
        item
        for item in candidates
        if query_norm in item[1] or (len(item[1]) >= 4 and item[1] in query_norm)
    ]
    if substr_hits:
        return min(substr_hits, key=lambda x: abs(len(x[1]) - len(query_norm)))

    query_tokens = _tokenize_norm(raw_query) if raw_query else []
    best_item = None
    best_score = 0.0
    for item in candidates:
        full_score = difflib.SequenceMatcher(None, query_norm, item[1]).ratio()
        token_score = 0.0
        if query_tokens:
            cand_tokens = _tokenize_norm(item[0])
            if cand_tokens:
                per_tok = [
                    max(difflib.SequenceMatcher(None, qt, ct).ratio() for ct in cand_tokens)
                    for qt in query_tokens
                ]
                token_score = sum(per_tok) / len(per_tok)
        score = max(full_score, token_score)
        if score > best_score:
            best_score = score
            best_item = item
    if best_item is not None and best_score >= 0.72:
        return best_item
    return None


def _find_windows_app_path(exe_query: str) -> Optional[str]:
    if platform.system() != "Windows":
        return None
    try:
        import winreg
    except ImportError:
        return None

    candidates = [exe_query]
    if not exe_query.lower().endswith(".exe"):
        candidates.append(f"{exe_query}.exe")

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for exe_name in candidates:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "")
                    if val and Path(val.strip('"')).exists():
                        return val.strip('"')
            except OSError:
                continue
    return None


# ----------------------------------------------------------------------------- Windows folders
# Spoken folder name -> Known Folder ID (follows OneDrive/redirected folders) or a shell: target.
_KNOWN_FOLDERS: dict[str, str] = {
    "documentos": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "download": "{374DE290-123F-4565-9164-39C4925E467B}",
    "transferencias": "{374DE290-123F-4565-9164-39C4925E467B}",
    "baixados": "{374DE290-123F-4565-9164-39C4925E467B}",
    "area de trabalho": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "imagens": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "fotos": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "musicas": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "musica": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "video": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "este computador": "shell:MyComputerFolder",
    "meu computador": "shell:MyComputerFolder",
    "este pc": "shell:MyComputerFolder",
    "computador": "shell:MyComputerFolder",
    "lixeira": "shell:RecycleBinFolder",
    "explorador": "",
    "explorador de arquivos": "",
    "gerenciador de arquivos": "",
    "file explorer": "",
    "explorer": "",
    "windows explorer": "",
}
_FOLDER_LABELS = {
    "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}": "Documentos",
    "{374DE290-123F-4565-9164-39C4925E467B}": "Downloads",
    "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}": "Área de Trabalho",
    "{33E28130-4E1E-4676-835A-98395C3BC3BB}": "Imagens",
    "{4BD8D571-6D19-48D3-BE97-422220080E43}": "Músicas",
    "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}": "Vídeos",
    "shell:MyComputerFolder": "Este Computador",
    "shell:RecycleBinFolder": "Lixeira",
    "": "Explorador de Arquivos",
}
# filler words in "abre a pasta documentos no explorador de arquivos"
_FOLDER_FILLER = {
    "abre", "abrir", "abra", "vai", "ir", "entra", "entrar", "em", "no", "na", "nos", "nas", "o", "a", "os",
    "as", "pasta", "pastas", "meus", "minhas", "meu", "minha", "do", "da", "de", "pra", "para", "pro",
}


def _deaccent(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)).lower()


def known_folder_target(spoken: str) -> Optional[str]:
    """'Documentos', 'pasta de downloads no explorador' -> folder ID/shell target; None if not a folder."""
    words = re.split(r"[^a-z0-9]+", _deaccent(spoken))
    words = [w for w in words if w]
    if not words:
        return None
    phrase = " ".join(words)
    if phrase in _KNOWN_FOLDERS:
        return _KNOWN_FOLDERS[phrase]
    # drop "no explorador (de arquivos)" when a folder is also named, then filler words
    core = re.sub(r"\b(no|na|pelo|pela)? ?(explorador|gerenciador)( de arquivos)?\b", " ", phrase)
    core = " ".join(w for w in core.split() if w not in _FOLDER_FILLER)
    if core in _KNOWN_FOLDERS:
        return _KNOWN_FOLDERS[core]
    if not core and re.search(r"\b(explorador|gerenciador)\b", phrase):
        return ""
    return None


def _known_folder_path(folder_id: str) -> Optional[str]:
    """Real path of a Known Folder (SHGetKnownFolderPath), e.g. a OneDrive-redirected Documents."""
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]

    h = folder_id.strip("{}").replace("-", "")
    guid = GUID(int(h[0:8], 16), int(h[8:12], 16), int(h[12:16], 16), (ctypes.c_ubyte * 8)(*bytes.fromhex(h[16:])))
    out = ctypes.c_wchar_p()
    try:
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) != 0:
            return None
        return out.value
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)


def _explorer_windows() -> list[int]:
    """Open File Explorer windows (CabinetWClass), front-most first; the foreground one leads."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _):  # noqa: ANN001
        cls = ctypes.create_unicode_buffer(32)
        user32.GetClassNameW(hwnd, cls, 32)
        if cls.value == "CabinetWClass" and user32.IsWindowVisible(hwnd):
            found.append(int(hwnd))
        return True

    user32.EnumWindows(_cb, 0)  # EnumWindows walks the z-order top to bottom
    fg = int(user32.GetForegroundWindow() or 0)
    if fg in found:
        found.remove(fg)
        found.insert(0, fg)
    return found


def _navigate_explorer(hwnd: int, location: str) -> bool:
    """Point an open Explorer window at a folder (Shell.Application COM), keeping that window."""
    loc = location.replace("'", "''")
    script = (
        "$s = New-Object -ComObject Shell.Application; "
        f"$w = @($s.Windows() | Where-Object {{ $_.HWND -eq {int(hwnd)} }}); "
        f"if ($w.Count) {{ $w[0].Navigate2('{loc}'); 'ok' }} else {{ 'none' }}"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return False
    return out.stdout.strip().endswith("ok")


def _bring_to_front(hwnd: int) -> None:
    try:
        import pygetwindow as gw

        win = next((w for w in gw.getAllWindows() if getattr(w, "_hWnd", None) == hwnd), None)
        if win is not None:
            from src.executor import actuation

            with actuation(8.0):
                activate_window(win)
    except Exception:
        pass


def open_known_folder(target: str) -> str:
    """Show a Windows folder in File Explorer ('' = Explorer home).

    Reuses the Explorer window the user is looking at (or the last one used): it navigates there
    instead of opening one more window. A new window only when no Explorer window is open.
    """
    label = _FOLDER_LABELS.get(target, target)
    if target.startswith("{"):
        path = _known_folder_path(target)
        if not path or not os.path.isdir(path):
            raise FileNotFoundError(f"Pasta {label} não encontrada.")
        location = path
    else:
        location = target or "shell:MyComputerFolder"
    for hwnd in _explorer_windows()[:3]:
        if _navigate_explorer(hwnd, location):
            _bring_to_front(hwnd)
            return f"Pasta aberta na janela do Explorador que já estava aberta: {label}"
    subprocess.Popen(["explorer.exe", location] if location else ["explorer.exe"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"Pasta aberta no Explorador de Arquivos: {label}"


def _confident(query_norm: str, matched_norm: str) -> bool:
    """Exact or containment match: safe to remember as an alias (a fuzzy guess is not)."""
    return bool(query_norm) and (
        matched_norm == query_norm or query_norm in matched_norm or (len(matched_norm) >= 4 and matched_norm in query_norm)
    )


def _memory() -> Optional[EpisodicMemory]:
    try:
        return EpisodicMemory()
    except Exception:
        return None


def _remember(query: str, name: str, location: str, kind: str) -> None:
    mem = _memory()
    if mem is None:
        return
    try:
        mem.remember_app(query, name, location, kind)
    except Exception:
        pass


def _launch(kind: str, location: str) -> None:
    if kind == "shortcut":
        os.startfile(location)  # type: ignore[attr-defined]
    elif kind == "exe":
        subprocess.Popen([location], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif kind == "uwp":
        subprocess.Popen(
            ["explorer.exe", f"shell:AppsFolder\\{location}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        raise ValueError(f"Tipo de atalho desconhecido: {kind}")


def find_app_window(query: str) -> Optional[object]:
    """Find an already-open window OF THIS APP: exact title, or matching executable name.

    (A plain substring of the title is not enough: "Excel" must not match a Chrome tab
    titled "Como usar Excel - YouTube".)
    """
    from src.window import _get_process_name_for_hwnd, _usable_windows

    q_lower = query.strip().lower()
    q_norm = normalize_app_name(query)
    if not q_norm:
        return None
    windows = _usable_windows()
    for w in windows:
        if w.title.strip().lower() == q_lower:
            return w
    if " " in q_lower:
        # "Chrome do Pessoal", "outro Chrome", "Chrome da direita" (browser profiles/positions)
        from src.window import _resolve_natural

        natural = _resolve_natural(query, windows)
        if natural is not None:
            return natural
    for w in windows:
        proc = _get_process_name_for_hwnd(getattr(w, "_hWnd", None))
        proc_norm = normalize_app_name(Path(proc).stem) if proc else ""
        if proc_norm in {"explorer", "applicationframehost", ""}:
            continue
        if q_norm == proc_norm or (len(proc_norm) >= 4 and (q_norm in proc_norm or proc_norm in q_norm)):
            return w
    return None


def open_app_or_url_locally(target: str) -> str:
    """Open any installed desktop application, Desktop item, open window, or web URL."""
    cleaned = target.strip()
    if not cleaned:
        raise ValueError("Alvo vazio.")

    lower = cleaned.lower()
    if lower.startswith(("http://", "https://")) or lower in _WEB_SHORTCUTS:
        from src.executor import actuation

        with actuation(8.0):  # typing into the browser needs the mouse/keyboard lock
            return browser_navigate(cleaned, new_tab=True)

    norm_target = normalize_app_name(cleaned)
    if norm_target in {normalize_app_name(k) for k in _WEB_SHORTCUTS}:
        from src.executor import actuation

        with actuation(8.0):  # typing into the browser needs the mouse/keyboard lock
            return browser_navigate(cleaned, new_tab=True)

    if platform.system() == "Windows":
        folder = known_folder_target(cleaned)
        if folder:  # a named folder: always opens that folder
            return open_known_folder(folder)
        if folder == "":  # just "Explorador": reuse an open Explorer window if there is one
            explorer_win = find_window("explorer.exe")
            if explorer_win is not None:
                from src.executor import actuation

                with actuation(8.0):
                    if activate_window(explorer_win):
                        return f"Janela focada: '{explorer_win.title}'."
            return open_known_folder("")

    if platform.system() == "Windows":
        # A file the user downloaded/saved ("TERMO X.docx"): open the newest copy, never fetch it again.
        from src.documents import find_user_file, looks_like_file

        if looks_like_file(cleaned):
            found = find_user_file(cleaned)
            if found is None:
                raise FileNotFoundError(
                    f"Arquivo '{cleaned}' não está em Downloads, Documentos nem na Área de Trabalho."
                )
            os.startfile(str(found))  # type: ignore[attr-defined]
            return f"Arquivo aberto: {found.name} (pasta {found.parent.name})"

    existing_win = find_app_window(cleaned)
    if existing_win is not None:
        from src.executor import actuation  # lazy: executor imports this module lazily too

        with actuation(8.0):  # only the focus change needs the mouse/keyboard lock
            focused = activate_window(existing_win)  # type: ignore[arg-type]
        if focused:
            return f"Janela focada: '{existing_win.title}'."  # type: ignore[attr-defined]

    aliased = _COMMON_ALIASES.get(lower, cleaned)
    query_norm = normalize_app_name(aliased)

    if platform.system() == "Windows":
        # 1) Learned alias from a previous successful launch (instant, survives restarts).
        mem = _memory()
        learned = mem.lookup_app(cleaned) if mem is not None else None
        if learned is not None:
            name, location, kind = learned
            if kind != "shortcut" or Path(location).exists():
                try:
                    _launch(kind, location)
                    return f"Aberto (memória): {name}"
                except Exception:
                    pass
            try:
                mem.forget_app(cleaned)  # type: ignore[union-attr]
            except Exception:
                pass

        shortcuts = _scan_shortcuts()
        match = _find_best_match(
            query_norm, [(n, norm, p) for n, norm, p in shortcuts], raw_query=aliased
        )
        if match is not None:
            name, match_norm, path_obj = match
            os.startfile(str(path_obj))  # type: ignore[attr-defined]
            if _confident(query_norm, match_norm):  # never memorize a fuzzy guess
                _remember(cleaned, name, str(path_obj), "shortcut")
                return f"Aberto pelo atalho: {name}"
            return f"Aberto pelo atalho: {name} (nome só parecido com '{cleaned}', não exato)"

        app_path = _find_windows_app_path(aliased) or shutil.which(aliased)
        if app_path:
            subprocess.Popen([app_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _remember(cleaned, Path(app_path).name, app_path, "exe")
            return f"Aplicativo executado: {Path(app_path).name}"

        start_apps = _scan_start_apps()
        uwp_match = _find_best_match(
            query_norm, [(n, norm, aid) for n, norm, aid in start_apps], raw_query=aliased
        )
        if uwp_match is not None:
            name, match_norm, app_id = uwp_match
            _launch("uwp", str(app_id))
            if _confident(query_norm, match_norm):
                _remember(cleaned, name, str(app_id), "uwp")
                return f"Aplicativo aberto: {name}"
            return f"Aplicativo aberto: {name} (nome só parecido com '{cleaned}', não exato)"

    else:
        exe = shutil.which(aliased)
        if exe:
            subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return f"Aplicativo executado: {Path(exe).name}"

    if platform.system() == "Windows":
        from src.documents import find_user_file

        found = find_user_file(cleaned)  # "abre o termo de troca" (a file, said without extension)
        if found is not None:
            os.startfile(str(found))  # type: ignore[attr-defined]
            return f"Arquivo aberto: {found.name} (pasta {found.parent.name})"

    raise FileNotFoundError(f"Aplicativo '{cleaned}' não encontrado nos atalhos ou sistema.")

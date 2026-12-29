"""Chrome profiles: read them from Chrome's own `Local State` and open one directly.

No vision and no profile picker: `open_profile("o da Ana")` focuses that profile's window if it
is already open, or starts `chrome.exe --profile-directory="Profile 13"`. Everything is read
locally at run time; nothing about the user's profiles is stored in the code.

Several profiles can share a name (e.g. three work profiles all called "empresa.com"). Chrome
then labels their windows "<first name> (<profile name>)", so matching uses the profile name,
the account owner's name and the e-mail, and a single letter ("o da letra V") matches the
owner's initial.
"""

import difflib
import json
import os
import subprocess
import unicodedata
from dataclasses import dataclass
from typing import Optional

LOCAL_STATE = os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data\Local State")
CHROME_PATHS = (
    os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
    os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
)
_STOPWORDS = {
    "perfil", "profile", "chrome", "google", "navegador", "conta", "do", "da", "de", "dos", "das", "o", "a",
    "os", "as", "no", "na", "com", "letra", "inicial", "entra", "entrar", "abre", "abrir", "abra", "vai",
    "pro", "pra", "para", "meu", "minha", "e", "um", "uma", "que", "esse", "essa", "aquele", "aquela",
    "usuario", "user", "janela", "email", "e-mail", "br", "com.br",
}


@dataclass(frozen=True)
class Profile:
    directory: str     # "Profile 13"
    name: str          # name shown in Chrome ("empresa.com")
    person: str        # account owner's full name ("" if not signed in)
    given: str         # owner's first name
    email: str         # account e-mail ("" if not signed in) - local only, never sent anywhere
    last_active: float

    @property
    def first_name(self) -> str:
        return (self.given or self.person.split(" ")[0] if (self.given or self.person) else "").strip()


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return text.lower().strip()


def _tokens(text: str) -> list[str]:
    out: list[str] = []
    for raw in _norm(text).replace("@", " ").replace("(", " ").replace(")", " ").replace(",", " ").split():
        out.append(raw)
        if "." in raw:  # "empresa.com" -> also "empresa"
            out.extend(p for p in raw.split(".") if p)
    return out


def list_profiles(local_state: str = LOCAL_STATE) -> list[Profile]:
    """Profiles known to Chrome, most recently used first. [] if Chrome is not installed."""
    try:
        with open(local_state, encoding="utf-8") as fh:
            cache = json.load(fh).get("profile", {}).get("info_cache", {})
    except Exception:
        return []
    profiles = [
        Profile(
            directory=d,
            name=str(v.get("name") or d),
            person=str(v.get("gaia_name") or ""),
            given=str(v.get("gaia_given_name") or "").strip(),
            email=str(v.get("user_name") or ""),
            last_active=float(v.get("active_time") or 0.0),
        )
        for d, v in cache.items()
    ]
    return sorted(profiles, key=lambda p: -p.last_active)


def window_label(profile: Profile, profiles: list[Profile]) -> str:
    """The name Chrome gives this profile's windows: 'empresa.com' or 'Ana (empresa.com)' when shared."""
    if sum(1 for p in profiles if _norm(p.name) == _norm(profile.name)) > 1 and profile.first_name:
        return f"{profile.first_name} ({profile.name})"
    return profile.name


def describe(profiles: list[Profile]) -> str:
    """Short list for the voice model: labels and owners, no e-mails."""
    parts = []
    for p in profiles:
        label = window_label(p, profiles)
        owner = f" — conta de {p.person}" if p.person and _norm(p.person) not in _norm(label) else ""
        parts.append(f'"{label}"{owner}')
    return "; ".join(parts)


def _score(query_tokens: list[str], p: Profile, profiles: list[Profile]) -> float:
    email_local = p.email.split("@")[0] if p.email else ""
    hay = _tokens(f"{p.name} {p.person} {p.given} {email_local} {p.email.split('@')[-1] if p.email else ''}")
    label = _norm(window_label(p, profiles))
    score = 0.0
    for tok in query_tokens:
        if len(tok) == 1:  # "o da letra V" -> owner's initial (or the profile name's)
            initial = _norm(p.first_name or p.name)[:1]
            score += 1.5 if tok == initial else 0.0
            continue
        if tok in hay:
            score += 2.0
        elif any(h.startswith(tok) or tok.startswith(h) for h in hay if len(h) >= 3 and len(tok) >= 3):
            score += 1.2
        elif any(difflib.SequenceMatcher(None, tok, h).ratio() >= 0.66 for h in hay if len(h) >= 3):
            score += 0.8  # misheard: "Marcia" ~ "marcio"
        if tok in label:
            score += 0.1
    return score


def match_profile(query: str, profiles: Optional[list[Profile]] = None) -> tuple[Optional[Profile], list[Profile]]:
    """Best profile for what the user said, plus the other profiles that matched equally well."""
    profiles = list_profiles() if profiles is None else profiles
    if not profiles:
        return None, []
    tokens = [t for t in _tokens(query) if t not in _STOPWORDS]
    if not tokens:
        return None, []
    # exact label ("Ana (empresa.com)") wins outright
    for p in profiles:
        if _norm(query) == _norm(window_label(p, profiles)) or _norm(query) == _norm(p.directory):
            return p, []
    scored = sorted(((round(_score(tokens, p, profiles), 2), p) for p in profiles), key=lambda sp: -sp[0])
    best_score = scored[0][0]
    if best_score < 0.8:
        return None, []
    tied = [p for s, p in scored if s == best_score]  # already most-recent first within a tie
    return tied[0], tied[1:]


def chrome_exe() -> Optional[str]:
    return next((p for p in CHROME_PATHS if os.path.isfile(p)), None)


def _focus_existing(profile: Profile, profiles: list[Profile]) -> bool:
    """Bring an already open window of this profile to the front (most recent window first)."""
    try:
        from src.window import _usable_windows, activate_window, window_profile
    except Exception:
        return False
    label = _norm(window_label(profile, profiles))
    for win in _usable_windows():
        if _norm(window_profile(getattr(win, "_hWnd", None)) or "") == label:
            return bool(activate_window(win))
    return False


def open_profile(query: str, url: Optional[str] = None) -> tuple[bool, str]:
    """Open/focus the Chrome profile the user named. Returns (ok, message for the voice model)."""
    profiles = list_profiles()
    if not profiles:
        return False, "Não encontrei os perfis do Google Chrome neste computador."
    best, others = match_profile(query, profiles)
    if best is None:
        return False, f"Nenhum perfil parecido com '{query}'. Perfis: {describe(profiles)}."
    label = window_label(best, profiles)
    note = ""
    if others:
        note = " (também parecidos: " + ", ".join(f'"{window_label(p, profiles)}"' for p in others) + "; escolhi o usado por último)"
    if _focus_existing(best, profiles):
        if not url:
            return True, f"Janela do perfil \"{label}\" trazida para frente.{note}"
        try:  # same window, new tab: no extra Chrome window for every request
            from src.app_launcher import browser_navigate

            browser_navigate(url, new_tab=True)
            return True, f"Aberto em nova guia do perfil \"{label}\": {url}{note}"
        except Exception:
            pass  # fall back to starting Chrome with the profile and the URL
    exe = chrome_exe()
    if not exe:
        return False, "Google Chrome não encontrado."
    args = [exe, f"--profile-directory={best.directory}"]
    if url:
        args.append(url)
    try:
        subprocess.Popen(args, close_fds=True, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    except OSError as exc:
        return False, f"Não consegui abrir o Chrome: {exc}"
    return True, f"Chrome aberto no perfil \"{label}\".{note}"

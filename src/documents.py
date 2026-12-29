"""User documents: find a file the user named, read a Word document, fill its blanks.

Filling edits the .docx directly (python-docx) instead of clicking and typing in Word, so it is
fast and exact. The original file is never changed: the result is saved next to it as
"<nome> - preenchido.docx" (or updated again if that copy already exists).

Blanks are what forms use: runs of underscores ("Eu, ______"), dates ("___/___/___") and
labels followed by a value. A fill says where to write:
- {"label": "Eu,", "value": "Ana Lima"}            -> the blank right after "Eu,"
- {"find": "São Paulo, de de 2026", "value": "..."}  -> replaces that text (spaces don't matter)
"""

import os
import re
import unicodedata
from pathlib import Path
from typing import Optional

BLANK_RE = re.compile(r"_{2,}\s*/\s*_{2,}\s*/\s*_{2,}|_{3,}")
DOC_EXTS = (".docx", ".pdf", ".xlsx", ".xls", ".doc", ".txt", ".csv", ".pptx", ".odt", ".png", ".jpg", ".jpeg", ".zip")
_COPY_SUFFIX = re.compile(r"\s*\(\d+\)$")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def user_folders() -> list[Path]:
    """Downloads, Documents and Desktop (real paths, OneDrive-aware), in that order."""
    out: list[Path] = []
    try:
        from src.app_launcher import _known_folder_path

        for fid in (
            "{374DE290-123F-4565-9164-39C4925E467B}",  # Downloads
            "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",  # Documents
            "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",  # Desktop
        ):
            p = _known_folder_path(fid)
            if p and os.path.isdir(p):
                out.append(Path(p))
    except Exception:
        pass
    if not out:
        home = Path.home()
        out = [d for d in (home / "Downloads", home / "Documents", home / "Desktop") if d.is_dir()]
    return out


def looks_like_file(target: str) -> bool:
    return bool(re.search(r"\.(" + "|".join(e.lstrip(".") for e in DOC_EXTS) + r")$", target.strip(), re.I))


def find_user_file(query: str, exts: tuple[str, ...] = DOC_EXTS, folders: Optional[list[Path]] = None) -> Optional[Path]:
    """Newest file in Downloads/Documents/Desktop whose name contains every word the user said.

    'termo de entrega' and 'TERMO DE ENTREGA.docx' both find 'TERMO DE ENTREGA (1).docx'.
    Copies like '(1)' count as the same name; the most recently changed one wins.
    """
    q = Path(query.strip()).stem if looks_like_file(query) else query
    want = [w for w in _norm(q).split() if w not in {"o", "a", "de", "do", "da", "arquivo", "documento"}]
    if not want:
        return None
    best: Optional[tuple[int, float, Path]] = None
    for folder in folders if folders is not None else user_folders():
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for f in entries:
            if not f.is_file() or f.suffix.lower() not in exts or f.name.startswith("~$"):
                continue
            name = _norm(_base_name(f.stem))
            words = name.split()
            if not all(w in words or (len(w) >= 4 and w in name) for w in want):
                continue
            exact = int(name == " ".join(want))
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            key = (exact, mtime, f)
            if best is None or key[:2] > best[:2]:
                best = key
    return best[2] if best else None


# ----------------------------------------------------------------------------- Word documents
_FILLED_SUFFIX = re.compile(r"\s*-\s*preenchido(\s*\(\d+\))?$", re.I)


def _base_name(stem: str) -> str:
    """'TERMO (1)', 'TERMO - preenchido', 'TERMO - preenchido (2)' -> 'TERMO'."""
    return _COPY_SUFFIX.sub("", _FILLED_SUFFIX.sub("", _COPY_SUFFIX.sub("", stem))).strip()


def _paragraphs(doc):  # noqa: ANN001, ANN202
    """Every paragraph, including the ones inside tables, headers and footers."""
    def walk(container):  # noqa: ANN001, ANN202
        for p in container.paragraphs:
            yield p
        for table in getattr(container, "tables", []):
            for row in table.rows:
                for cell in row.cells:
                    yield from walk(cell)

    yield from walk(doc)
    for section in doc.sections:
        for part in (section.header, section.footer):
            yield from walk(part)


def read_document(path: Path) -> str:
    """Document text with every blank marked [LACUNA n], for the voice model to plan the fill."""
    import docx

    doc = docx.Document(str(path))
    lines: list[str] = []
    n = 0
    for p in _paragraphs(doc):
        text = p.text
        if not text.strip():
            continue

        def mark(m: re.Match[str]) -> str:
            nonlocal n
            n += 1
            return f"[LACUNA {n}]"

        lines.append(BLANK_RE.sub(mark, text))
    body = "\n".join(lines)
    return body if n else body + "\n(nenhuma lacuna com ____ encontrada)"


def _replace_span(paragraph, start: int, end: int, value: str) -> None:  # noqa: ANN001
    """Replace characters [start, end) of the paragraph text, keeping the formatting of the runs."""
    pos = 0
    written = False
    for run in paragraph.runs:
        text = run.text
        r0, r1 = pos, pos + len(text)
        pos = r1
        if r1 <= start or r0 >= end:
            continue
        a, b = max(start, r0) - r0, min(end, r1) - r0
        if not written:
            run.text = text[:a] + value + text[b:]
            written = True
        else:
            run.text = text[:a] + text[b:]


def _flex(text: str) -> str:
    """Regex for text where any whitespace may be one or many spaces (or none around punctuation)."""
    parts = [re.escape(t) for t in text.split()]
    return r"\s*".join(parts)


def close_in_word(path: Path) -> bool:
    """If Word has this file open, save it (keeps edits made by hand) and close it. Windows only."""
    if os.name != "nt":
        return False
    import subprocess

    # Word reports paths in mixed 8.3/long form (C:\\Users\\USUARI~1\\...\\long name.docx): compare
    # the canonical short path of both sides.
    script = (
        "$fso=New-Object -ComObject Scripting.FileSystemObject; $t=$fso.GetFile($env:JARVIS_DOC).ShortPath; "
        "try { $w=[Runtime.InteropServices.Marshal]::GetActiveObject('Word.Application') } catch { exit 0 }; "
        "foreach ($d in @($w.Documents)) { try { if ($fso.GetFile($d.FullName).ShortPath -ieq $t) "
        "{ $d.Save(); $d.Close(); 'closed' } } catch {} }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, "JARVIS_DOC": str(path.resolve())},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "closed" in (out.stdout or "")
    except Exception:
        return False


def fill_document(path: Path, fills: list[dict[str, str]], out_path: Optional[Path] = None) -> tuple[Path, list[str], list[str]]:
    """Apply the fills and save a filled copy. Returns (saved file, done, not found)."""
    import docx

    base = _base_name(path.stem)
    if out_path is not None:
        target, source = out_path, path
    elif _FILLED_SUFFIX.search(path.stem):
        target = source = path  # already the filled copy: keep filling it
    else:
        target = path.with_name(f"{base} - preenchido{path.suffix}")
        source = target if target.exists() else path  # keep earlier fills
    if target.exists():
        close_in_word(target)  # Word locks an open document: save the user's edits and let go of it
    doc = docx.Document(str(source))
    paragraphs = list(_paragraphs(doc))
    done: list[str] = []
    missing: list[str] = []
    for fill in fills:
        value = str(fill.get("value", "")).strip()
        label = str(fill.get("label") or "").strip()
        find = str(fill.get("find") or "").strip()
        applied = False
        for p in paragraphs:
            full = p.text
            if find:
                m = re.search(_flex(find), full, flags=re.I)
                if m:
                    _replace_span(p, m.start(), m.end(), value)
                    applied = True
                    break
            elif label:
                for m in re.finditer(_flex(label), full, flags=re.I):
                    blank = BLANK_RE.match(full, m.end() + (len(full[m.end():]) - len(full[m.end():].lstrip())))
                    if blank:
                        # "Eu, ______," -> "Eu, Ana Lima," (one space after the label)
                        start = m.end()
                        _replace_span(p, start, blank.end(), " " + value if not full[start - 1:start].isspace() else value)
                        applied = True
                        break
                if applied:
                    break
        (done if applied else missing).append(f"{label or find} → {value}")
    for n in range(2, 20):
        try:
            doc.save(str(target))
            break
        except PermissionError:  # that copy is open in Word: save the next one
            target = target.with_name(f"{base} - preenchido ({n}){path.suffix}")
    return target, done, missing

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


def _ps(script: str, env: dict[str, str], **kw):  # noqa: ANN003, ANN202
    """Start PowerShell with a script (passed encoded, so quotes and accents survive)."""
    import base64
    import subprocess

    return subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
         base64.b64encode(script.encode("utf-16-le")).decode("ascii")],
        env={**os.environ, **env},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **kw,
    )


# Word reports paths in mixed 8.3/long form (C:\Users\USUARI~1\...\long name.docx): every script
# compares the canonical short path of both sides.
_PS_FIND_DOC = r"""
[Console]::InputEncoding=[Text.Encoding]::UTF8; [Console]::OutputEncoding=[Text.Encoding]::UTF8
$fso=New-Object -ComObject Scripting.FileSystemObject; $t=$fso.GetFile($env:JARVIS_DOC).ShortPath
$d=$null; $w=$null
try { $w=[Runtime.InteropServices.Marshal]::GetActiveObject('Word.Application') } catch {}
if ($w) { foreach ($x in @($w.Documents)) { try { if ($fso.GetFile($x.FullName).ShortPath -ieq $t) { $d=$x } } catch {} } }
"""


def close_in_word(path: Path) -> bool:
    """If Word has this file open, save it (keeps edits made by hand) and close it. Windows only."""
    if os.name != "nt":
        return False
    import subprocess

    try:
        proc = _ps(_PS_FIND_DOC + "if ($d) { $d.Save(); $d.Close(); 'closed' }",
                   {"JARVIS_DOC": str(path.resolve())}, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = proc.communicate(timeout=10)
        return b"closed" in (out or b"")
    except Exception:
        return False


def undo_in_word(path: Path, times: int = 1) -> str:
    """Undo the last Jarvis fill(s) in the document open in Word (same as Ctrl+Z there) and save."""
    if os.name != "nt":
        raise RuntimeError("Desfazer só funciona no Word do Windows.")
    import subprocess

    proc = _ps(
        _PS_FIND_DOC
        + "if (-not $d) { 'NOTOPEN'; exit 0 }\n"
        + "$ok=$d.Undo([int]$env:JARVIS_TIMES); $d.Save(); if ($ok) { 'UNDONE' } else { 'NOTHING' }",
        {"JARVIS_DOC": str(path.resolve()), "JARVIS_TIMES": str(max(1, min(int(times), 20)))},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    out, err = proc.communicate(timeout=20)
    text = (out or b"").decode("utf-8", "replace")
    if "UNDONE" in text:
        return "desfeito"
    if "NOTHING" in text:
        return "nada para desfazer"
    if "NOTOPEN" in text:
        return "não está aberto no Word"
    raise RuntimeError((err or b"").decode("utf-8", "replace").strip()[:200] or "Word não respondeu")


_PS_FILL = _PS_FIND_DOC + r"""
$ErrorActionPreference='Stop'
if (-not $w) { $w=New-Object -ComObject Word.Application }
$w.Visible=$true
if (-not $d) { $d=$w.Documents.Open($env:JARVIS_DOC) }
$paras=New-Object System.Collections.ArrayList
foreach ($p in $d.Paragraphs) { [void]$paras.Add([pscustomobject]@{s=$p.Range.Start; t=$p.Range.Text}) }
[Console]::Out.WriteLine((ConvertTo-Json -InputObject @($paras) -Compress)); [Console]::Out.Flush()
$ops=[Console]::In.ReadLine() | ConvertFrom-Json
$res=New-Object System.Collections.ArrayList
$rec=$null; try { $rec=$w.UndoRecord; $rec.StartCustomRecord('Jarvis: preencher') } catch { $rec=$null }
foreach ($o in @($ops)) {
  $r=$d.Range([int]$o.s, [int]$o.e)
  if ($r.Text -ceq $o.x) { $r.Text=$o.v; [void]$res.Add('ok') } else { [void]$res.Add('skip') }
}
if ($rec) { try { $rec.EndCustomRecord() } catch {} }
$d.Save()
try { $d.Activate(); $w.Activate() } catch {}
[Console]::Out.WriteLine((ConvertTo-Json -InputObject @($res) -Compress))
"""


def _plan(texts: list[str], fills: list[dict[str, str]]) -> tuple[list[tuple[int, int, int, str]], list[str], list[str]]:
    """Where each fill goes: (paragraph, start, end, new text), plus done / not found descriptions."""
    ops: list[tuple[int, int, int, str]] = []
    done: list[str] = []
    missing: list[str] = []

    def free(pi: int, a: int, b: int) -> bool:
        return all(pi != q or b <= x or a >= y for q, x, y, _ in ops)

    for fill in fills:
        value = str(fill.get("value", "")).strip()
        label = str(fill.get("label") or "").strip()
        find = str(fill.get("find") or "").strip()
        op = None
        for pi, full in enumerate(texts):
            if find:
                for m in re.finditer(_flex(find), full, flags=re.I):
                    if free(pi, m.start(), m.end()):
                        op = (pi, m.start(), m.end(), value)
                        break
            elif label:
                for m in re.finditer(_flex(label), full, flags=re.I):
                    rest = full[m.end():]
                    blank = BLANK_RE.match(full, m.end() + (len(rest) - len(rest.lstrip())))
                    if blank and free(pi, m.end(), blank.end()):
                        # "Eu, ______," -> "Eu, Ana Lima," (one space after the label)
                        start = m.end()
                        op = (pi, start, blank.end(), value if full[start - 1:start].isspace() else " " + value)
                        break
            if op:
                break
        if op:
            ops.append(op)
        (done if op else missing).append(f"{label or find} → {value}")
    return ops, done, missing


def _fill_in_word(target: Path, fills: list[dict[str, str]]) -> tuple[list[str], list[str]]:
    """Fill the document through Word itself: shows live, and Ctrl+Z / undo_in_word undo it."""
    import json
    import subprocess
    import threading

    proc = _ps(_PS_FILL, {"JARVIS_DOC": str(target.resolve())},
               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    killer = threading.Timer(45, proc.kill)  # Word may need a while to start, never forever
    killer.start()
    try:
        first = proc.stdout.readline().decode("utf-8", "replace").lstrip("\ufeff").strip()
        if not first.startswith("["):
            err = proc.stderr.read().decode("utf-8", "replace")
            raise RuntimeError(f"Word não abriu o documento: {err.strip()[:200]}")
        paras = json.loads(first)
        texts = [str(p.get("t") or "") for p in paras]
        ops, done, missing = _plan(texts, fills)
        payload = [
            {"s": int(paras[pi]["s"]) + a, "e": int(paras[pi]["s"]) + b, "x": texts[pi][a:b], "v": v}
            # back to front, so earlier positions stay valid
            for pi, a, b, v in sorted(ops, key=lambda o: (o[0], o[1]), reverse=True)
        ]
        proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()
        result = proc.stdout.readline().decode("utf-8", "replace").lstrip("\ufeff").strip()
        proc.wait(timeout=15)
        status = json.loads(result) if result.startswith("[") else []
        if isinstance(status, str):
            status = [status]
        if len(status) != len(payload):
            raise RuntimeError("Word não confirmou o preenchimento.")
        skipped = {i for i, st in enumerate(status) if st != "ok"}
        if skipped:  # text in Word differed from what was planned: report those as not found
            order = sorted(range(len(ops)), key=lambda i: (ops[i][0], ops[i][1]), reverse=True)
            bad = {order[i] for i in skipped}  # done[i] describes ops[i]
            missing = missing + [done[i] for i in sorted(bad)]
            done = [d for i, d in enumerate(done) if i not in bad]
        return done, missing
    finally:
        killer.cancel()
        if proc.poll() is None:
            proc.kill()


def _targets(path: Path, out_path: Optional[Path] = None) -> tuple[Path, Path]:
    """(file to write, file to read): fills always go to '<nome> - preenchido', never the original."""
    if out_path is not None:
        return out_path, path
    if _FILLED_SUFFIX.search(path.stem):
        return path, path  # already the filled copy: keep filling it
    target = path.with_name(f"{_base_name(path.stem)} - preenchido{path.suffix}")
    return target, (target if target.exists() else path)  # keep earlier fills


def fill_and_show(path: Path, fills: list[dict[str, str]]) -> tuple[Path, list[str], list[str], bool]:
    """Voice entry point. Fills through Word when possible (live on screen; one Ctrl+Z undoes it).
    Without Word, edits the file and opens it. Returns (file, done, not found, undoable)."""
    target, source = _targets(path)
    if os.name == "nt":
        try:
            if not target.exists():
                # plain byte copy: no "downloaded from the internet" mark, so Word opens it editable
                target.write_bytes(source.read_bytes())
            done, missing = _fill_in_word(target, fills)
            return target, done, missing, True
        except Exception:
            pass  # no Word / COM refused: edit the file directly
    out, done, missing = fill_document(path, fills)
    if os.name == "nt":
        os.startfile(str(out))  # type: ignore[attr-defined]
    return out, done, missing, False


def fill_document(
    path: Path,
    fills: list[dict[str, str]],
    out_path: Optional[Path] = None,
) -> tuple[Path, list[str], list[str]]:
    """Apply the fills to a filled copy by editing the .docx file. Returns (saved file, done, not found)."""
    import docx

    base = _base_name(path.stem)
    target, source = _targets(path, out_path)

    if target.exists():
        close_in_word(target)  # Word locks an open document: save the user's edits and let go of it
    doc = docx.Document(str(source))
    paragraphs = list(_paragraphs(doc))
    ops, done, missing = _plan([p.text for p in paragraphs], fills)
    for pi, a, b, v in sorted(ops, key=lambda o: (o[0], o[1]), reverse=True):
        _replace_span(paragraphs[pi], a, b, v)
    for n in range(2, 20):
        try:
            doc.save(str(target))
            break
        except PermissionError:  # that copy is open in Word: save the next one
            target = target.with_name(f"{base} - preenchido ({n}){path.suffix}")
    return target, done, missing

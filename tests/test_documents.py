"""Documents: find the newest copy of a file, read blanks, fill a .docx without touching the original."""

import os
import time

import docx

from src.documents import fill_document, find_user_file, looks_like_file, read_document


def _form(path) -> None:
    d = docx.Document()
    d.add_paragraph("Declaração de Entrega")
    p = d.add_paragraph("Eu, ")
    p.add_run("________________")  # blank in its own run, like Word does
    p.add_run(", portador(a) do CPF nº _________, declaro que entreguei o equipamento devido a ______, ok.")
    d.add_paragraph("Termo assinado em ___/___/___")
    d.add_paragraph("São Paulo,  de          de 2026")
    d.add_paragraph("                 ______________________")
    d.add_paragraph("Assinatura do Funcionário")
    d.save(str(path))


def test_find_user_file_prefers_newest_copy_and_spoken_names(tmp_path) -> None:
    a = tmp_path / "TERMO DE ENTREGA.docx"
    b = tmp_path / "TERMO DE ENTREGA (1).docx"
    _form(a)
    _form(b)
    os.utime(a, (time.time() - 100, time.time() - 100))
    assert find_user_file("TERMO DE ENTREGA.docx", folders=[tmp_path]) == b
    assert find_user_file("termo de entrega", folders=[tmp_path]) == b
    assert find_user_file("contrato de aluguel", folders=[tmp_path]) is None
    assert looks_like_file("TERMO.docx") and not looks_like_file("Chrome")


def test_read_marks_blanks_and_fill_writes_a_copy(tmp_path) -> None:
    src = tmp_path / "TERMO DE ENTREGA (1).docx"
    _form(src)
    before = src.read_bytes()
    text = read_document(src)
    assert "Eu, [LACUNA 1], portador(a) do CPF nº [LACUNA 2]" in text
    out, done, missing = fill_document(src, [
        {"label": "Eu,", "value": "Ana Lima"},
        {"label": "CPF nº", "value": "000.000.000-00"},
        {"label": "devido a", "value": "defeito no microfone"},
        {"label": "assinado em", "value": "10/03/2026"},
        {"find": "São Paulo, de de 2026", "value": "São Paulo, 29 de dezembro de 2026"},
        {"label": "Telefone:", "value": "x"},
    ])
    assert out.name == "TERMO DE ENTREGA - preenchido.docx"
    assert src.read_bytes() == before  # original untouched
    filled = read_document(out)
    assert "Eu, Ana Lima, portador(a) do CPF nº 000.000.000-00" in filled
    assert "devido a defeito no microfone, ok." in filled
    assert "assinado em 10/03/2026" in filled and "São Paulo, 29 de dezembro de 2026" in filled
    assert len(done) == 5 and missing == ["Telefone: → x"]
    # the signature line stays blank
    assert "[LACUNA 1]" in filled and "[LACUNA 2]" not in filled


def test_second_fill_continues_on_the_filled_copy(tmp_path) -> None:
    src = tmp_path / "TERMO.docx"
    _form(src)
    fill_document(src, [{"label": "Eu,", "value": "Ana Lima"}])
    out, done, _ = fill_document(src, [{"label": "CPF nº", "value": "111.111.111-11"}])
    text = read_document(out)
    assert "Eu, Ana Lima" in text and "CPF nº 111.111.111-11" in text


def test_filling_again_from_the_filled_copy_keeps_one_file(tmp_path) -> None:
    src = tmp_path / "TERMO DE ENTREGA (1).docx"
    _form(src)
    first, _, _ = fill_document(src, [{"label": "Eu,", "value": "Ana Lima"}])
    # the next voice request finds the newest copy: the filled one
    found = find_user_file("termo de entrega", (".docx",), folders=[tmp_path])
    assert found == first
    second, _, _ = fill_document(found, [{"label": "devido a", "value": "defeito"}])
    assert second == first  # same "- preenchido" file, not "- preenchido - preenchido"
    text = read_document(second)
    assert "Eu, Ana Lima" in text and "devido a defeito" in text
    assert sorted(p.name for p in tmp_path.iterdir()) == ["TERMO DE ENTREGA (1).docx", "TERMO DE ENTREGA - preenchido.docx"]


def test_filling_the_filled_copy_writes_in_place(tmp_path, monkeypatch) -> None:
    import src.documents as documents

    closed: list = []
    monkeypatch.setattr(documents, "close_in_word", lambda p: closed.append(p.name) or True)
    src = tmp_path / "TERMO.docx"
    _form(src)
    first, _, _ = fill_document(src, [{"label": "Eu,", "value": "Ana Lima"}])
    again, _, _ = fill_document(first, [{"label": "CPF nº", "value": "1"}])
    assert again == first and closed == ["TERMO - preenchido.docx"]  # Word lets go before the save


def test_plan_puts_each_value_in_its_own_blank() -> None:
    from src.documents import _plan

    texts = ["Eu, ____, CPF nº ____ e RG nº ____.", "São Paulo,  de   de 2026"]
    ops, done, missing = _plan(texts, [
        {"label": "Eu,", "value": "Ana"},
        {"label": "nº", "value": "1"},
        {"label": "nº", "value": "2"},  # second "nº" goes to the next free blank
        {"find": "São Paulo, de de 2026", "value": "São Paulo, 1 de maio de 2026"},
    ])
    assert missing == [] and len(done) == 4
    out = texts[0]
    for _, a, b, v in sorted((o for o in ops if o[0] == 0), key=lambda o: o[1], reverse=True):
        out = out[:a] + v + out[b:]
    assert out == "Eu, Ana, CPF nº 1 e RG nº 2."


def test_fill_and_show_falls_back_to_the_file_without_word(tmp_path, monkeypatch) -> None:
    import src.documents as documents

    def no_word(*_a, **_k):
        raise RuntimeError("sem Word")

    opened: list = []
    monkeypatch.setattr(documents, "_fill_in_word", no_word)
    monkeypatch.setattr(documents, "close_in_word", lambda p: False)
    monkeypatch.setattr(documents.os, "startfile", lambda p: opened.append(p), raising=False)
    src = tmp_path / "TERMO.docx"
    _form(src)
    out, done, missing, undoable = documents.fill_and_show(src, [{"label": "Eu,", "value": "Ana Lima"}])
    assert out.name == "TERMO - preenchido.docx" and not undoable and opened == [str(out)]
    assert "Eu, Ana Lima" in read_document(out)

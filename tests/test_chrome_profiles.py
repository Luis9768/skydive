"""Chrome profiles: matching what the user says to a profile, with shared profile names."""

import json
from unittest.mock import patch

from src.chrome_profiles import describe, list_profiles, match_profile, open_profile, window_label


def _state(tmp_path):
    cache = {
        "Profile 1": {"name": "Pessoal", "gaia_name": "Pedro Souza", "gaia_given_name": "Pedro", "user_name": "pedro@gmail.com", "active_time": 30},
        "Profile 2": {"name": "empresa.com", "gaia_name": "Ana Lima", "gaia_given_name": "Ana", "user_name": "ana@empresa.com", "active_time": 50},
        "Profile 3": {"name": "empresa.com", "gaia_name": "Marcio Dias", "gaia_given_name": "Marcio", "user_name": "marcio@empresa.com", "active_time": 40},
        "Profile 4": {"name": "loja.com.br", "active_time": 10},
    }
    path = tmp_path / "Local State"
    path.write_text(json.dumps({"profile": {"info_cache": cache}}), encoding="utf-8")
    return list_profiles(str(path))


def test_shared_names_get_chrome_window_labels(tmp_path) -> None:
    ps = _state(tmp_path)
    assert [window_label(p, ps) for p in ps] == ["Ana (empresa.com)", "Marcio (empresa.com)", "Pessoal", "loja.com.br"]
    text = describe(ps)
    assert "Ana (empresa.com)" in text and "@" not in text  # never leaks e-mails to the model


def test_matching_by_owner_initial_typo_and_label(tmp_path) -> None:
    ps = _state(tmp_path)
    cases = {
        "perfil da Ana": "Profile 2",
        "empresa com a letra M": "Profile 3",
        "Márcia": "Profile 3",  # misheard
        "Chrome do Pedro": "Profile 1",
        "pessoal": "Profile 1",
        "loja": "Profile 4",
        "Marcio (empresa.com)": "Profile 3",
    }
    for said, directory in cases.items():
        best, _ = match_profile(said, ps)
        assert best is not None and best.directory == directory, said


def test_ambiguous_picks_most_recent_and_reports_others(tmp_path) -> None:
    ps = _state(tmp_path)
    best, others = match_profile("empresa", ps)
    assert best.directory == "Profile 2" and [o.directory for o in others] == ["Profile 3"]
    assert match_profile("xyzzy", ps) == (None, [])


def test_open_profile_launches_chrome_with_profile_directory(tmp_path) -> None:
    ps = _state(tmp_path)
    with patch("src.chrome_profiles.list_profiles", return_value=ps), \
         patch("src.chrome_profiles._focus_existing", return_value=False), \
         patch("src.chrome_profiles.chrome_exe", return_value="chrome.exe"), \
         patch("src.chrome_profiles.subprocess.Popen") as popen:
        ok, msg = open_profile("o da Ana", "https://mail.google.com")
    assert ok and "Ana (empresa.com)" in msg
    assert popen.call_args[0][0] == ["chrome.exe", "--profile-directory=Profile 2", "https://mail.google.com"]


def test_open_profile_focuses_open_window_instead_of_new_one(tmp_path) -> None:
    ps = _state(tmp_path)
    with patch("src.chrome_profiles.list_profiles", return_value=ps), \
         patch("src.chrome_profiles._focus_existing", return_value=True), \
         patch("src.chrome_profiles.subprocess.Popen") as popen:
        ok, msg = open_profile("Pedro")
    assert ok and "para frente" in msg
    popen.assert_not_called()

from app.chat.router import _fuzzy_name_match


def test_fuzzy_name_match_accepts_reasonable_typo_and_reordered_name():
    assert _fuzzy_name_match("Fabio Perz", "PEREZ FABIO ARIEL") is True


def test_fuzzy_name_match_rejects_unrelated_person():
    assert _fuzzy_name_match("Fabio Perz", "María Gómez") is False

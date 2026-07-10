from app.services.keyword_matching import find_matching_keyword


def test_whole_word_match():
    assert find_matching_keyword("Nike Air Max", frozenset({"nike"})) == "nike"


def test_no_false_positive_inside_unrelated_word():
    assert find_matching_keyword("Fresh pineapple slicer", frozenset({"apple"})) is None


def test_multi_word_phrase_match():
    assert find_matching_keyword("Louis Vuitton style bag", frozenset({"louis vuitton"})) == "louis vuitton"


def test_case_insensitive():
    assert find_matching_keyword("NIKE shoes", frozenset({"nike"})) == "nike"


def test_no_match_returns_none():
    assert find_matching_keyword("Completely unrelated text", frozenset({"nike", "adidas"})) is None


def test_punctuation_boundary_still_matches():
    assert find_matching_keyword("Compatible with iPhone.", frozenset({"iphone"})) == "iphone"

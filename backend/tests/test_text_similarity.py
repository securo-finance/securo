"""`entry_text_score`: whether two texts a bank sent name one entry (#2388)."""

import pytest

from app.services.text_similarity import ENTRY_TEXT_MATCH, entry_text_score, entry_text_words


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "FLYTOGET 1021104 VI      OSLO         NO",
            "KJØPSDATO : 24.11 FLYTOGET 1021104 VI Kortnr : 4xxxxx******1234 FLYTOGET 1021104 VI",
        ),
        ("GROCERY STORE    CITY    NO", "4xxxxx******1234 0911 GROCERY STORE CITY 0911"),
        (
            "Overføring  1234567890, Person A, <payment message>",
            "Overføring, Person A, <payment message>, Tpp: Vipps Mobilepay As",
        ),
        ("Visa  100022, Nok 1457,00 Temu.Com", "Visa, Nok 1457,00 Temu.Com"),
        ("11-27 12:30:34 MERCHANTNAMELON OSLO NO", "MERCHANTNAMELONGER"),
    ],
    ids=["nordea-card", "nordea-card-number", "dnb-transfer", "dnb-card", "cut-name"],
)
def test_entry_text_score_matches_a_reworded_entry(a, b):
    assert entry_text_score(a, b) >= ENTRY_TEXT_MATCH
    assert entry_text_score(b, a) >= ENTRY_TEXT_MATCH


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("ALPHA COFFEE SHOP NEW YORK", "BETA COFFEE SHOP NEW YORK"),
        ("CARD PAYMENT AT SHOP ALPHA", "CARD PAYMENT AT SHOP BETA"),
        ("Vipps*Alpha Kafe", "Vipps*Beta Bakeri"),
        ("Lønn", "EMPLOYER AS"),
        ("1234 5678", "SHOP"),
        ("KIWI 505 STORO", "KIWI 512 STORO"),
    ],
)
def test_entry_text_score_keeps_other_merchants_apart(a, b):
    assert entry_text_score(a, b) < ENTRY_TEXT_MATCH


def test_entry_text_score_does_not_read_a_short_word_as_cut():
    assert entry_text_score("ALF SHOP", "ALFA SHOP") < ENTRY_TEXT_MATCH


def test_entry_text_words_drops_numbers_labels_and_country():
    assert entry_text_words("KJØPSDATO : 24.11 Café Ærø 4xxx**1234 NO") == ["cafe", "aero"]


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("ALPHA ALPHABET", "ALPHABET ALPHANUMERIC"),
        ("ALPHA ALPHABETICAL", "ALPHABET ALPHANUMERIC"),
        ("ALPHABETICAL ALPHA", "ALPHABET ALPHANUMERIC"),
    ],
)
def test_entry_text_score_does_not_depend_on_the_order(a, b):
    assert entry_text_score(a, b) == entry_text_score(b, a) == 1.0


def test_entry_text_score_reads_past_a_hold_time_stamp_and_a_store_number():
    """The hold's time is no store number, and the booked entry may add one."""
    hold = "11-27 21:08:00 BRAND SHOP MALL CITY NO BRAND SHOP MALL"
    assert entry_text_score("1234 SHOP MALL CITY NO", hold) == 1.0

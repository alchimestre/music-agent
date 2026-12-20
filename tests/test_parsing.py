"""Names, tested at their own seam: the fold, credits, code tails, queries and filenames.

The examples are the ones measured against the library — 117 `&` credits, 60 `feat.`, 41 label
codes, 298 files with diacritics — not invented ones.
"""

from __future__ import annotations

import pytest

from music_agent.parsing import (
    appears_in,
    artist_appears,
    bare_title,
    credits,
    extract_mix,
    fallback_query,
    fold,
    is_remix,
    mix_matches,
    names_the_master,
    parse_filename,
    render,
    primary_artist,
    same_credit,
    search_query,
    search_queries,
    song_title,
    track_title,
    strip_code_tail,
)


# -- one fold --------------------------------------------------------------

def test_the_fold_unifies_case_and_diacritics():
    assert fold("Claude François") == "claude francois"
    assert fold("Claude François") == fold("claude francois")
    assert fold("Fòrabanda") == "forabanda"


def test_the_fold_treats_punctuation_as_a_separator():
    assert fold("Khazad-dûm") == "khazad dum"
    assert fold("skee_mask_slow_music_128") == "skee mask slow music 128"
    assert fold("  spaced   out  ") == "spaced out"


def test_the_fold_keeps_marks_that_are_part_of_the_letter():
    """Dropping them would collide two different names, which is worse than leaving one unmatched."""
    assert fold("かたぎり") == "かたぎり"
    assert fold("かたぎり") != fold("かたきり")
    assert fold("Ø") == "ø"


# -- credits ---------------------------------------------------------------

@pytest.mark.parametrize("line,expected", [
    ("Califato ¾ & Ángeles Toledano", ["Califato ¾", "Ángeles Toledano"]),
    ("Acid Arab feat. Cem Yıldız", ["Acid Arab", "Cem Yıldız"]),
    ("Acid Arab ft. Cem Yıldız", ["Acid Arab", "Cem Yıldız"]),
    ("A featuring B", ["A", "B"]),
    ("A vs B", ["A", "B"]),
    ("A vs. B", ["A", "B"]),
    ("A x B", ["A", "B"]),
    ("Solo Artist", ["Solo Artist"]),
])
def test_credits_split_on_the_separators_the_library_uses(line, expected):
    assert credits(line) == expected


def test_a_name_containing_a_lone_x_is_not_split_in_two():
    """The `x` separator needs its spaces, or Malcolm X becomes Malcolm."""
    assert credits("Malcolm X") == ["Malcolm X"]


@pytest.mark.parametrize("one, other", [
    ("Altinbas x Cirkle", "Altinbas & Cirkle"),
    ("Altinbas x Cirkle", "Altinbas, Cirkle"),
    ("A feat. B", "A & B"),
    ("Rødhåd", "Rødhåd & Vril"),
    ("Dettmann | Klock", "Marcel Dettmann & Ben Klock"),
    ("Ø [Phase]", "Ø [Phase]"),
])
def test_two_spellings_of_one_credit_are_one_credit(one, other):
    """The files disagree about how a collaboration is written, and the collection gets the track twice."""
    assert same_credit(one, other) is True
    assert same_credit(other, one) is True


@pytest.mark.parametrize("one, other", [
    ("Altinbas", "Phara"),
    ("A & B", "A & C"),
    ("Marcel Dettmann", "Ben Klock"),
    ("", "Altinbas"),
])
def test_two_credits_naming_different_people_are_not_one_credit(one, other):
    assert same_credit(one, other) is False


def test_two_tracks_that_name_nobody_are_matched_on_title_and_length_alone():
    """A white label credits no one, and that is not evidence against the match — the title and the length
    have already carried it."""
    assert same_credit("", "") is True


def test_a_solo_artist_is_not_the_namesake_whose_name_contains_it():
    """`X` is a word of `Malcolm X`, so a bare subset rule would take one person for the other. A credit is
    only allowed to name fewer people when the other names more than one, which is what stops it."""
    assert same_credit("Malcolm X", "X") is False
    assert same_credit("Malcolm X", "Malcolm") is False


def test_a_repeated_credit_is_counted_once():
    assert credits("A & A") == ["A"]


def test_the_primary_artist_is_the_one_the_credit_leads_with():
    assert primary_artist("Acid Arab feat. Cem Yıldız") == "Acid Arab"
    assert primary_artist("") == ""


def test_a_featured_candidate_answers_a_request_for_the_lead_artist():
    assert artist_appears("Acid Arab", r"M\X\Acid Arab feat. Cem Yıldız - Ejma.flac") is True


def test_a_candidate_naming_one_credited_artist_answers_a_request_that_names_several():
    assert artist_appears("Acid Arab feat. Cem Yıldız", r"M\X\Acid Arab - Ejma.flac") is True
    assert artist_appears("Acid Arab feat. Cem Yıldız", r"M\X\Cem Yıldız - Ejma.flac") is True
    assert artist_appears("Acid Arab feat. Cem Yıldız", r"M\X\Someone Else - Ejma.flac") is False


def test_artist_presence_folds_accents_and_rejects_other_names():
    assert artist_appears("Claude François", r"M\Claude Francois - X.flac") is True
    assert artist_appears("Kiasmos", r"M\Kiasmos & Someone - X.flac") is True
    assert artist_appears("Kiasmos", r"M\Blurred\X.flac") is False


def test_the_artist_is_found_in_the_folder_when_the_name_omits_it():
    """`Artist/Album/Track` is the usual shape, so the artist is often only in the path."""
    path = r"@@uqfjk\Music\Aphex Twin\Selected Ambient Works 85-92\12 Delphium.m4a"
    assert artist_appears("Aphex Twin", path) is True
    assert artist_appears("Someone Else", path) is False


def test_a_request_with_no_artist_matches_nobody():
    assert artist_appears("", r"M\Anyone - X.flac") is False


def test_a_trailing_credit_is_not_the_mix():
    assert extract_mix("Six (Center of The Universe Remix) (feat. MD Pallavi)") == "Center of The Universe Remix"
    assert extract_mix("Six (feat. MD Pallavi)") == ""


def test_the_bare_title_drops_a_credit_on_either_side_of_the_mix():
    assert bare_title("Mask Off (feat. Kendrick Lamar) (Remix)") == "Mask Off"
    assert bare_title("Six (Center of The Universe Remix) (feat. MD Pallavi)") == "Six"
    assert bare_title("Very Never (My Mind Extends) (Edit)") == "Very Never (My Mind Extends)"


def test_containment_is_on_word_boundaries_not_substrings():
    assert appears_in("of", "often") is False
    assert appears_in("of", "Trail of Tears") is True
    assert appears_in("Xtal", "12 Xtal") is True
    assert appears_in("Xtal", "Xylophone") is False
    assert appears_in("", "anything") is False


# -- brackets --------------------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("Lask - Black Ibis [PRA005]", "Lask - Black Ibis"),
    ("UFO95 - Privation [digi only]", "UFO95 - Privation"),
    ("Artist - Title [RLG]", "Artist - Title"),
    ("Artist - Title", "Artist - Title"),
])
def test_a_trailing_code_or_marker_is_stripped(name, expected):
    assert strip_code_tail(name) == expected


@pytest.mark.parametrize("name", [
    "Ø [Phase] - Burden Of Proof",           # the bracket is the artist's name
    "Artist - Title (Vinyl - 24-96)",        # mixed case, so not a code
    "Artist - Title [FLAC - Log - Cue]",     # descriptive, not a code
])
def test_a_bracket_that_is_part_of_the_name_survives(name):
    assert strip_code_tail(name) == name


def test_a_store_title_keeps_its_master_and_loses_its_tail():
    """MusicBrainz holds these recordings bare, and a title that kept the tail resolved nothing: over ten
    tailed tracks it matched 0 recordings verbatim and 208 without the tail."""
    assert song_title("Dreams - 2004 Remaster") == "Dreams"
    assert song_title("Paranoid - 2012 - Remaster") == "Paranoid"
    assert song_title('Danger Zone - From "Top Gun" Original Soundtrack') == "Danger Zone"
    assert song_title("Bohemian Rhapsody - Remastered 2011") == "Bohemian Rhapsody"


def test_a_store_title_without_a_tail_is_left_alone():
    for title in ("Come As You Are", "Another Brick in the Wall, Pt. 2", "Song to the Siren"):
        assert song_title(title) == title


def test_a_title_is_read_back_to_the_track_and_not_the_video():
    """A shop or a video site writes what the entry is, not what the recording is: a master naming, a source,
    or the video's own label. None of those is a version to ask a peer for."""
    for title, expected in (
        ("Going Up (Remastered)", "Going Up"),
        ("Taurus (Mixed)", "Taurus"),
        ("All Star (Album Version)", "All Star"),
        ("Lowdown (Original Mix)", "Lowdown"),
        ('Men In Black (From "Men In Black" Soundtrack)', "Men In Black"),
        ("Ardina [Official Video]", "Ardina"),
        ("Ardina [PRA005]", "Ardina"),
    ):
        assert track_title(title) == expected


def test_a_title_that_is_its_own_edit_keeps_it():
    """Dropping one of these resolves the reference to the original's length, and the file that is the entry
    is then refused as too long — the version has to survive to be asked for."""
    for title, expected in (
        ("23 (Zinc VIP)", "23 (Zinc VIP)"),
        ("Bullit (Radio Edit)", "Bullit (Radio Edit)"),
        ("Laba Staifia (Ammar 808 Remix)", "Laba Staifia (Ammar 808 Remix)"),
        ("Everyday (Netsky Remix)", "Everyday (Netsky Remix)"),
    ):
        assert track_title(title) == expected


def test_a_version_the_title_already_says_is_not_written_twice():
    """`(My Mind Extends)` is part of the name, and the credit after it makes the split read it as the
    version. Only the last parenthetical is ever the version."""
    assert track_title("Very Never (My Mind Extends) (feat. Cathy Lucas)") == "Very Never (My Mind Extends)"
    assert track_title("(Something Remix)") == "(Something Remix)"


def test_the_mix_is_the_last_parenthesised_part():
    assert extract_mix("Kiasmos - Blurred (Extended Mix).flac") == "Extended Mix"
    assert extract_mix("Kiasmos - Blurred.flac") == ""
    assert extract_mix("A - B (One) (Two).flac") == "Two"
    assert extract_mix("A - B (Remix) extra.flac") == "Remix"


def test_a_credit_is_not_a_version():
    """2026-10-13: reading `(feat X)` as a mix made a request for `Galbi (feat Leïla Koumiya)` demand a
    version by that name, so the file that *is* the track came out a wrong version and was rejected."""
    assert extract_mix("KasbaH - Galbi (feat Leïla Koumiya).flac") == ""
    assert extract_mix("X - Y (ft. Someone).flac") == ""
    assert extract_mix("X - Y (featuring Someone).flac") == ""
    assert extract_mix("X - Y (with Someone).flac") == ""


# -- one version, however it is written -------------------------

@pytest.mark.parametrize("wanted, have", [
    ("Original Mix", "original_mix"),
    ("Original Mix", "ORIGINAL MIX"),
    ("Original Mix", ""),
    ("Original Version", "Original Mix"),
    ("", "original_mix"),
    ("", "Original Version"),
    ("Kate Stein Remix", "kate_stein_remix"),
    ("Victor  Ruiz  Remix", "victor ruiz remix"),
])
def test_one_version_spelled_two_ways_is_one_version(wanted, have):
    assert mix_matches(wanted, have) is True


@pytest.mark.parametrize("wanted, have", [
    ("Original Mix", "Extended Mix"),
    ("", "Victor Ruiz Remix"),
    ("Extended Mix", "Extended"),            # a named version must be that version, not part of it
    ("Extended Mix", ""),
    ("Original Mix", "Original Mix Remastered"),
    ("Kate Stein Remix", "Kate Stein Edit"),
])
def test_a_different_version_is_a_different_version(wanted, have):
    assert mix_matches(wanted, have) is False


# -- the query -------------------------------------------------------------

def test_the_query_is_the_artist_and_the_title_and_nothing_else():
    assert search_query("Kiasmos", "Blurred") == "kiasmos blurred"


def test_the_query_drops_a_mix_and_a_label_code():
    assert search_query("Lask", "Black Ibis (Extended Mix)") == "lask black ibis"
    assert search_query("Lask", "Black Ibis [PRA005]") == "lask black ibis"


def test_the_query_carries_no_genre_words():
    """Extra words return zero results, so none are ever added."""
    assert len(search_query("Kiasmos", "Blurred").split()) == 2


def test_the_query_is_folded_so_a_dropped_accent_can_still_match():
    assert search_query("Claude François", "Ne-am despărțit") == "claude francois ne am despartit"


def test_a_credit_of_several_artists_is_also_asked_one_artist_at_a_time():
    assert search_queries("Kiasmos", "Blurred") == ["kiasmos blurred"]
    assert search_queries("Soundwalk Collective, Alif Hilal", "Reverse Discourse (Edit)") == [
        "soundwalk collective alif hilal reverse discourse",
        "soundwalk collective reverse discourse",
        "alif hilal reverse discourse",
    ]


def test_the_fallback_query_keeps_the_longest_word_of_the_first_artist():
    assert fallback_query("Kendrick Lamar", "man at the garden") == "kendrick man at the garden"
    assert fallback_query("Depeche Mode, Someone Else", "Personal Jesus") == "depeche personal jesus"
    assert fallback_query("Kiasmos", "Blurred") is None


# -- the filename ----------------------------------------------------------

def test_a_filename_reads_back_into_its_parts():
    parsed = parse_filename(r"Music\FLAC\Kiasmos - Blurred (Extended Mix).flac")
    assert (parsed.artist, parsed.title, parsed.mix) == ("Kiasmos", "Blurred", "Extended Mix")


def test_the_folders_do_not_change_the_artist_or_title():
    parsed = parse_filename(r"@@x\Techno\2019\Artist - Title.flac")
    assert (parsed.artist, parsed.title, parsed.mix) == ("Artist", "Title", "")


def test_a_leading_track_number_comes_off_the_title():
    assert parse_filename(r"M\Aphex Twin\SAW\12 Delphium.m4a").title == "Delphium"
    assert parse_filename(r"M\Aphex Twin\SAW\01 Xtal.m4a").title == "Xtal"
    assert parse_filename(r"M\X\A1 - Xtal.flac").title == "Xtal"


def test_a_name_that_only_looks_like_a_track_number_keeps_its_title():
    assert parse_filename("skee_mask_slow_music_128.mp3").title == "skee_mask_slow_music_128"


def test_the_folder_above_the_track_is_carried_as_an_album_hint():
    """Artist/album/track is the usual shape, so the parent folder is the album — a hint, never a rule."""
    parsed = parse_filename(r"@@uqfjk\Music\Aphex Twin\Selected Ambient Works 85-92\12 Delphium.m4a")
    assert parsed.album_hint == "Selected Ambient Works 85-92"
    assert parsed.artist == ""


def test_a_trailing_code_is_not_part_of_the_title():
    parsed = parse_filename("Lask - She's a good girl [LASK005].m4a")
    assert parsed.artist == "Lask"
    assert parsed.title == "She's a good girl"


def test_a_name_off_the_convention_comes_back_without_an_artist():
    """Rather than a guess — the caller decides whether that is a review or a refusal."""
    parsed = parse_filename("skee_mask_slow_music_128.mp3")
    assert parsed.artist == ""
    assert parsed.title == "skee_mask_slow_music_128"


def test_the_artists_bracket_keeps_the_artist_intact():
    assert parse_filename("Ø [Phase] - Burden Of Proof.flac").artist == "Ø [Phase]"


def test_a_title_that_begins_with_a_number_keeps_both_readings():
    """`99 Luftballons` is a title, not track 99, so the unstripped reading has to survive the strip."""
    parsed = parse_filename("Nena - 99 Luftballons.mp3")

    assert (parsed.title, parsed.raw_title) == ("Luftballons", "99 Luftballons")


def test_control_characters_a_peer_sent_are_dropped_before_printing():
    assert render("p\x1b[31meer\x00") == "p[31meer"


# -- the mix survives a dot, a word that merely holds a noise word, and a dash -----


def test_a_dotted_title_keeps_its_mix():
    """The mix was read off a filename stem, so `E.T. (Tiesto Remix)` came back bare: the request asked for
    the original and the peer's remix file was refused against it."""
    assert extract_mix("E.T. (Tiesto Remix)") == "Tiesto Remix"
    assert track_title("Mr. Brightside (Jacques Lu Cont Remix)") == (
        "Mr. Brightside (Jacques Lu Cont Remix)"
    )


@pytest.mark.parametrize(("mix", "remix"), [("Score Edit", False), ("Flipside", False),
                                          ("Re-Edit", True), ("Flip", True)])
def test_a_remix_marker_must_match_whole_words(mix, remix):
    assert is_remix(mix) is remix


def test_a_remix_is_not_read_as_a_master_naming():
    """`live`, `video`, `audio` and `stream` matched inside `Alive`, `Videodrome`, `Audiophile` and
    `Streamline`, so a real remix was taken for the video's label: the version went, the reference resolved
    to the original's length, and the track's own file was refused as a length mismatch."""
    for version in ("Deliverance Remix", "Videodrome Remix", "Audiophile Remix", "Alive Remix",
                    "Streamline Rework"):
        assert names_the_master(version) is False
        assert track_title(f"Title ({version})") == f"Title ({version})"


def test_a_dash_written_version_becomes_the_version():
    """`song_title` dropped every dash tail, so on Spotify `Dreams (Remastered 2021)` kept `Remastered 2021`
    as its mix and `mix_matches` refused every candidate by name, while Deezer and YouTube read the same
    title correctly."""
    assert song_title("Faded - Extended Mix") == "Faded (Extended Mix)"
    assert track_title("Faded - Extended Mix") == "Faded (Extended Mix)"
    assert song_title("White Wedding - Pt. 1") == "White Wedding"

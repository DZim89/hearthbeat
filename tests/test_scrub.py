"""The privacy floor gets the hardest tests in the repo."""

import json
from pathlib import Path

import pytest

from house import scrub

FIXTURE_MAP = Path(__file__).parent.parent / "fixtures" / "token_map.fixture.json"


@pytest.fixture()
def tmap():
    return scrub.load_map(FIXTURE_MAP)


def test_every_alias_is_scrubbed(tmap):
    text = " ".join(a for e in tmap.entries for a in e.aliases)
    out, hits = scrub.apply_map(text, tmap)
    assert hits >= len([a for e in tmap.entries for a in e.aliases])
    scrub.assert_clean(out, tmap)  # must not raise


def test_case_and_possessive_variants(tmap):
    alias = tmap.entries[0].aliases[0]
    text = f"{alias.upper()} left {alias.lower()}'s bag at school with {alias.title()}"
    out, hits = scrub.apply_map(text, tmap)
    assert hits == 3
    scrub.assert_clean(out, tmap)


def test_idempotent(tmap):
    text = "Pick up " + tmap.entries[0].aliases[0] + " at 3pm"
    once, _ = scrub.apply_map(text, tmap)
    twice, hits2 = scrub.apply_map(once, tmap)
    assert once == twice
    assert hits2 == 0


def test_roundtrip_rehydrates(tmap):
    entry = next(e for e in tmap.entries if e.aliases)
    text = f"Tell {entry.aliases[0]} that dinner moved"
    scrubbed, _ = scrub.apply_map(text, tmap)
    assert entry.token in scrubbed
    restored = scrub.rehydrate(scrubbed, tmap)
    assert entry.aliases[0] in restored


def test_entity_ids_rewritten_both_ways(tmap):
    pairs = tmap.entity_pairs()
    assert pairs, "fixture map must exercise entity id mapping"
    real, pseudo = pairs[0]
    scrubbed, _ = scrub.apply_map(f"pause {real} now", tmap)
    assert pseudo in scrubbed and real not in scrubbed
    assert real in scrub.rehydrate(scrubbed, tmap)


def test_assert_clean_raises_on_leak(tmap):
    alias = tmap.entries[0].aliases[0]
    with pytest.raises(scrub.ScrubLeakError):
        scrub.assert_clean(f"an email mentioning {alias} verbatim", tmap)


def test_substring_names_do_not_overfire(tmap):
    # An alias must not match inside an unrelated word.
    alias = tmap.entries[0].aliases[0]
    out, hits = scrub.apply_map(f"the {alias}ish weather", tmap)
    assert hits == 0


def test_redact_spans():
    out = scrub.redact_spans("call Mrs. Alvarez at 555-0142", ["Mrs. Alvarez", "555-0142"])
    assert "Alvarez" not in out and "555-0142" not in out
    assert "[[REDACTED_0]]" in out and "[[REDACTED_1]]" in out


def test_redact_spans_keeps_tokens_whole():
    text = "[[P_KID2]] owes $12. Coach KID2, P_KID2"
    out = scrub.redact_spans(text, ["P_KID2", "[[P_KID2]]", "Coach KID2"], frozenset(["[[P_KID2]]"]))
    assert out == "[[P_KID2]] owes $12. [[REDACTED_2]], [[REDACTED_0]]"
    assert scrub.redact_spans("Ask [[P_DAD]] Ruiz", ["[[P_DAD]] Ruiz"]) == "Ask [[REDACTED_0]]"


@pytest.mark.parametrize("text, spans, out", [
    ("Ask Jane Doe.", ["Jane", "Jane Doe"], "Ask [[REDACTED_1]]."),        # longest wins
    ("Ask Coach Jane Doe.", ["Coach Jane", "Jane Doe"], "Ask [[REDACTED_0]]."),
    ("ask mr. kowal\nor Mr.\nKowal", ["Mr. Kowal"], "ask [[REDACTED_0]]\nor [[REDACTED_0]]"),
    ("Will will swim. Beach day, Bea!", ["Will", "Bea"], "[[REDACTED_0]] will swim. Beach day, [[REDACTED_1]]!"),
    ("MsLund wrote", ["Lund"], "Ms[[REDACTED_0]] wrote"),                  # glued: still goes
    ("Coach Bram, CoachBram", ["Bram"], "Coach [[REDACTED_0]], Coach[[REDACTED_0]]"),
    ("Trip May 3 or 4th of May. Thanks, May", ["May"], "Trip May 3 or 4th of May. Thanks, [[REDACTED_0]]"),
    ("Trip on May 3", ["May"], "Trip on May 3"),
    ("Due May 3, 2027", ["May"], "Due May 3, 2027"),
    ("Open May 3-5", ["May"], "Open May 3-5"),
    ("Open 3-5 May", ["May"], "Open 3-5 May"),
    ("Sale in May 2027", ["May"], "Sale in May 2027"),
    ("Back on 3rd of May", ["May"], "Back on 3rd of May"),
    ("Out by May 3.", ["May"], "Out by May 3."),
    ("Call May 555-0100", ["May"], "Call [[REDACTED_0]] 555-0100"),
    ("Call May 12 555 0100", ["May"], "Call [[REDACTED_0]] 12 555 0100"),
    ("Call May (509) 555-0100", ["May"], "Call [[REDACTED_0]] (509) 555-0100"),
    ("Ask May 5:30 today", ["May"], "Ask [[REDACTED_0]] 5:30 today"),
    ("Ask May 5 pm today", ["May"], "Ask [[REDACTED_0]] 5 pm today"),
    ("555-0100 May", ["May"], "555-0100 [[REDACTED_0]]"),
    ("At 5:30 May left", ["May"], "At 5:30 [[REDACTED_0]] left"),
    ("Room 14B May", ["May"], "Room 14B [[REDACTED_0]]"),
    ("Lund and MsLund, xjane doe", ["Lund", "Jane Doe"],
     "[[REDACTED_0]] and Ms[[REDACTED_0]], x[[REDACTED_1]]"),
    ("Ask Kowalski or the Kowalskis", ["Kowalski"], "Ask [[REDACTED_0]] or the [[REDACTED_0]]s"),
    ("Call 555-0100 or 555-0100x23", ["555-0100"], "Call [[REDACTED_0]] or [[REDACTED_0]]x23"),
    ("Meet [[MOREAU]] at 4", ["MOREAU"], "Meet [[REDACTED_0]] at 4"),      # not one of ours
    ("Call [[P_DAD]] Ruiz", ["DAD]] Ruiz"], "Call [[REDACTED_0]]"),         # no half token
])
def test_redact_spans_leaves_no_piece(text, spans, out):
    assert scrub.redact_spans(text, spans) == out


def test_hashed_scan_detects_leak_without_plaintext(tmap):
    hashes = set(scrub.salted_alias_hashes(tmap))
    alias = tmap.entries[0].aliases[0]
    assert scrub.scan_hashed(f"planning around {alias} today", tmap.salt, hashes) > 0
    assert scrub.scan_hashed("a perfectly clean sentence", tmap.salt, hashes) == 0
    # the hash list itself reveals nothing:
    for h in hashes:
        assert alias.lower() not in h


def test_multiword_alias_single_word_leak_detected(tmap):
    multi = next((a for e in tmap.entries for a in e.aliases if " " in a), None)
    assert multi, "fixture map should include a multi-word alias"
    surname = multi.split()[-1]
    hashes = set(scrub.salted_alias_hashes(tmap))
    assert scrub.scan_hashed(f"the {surname} family", tmap.salt, hashes) > 0


def test_identifier_concatenations_scrubbed(tmap):
    # The e2e3 leak class: names glued to suffixes inside entity ids pass a
    # word-boundary regex. Person aliases >=5 chars now scrub as substrings.
    out, hits = scrub.apply_map("sensor.rileys_tablet_battery and person.caseyz", tmap)
    assert "riley" not in out.lower() and "casey" not in out.lower()
    assert hits >= 2
    scrub.assert_clean(out, tmap)
    with pytest.raises(scrub.ScrubLeakError):
        scrub.assert_clean("device_tracker.hartwellfamily_hub", tmap)


def test_unknown_token_smuggling_detected(tmap):
    # A model-invented [[P_CASEY]] must NOT be treated as a safe token — its
    # inner text is scanned like plain text (the [[P_DONNY]] incident).
    with pytest.raises(scrub.ScrubLeakError):
        scrub.assert_clean("[[P_CASEY]] is currently home", tmap)
    hashes = set(scrub.salted_alias_hashes(tmap))
    assert scrub.scan_hashed("[[P_CASEY]] is home", tmap.salt, hashes,
                             known_tokens=tmap.tokens()) > 0
    assert scrub.scan_hashed("[[P_MOM]] is home", tmap.salt, hashes,
                             known_tokens=tmap.tokens()) == 0  # known token: safe
    scrub.assert_clean("[[P_MOM]] is home and [[REDACTED_0]] called", tmap)


def test_rehydrate_longest_first_prefix_ids():
    tmap = scrub.TokenMap(version=1, salt="s", entries=[
        scrub.MapEntry(token="[[A]]", kind="other", aliases=[],
                       entity_ids={"media_player.real_tv": "media_player.tv",
                                   "media_player.real_tv_2": "media_player.tv_2"}),
    ])
    out = scrub.rehydrate("pause media_player.tv_2 now", tmap)
    assert "media_player.real_tv_2" in out


def test_generic_placeholder_aliases_arm_no_hashes():
    # "Grandma"/"Dad"/"Mom" style placeholder aliases stay for rehydration but
    # must never arm hashes — models write those words in ordinary prose.
    # (Live incident: planner prose for [[P_GRANDMA]] blocked a real run.)
    tmap = scrub.TokenMap(version=1, salt="s", entries=[
        scrub.MapEntry(token="[[P_GRANDMA]]", kind="person", aliases=["Grandma"]),
        scrub.MapEntry(token="[[P_DAD]]", kind="person", aliases=["Dad", "Rutherford"]),
    ])
    hashes = set(scrub.salted_alias_hashes(tmap))
    assert scrub._hash("s", "grandma") not in hashes
    assert scrub._hash("s", "dad") not in hashes
    assert scrub._hash("s", "rutherford") in hashes  # real names still armed
    assert scrub.scan_hashed("dinner at Grandma's with dad", "s", hashes) == 0
    assert scrub.scan_hashed("call Rutherford today", "s", hashes) == 1
    # rehydration still works for the placeholder:
    assert scrub.rehydrate("[[P_GRANDMA]]", tmap) == "Grandma"


def test_map_file_shape_validated(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": 1, "salt": "s", "entries": [
        {"token": "not-a-token", "kind": "person", "aliases": ["X"]}
    ]}))
    with pytest.raises(ValueError):
        scrub.load_map(bad)

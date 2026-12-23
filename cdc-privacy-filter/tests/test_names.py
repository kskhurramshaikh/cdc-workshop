"""Names on web pages and statements. A stand-in model that only knows a name when its line is shown alone."""
import os
import re
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cdc_privacy_filter import ContextMap, NoOpModelBackend, PrivacyFilter  # noqa: E402
from cdc_privacy_filter import model_backend as M  # noqa: E402


class LineOnly:
    """Finds NAMES (normal capitals only) in a one-line text and nothing in a longer one."""
    NAMES = ("Sana Mirza", "John Miller")

    def __call__(self, texts, **kw):
        out = [[] if "\n" in t else [{"entity_group": "private_person", "score": 0.99, "word": n, "start": m.start(), "end": m.end()}
                                     for n in self.NAMES for m in re.finditer(n, t)] for t in texts]
        return out


def pf(**kw):
    b = M.OpenAIPrivacyFilterBackend(**kw)
    b._pipeline = LineOnly()
    return PrivacyFilter(context_map=ContextMap(), model_backend=b)


PAGE = '- button "john.miller Lite"\n- text: John Miller\n- button "Billing"\n- cell "125,000.00"'
STATEMENT = "03-NOV-26  IBFT FROM SANA MIRZA HBL   45,000.00   295,000.00\n09-NOV-26  CASH WITHDRAWAL   20,000.00   275,000.00"


def test_names_lost_in_a_long_page_are_found_line_by_line():
    assert "John Miller" in pf(check_lines=False).redact(PAGE)
    out = pf().redact(PAGE)
    assert not re.search("john|miller", out, re.I) and 'Lite"' in out and "Billing" in out and "125,000.00" in out


def test_names_in_capitals_on_a_statement_and_nothing_else():
    out = pf().redact(STATEMENT)
    assert "SANA" not in out and "MIRZA" not in out
    assert all(x in out for x in ("IBFT FROM", "HBL", "45,000.00", "295,000.00", "CASH WITHDRAWAL", "275,000.00"))


def test_unmasking_gives_back_the_same_text():
    for text in (PAGE, STATEMENT):
        f = pf()
        assert f.deredact(f.redact(text)) == text


def test_rewritten_line_keeps_every_position():
    line = '- text: sana.mirza PAID BY JOHN MILLER see app.example.com or a.b@bank.example'
    new = M._as_prose(line)
    assert len(new) == len(line) and "Sana Mirza" in new and "John Miller" in new
    assert "app.example.com" in new and "a.b@bank.example" in new


def test_a_name_that_narrowly_loses_is_not_thrown_away():
    labels = {0: "O", 1: "B-private_person", 2: "E-private_person", 3: "private_date"}

    def tok(i, *scores):
        return {"scores": np.array(scores), "index": i, "word": "x", "start": i * 2, "end": i * 2 + 1}
    got = M._unsure_people([tok(1, .7, .2, .1, 0), tok(2, .72, .05, .23, 0), tok(3, .95, .02, .03, 0), tok(4, .1, .9, 0, 0)], labels, 0.2)
    assert [(g["start"], g["end"]) for g in got] == [(2, 5)]                  # the clear name (4) comes from the model itself


def test_known_names_are_masked_in_every_spelling():
    f = PrivacyFilter(context_map=ContextMap(), model_backend=NoOpModelBackend())
    f.known_names = {"Areeba Nadeem"}
    out = f.redact("areeba.nadeem anadeem AREEBA NADEEM Areeba Nadeem, academy and nadeemabad")
    assert not re.search(r"areeba|\b\w?nadeem\b", out, re.I) and "academy and nadeemabad" in out


def test_a_lone_capitals_word_or_banking_phrase_from_a_line_is_not_a_name():
    assert not any(map(M._could_be_a_name, ("KARACHI", "PROFIT", "GLAXO", "YIELD SCHEME", "CDC HOUSE", "Chq Chgs", "rtgs")))
    assert all(map(M._could_be_a_name, ("SANA MIRZA", "Ayesha", "john.miller", "asiddiqui")))


def test_a_banking_word_beside_a_name_stays_readable():
    class Whole(LineOnly):
        NAMES = ("RTGS Outward Tran", "TRUSTEE Sana Mirza")

        def __call__(self, texts, **kw):
            if len(texts) == 1 and "\n" in texts[0]:           # the page: only the name, plus an unsure "PKR"
                t = texts[0]
                return [[{"entity_group": g, "score": s, "word": w, "start": t.index(w), "end": t.index(w) + len(w)}
                         for g, s, w in (("private_person", 0.99, "Sana Mirza"), (M.UNSURE_PERSON, 0.3, "PKR"))]]
            return super().__call__(texts, **kw)
    b = M.OpenAIPrivacyFilterBackend()
    b._pipeline = Whole()
    text = "RTGS Outward Tran 3,140,000.00\nCDC TRUSTEE Sana Mirza\nbalance PKR"
    assert [s.text for s in b.detect(text)] == ["Sana Mirza"]

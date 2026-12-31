import json

import pytest

from app import db, index
from app.tools import speaker_load

from .fake_gemini import call, results, verdict


def ask(client, question, conversation=None):
    r = client.post("/api/chat", json={"question": question, "conversation": conversation})
    assert r.status_code == 200, r.text
    events = [json.loads(line) for line in r.text.splitlines()]
    return events[0]["conversation"], next(e["message"] for e in events if "message" in e), [e["step"] for e in events if "step" in e]


def test_checked_answer_streams_in_pieces_before_the_final_message(user, manual, gemini):
    wiring, _, _ = ids(manual)
    text = f"## Wiring\n\nSpeaker line COM aur 100V par lagaiye, phir amplifier ko band karke dobara chalaiye [{wiring}]."
    gemini.script = [call(("read_page", {"document_id": manual["id"], "page": 1})),
                     call(("submit_answer", {"kind": "answer", "answer": text})), verdict()]
    r = user.post("/api/chat", json={"question": "terminals?", "conversation": None})
    events = [json.loads(line) for line in r.text.splitlines()]
    kinds = ["delta" if "delta" in e else "message" if "message" in e else "other" for e in events]
    deltas = [e["delta"] for e in events if "delta" in e]
    message = next(e["message"] for e in events if "message" in e)
    assert len(deltas) > 1 and "".join(deltas) == message["content"]
    assert kinds.index("message") > max(i for i, k in enumerate(kinds) if k == "delta")  # the full message comes last


def ids(manual):
    items = db.rows("SELECT id, kind, page FROM items WHERE doc = :d ORDER BY id", d=manual["id"])
    return (next(f"P{i['id']}" for i in items if i["kind"] == "text" and i["page"] == 1),
            next(f"P{i['id']}" for i in items if i["kind"] == "text" and i["page"] == 2),
            next(f"F{i['id']}" for i in items if i["kind"] == "figure"))


def test_full_loop_searches_looks_at_drawing_and_checks(user, manual, gemini):
    wiring, _, figure = ids(manual)
    gemini.script = [
        call(("search_manuals", {"query": "connect speakers", "product": "ABC-1000"}), ("lookup_specs", {"product": "ABC-1000"})),
        call(("view_drawing", {"figure_id": figure})),
        call(("submit_answer", {"kind": "answer", "answer": f"Speaker line COM aur 100V par lagaiye [{wiring}].", "figures": [figure]})),
        verdict()]
    _, m, steps = ask(user, "ABC-1000 me speaker kaise lagaye?")
    assert m["content"] == "Speaker line COM aur 100V par lagaiye [1]."
    assert m["sources"][0]["id"] == wiring and m["figures"][0]["id"] == figure and m["review"] is None
    assert steps[0].startswith("Searching") and "Looking at a drawing" in steps
    assert "trace" not in m and "usage" not in m
    assert user.get(m["figures"][0]["url"]).headers["content-type"] == "image/png"

    first, second, third, check = gemini.requests
    assert first["toolConfig"]["functionCallingConfig"]["mode"] == "ANY"
    assert first["generationConfig"]["thinkingConfig"]["thinking_level"].lower() == "medium"
    assert not {"temperature", "topP", "maxOutputTokens"} & set(first["generationConfig"])
    replies = results(second)
    assert [r["id"] for r in replies] == ["c0-search_manuals", "c1-lookup_specs"]
    assert second["contents"][-2]["parts"][0]["thoughtSignature"] == "c2lnbmF0dXJl"
    image = results(third)[0]
    assert image["response"]["image"]["$ref"] == image["parts"][0]["inline_data"]["display_name"]
    assert any("inlineData" in p for p in check["contents"][0]["parts"])


def test_unsupported_answer_is_sent_back_then_corrected(user, manual, gemini):
    _, spec, _ = ids(manual)
    gemini.script = [
        call(("search_manuals", {"query": "power output", "product": "ABC-1000"})),
        call(("submit_answer", {"kind": "answer", "answer": f"It gives 500 W [{spec}]."})), verdict(False, ["500 W is not in the evidence"]),
        call(("submit_answer", {"kind": "answer", "answer": f"It gives 100 W RMS [{spec}]."})), verdict()]
    _, m, _ = ask(user, "ABC-1000 power output?")
    assert m["content"] == "It gives 100 W RMS [1]."
    assert "500 W is not in the evidence" in results(gemini.requests[3])[0]["response"]["error"]


def test_answer_that_never_passes_is_withheld_and_reviewed(user, admin, manual, gemini):
    _, spec, _ = ids(manual)
    bad = call(("submit_answer", {"kind": "answer", "answer": f"It gives 500 W [{spec}]."}))
    gemini.script = [call(("search_manuals", {"query": "power output"})), bad, verdict(False, ["no"]), bad, verdict(False, ["no"])]
    _, m, _ = ask(user, "How strong is ABC-1000?")
    assert m["kind"] == "not_found" and "500 W" not in m["content"] and m["review"]
    r = next(r for r in admin.get("/api/reviews").json() if r["question"] == "How strong is ABC-1000?")
    assert admin.post(f"/api/reviews/{r['id']}/close", json={"note": "ok"}).status_code == 200
    assert r["id"] not in [x["id"] for x in admin.get("/api/reviews").json()]


def test_made_up_or_missing_sources_are_refused(user, manual, gemini):
    _, spec, _ = ids(manual)
    gemini.script = [
        call(("search_manuals", {"query": "power output"})),
        call(("submit_answer", {"kind": "answer", "answer": "It gives 100 W [P999999]."})),
        call(("submit_answer", {"kind": "answer", "answer": f"It gives 100 W [{spec}]."})), verdict()]
    assert ask(user, "ABC-1000 watts?")[1]["content"].endswith("[1].")
    assert "never returned" in results(gemini.requests[2])[0]["response"]["error"]


def test_values_cannot_skip_the_check_as_small_talk(user, manual, gemini):
    gemini.script = [call(("submit_answer", {"kind": "chat", "answer": "It is about 500 W."})),
                     call(("submit_answer", {"kind": "chat", "answer": "Hello!"}))]
    assert ask(user, "hi")[1]["content"] == "Hello!"


def test_no_drawing_unless_the_answer_refers_to_one(user, manual, gemini):
    wiring, _, figure = ids(manual)
    gemini.script = [call(("read_page", {"document_id": manual["id"], "page": 1})),
                     call(("submit_answer", {"kind": "answer", "answer": f"Use COM and 100V [{wiring}]."})), verdict()]
    assert ask(user, "terminals?")[1]["figures"] == []


def test_drawing_shown_when_the_answer_refers_to_it(user, manual, gemini):
    wiring, _, figure = ids(manual)
    gemini.script = [call(("read_page", {"document_id": manual["id"], "page": 1})),
                     call(("submit_answer", {"kind": "answer", "answer": f"Use COM and 100V [{wiring}], see drawing [{figure}].",
                                             "figures": [figure]})), verdict()]
    assert [f["id"] for f in ask(user, "terminals?")[1]["figures"]] == [figure]


def test_electrical_risk_goes_to_an_engineer(user, manual, gemini):
    wiring, _, _ = ids(manual)
    gemini.script = [call(("search_manuals", {"query": "mains"})),
                     call(("submit_answer", {"kind": "answer", "answer": f"Switch off first [{wiring}]."})), verdict(risk=True)]
    assert ask(user, "mains wiring?")[1]["review"]


def test_question_back_keeps_history(user, manual, gemini):
    gemini.script = [call(("submit_answer", {"kind": "question", "answer": "Which model is it?"}))]
    cid, m, _ = ask(user, "speaker not working")
    assert m["kind"] == "question"
    gemini.script = [call(("submit_answer", {"kind": "chat", "answer": "Thanks."}))]
    ask(user, "ABC-1000", cid)
    assert [c["parts"][0]["text"] for c in gemini.requests[-1]["contents"]] == ["speaker not working", "Which model is it?", "ABC-1000"]


def test_step_limit_forces_an_answer(user, manual, gemini):
    from app.config import settings
    n = settings().agent_max_steps
    gemini.script = [call(("list_manuals", {}))] * (n - 1) + [call(("submit_answer", {"kind": "not_found", "answer": "Not covered."}))]
    assert ask(user, "loop")[1]["content"] == "Not covered."
    assert gemini.requests[-1]["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"] == ["submit_answer"]


@pytest.mark.parametrize("failure", [True, "all"])  # answers only, or embeddings too
def test_gemini_failure_falls_back_to_search(user, manual, gemini, failure):
    gemini.fail = failure
    _, m, _ = ask(user, "ABC-1000 speaker line terminals")
    assert m["mode"] == "search" and m["notice"] and m["sources"] and m["figures"]


def test_unknown_model_is_flagged(manual):
    assert index.search("wiring for XYZ-9999")["unknown_products"] == ["XYZ-9999"]


def test_speaker_load():
    r = speaker_load("line_100v", 8, 15, amplifier_watts=100)
    assert r["total_watts"] == 120 and r["load_ohms"] == 83.3 and "more than" in r["problems"][0]
    assert speaker_load("line_100v", 8, 15, amplifier_watts=160)["problems"] == []
    r = speaker_load("low_impedance", 4, 10, amplifier_watts=60, ohms_each=8, amplifier_min_ohms=4)
    assert r["load_ohms"] == 2 and "below" in r["problems"][0]
    assert speaker_load("low_impedance", 2, 10, ohms_each=8, connection="series")["load_ohms"] == 16
    assert "error" in speaker_load("low_impedance", 2, 10) and "error" in speaker_load("line_100v", 0, 10)

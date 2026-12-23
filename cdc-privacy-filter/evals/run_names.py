"""Miss rates for names. python evals/run_names.py tune|held [--old] [--save spans.json]
--old switches off the line pass and the unsure-name rescue, which is how Sarhad worked before."""
import json
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
import names_testset as T  # noqa: E402
from cdc_privacy_filter import ContextMap, PrivacyFilter  # noqa: E402
from cdc_privacy_filter import model_backend as M  # noqa: E402


def main(which, old=False, save=None):
    b = M.OpenAIPrivacyFilterBackend(check_lines=not old)
    if old:
        M._unsure_people = lambda *a: []
    b._ensure_loaded()
    f = PrivacyFilter(context_map=ContextMap(), model_backend=b)
    f.collect_spans("warm up")
    docs, found = T.build(which), {}
    t = time.time()
    for d in docs:
        found[d["text"]] = f.collect_spans(d["text"])
    took = time.time() - t
    out = {"set": which, "version": "old" if old else "new", **T.score(docs, found.get), "seconds": round(took, 1),
           "characters": sum(len(d["text"]) for d in docs)}
    print(json.dumps(out))
    if save:
        Path(save).write_text(json.dumps([[d["id"], [list(s) for s in found[d["text"]]]] for d in docs]))
    seen = set()
    for d in docs:
        hidden = {i for s in found[d["text"]] for i in range(s.start, s.end)}
        for s, e, form in d["names"]:
            if not all(i in hidden or not d["text"][i].isalnum() for i in range(s, e)):
                a = d["text"].rfind("\n", 0, s) + 1
                seen.add((d["kind"], form, d["text"][a:d["text"].find("\n", e)].strip()[:90]))
    if not old:
        for x in sorted(seen):
            print("  missed", x)


if __name__ == "__main__":
    a = sys.argv[1:]
    main(a[0], "--old" in a, a[a.index("--save") + 1] if "--save" in a else None)

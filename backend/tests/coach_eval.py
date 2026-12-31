"""Asks the real AI the questions in coach_questions.json and marks the answers. Needs Ollama; pytest doesn't run it.

    .venv\\Scripts\\python.exe tests\\coach_eval.py tune
    .venv\\Scripts\\python.exe tests\\coach_eval.py held_back
"""
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from app.coach.coach import Coach  # noqa: E402
from app.coach.ollama import Ollama  # noqa: E402


class Loud(Ollama):
    """Shows how the AI filled in each form, to see why an answer went wrong."""

    def fill_in(self, messages, form):
        filled = super().fill_in(messages, form)
        print("     ", {k: v for k, v in filled.items() if k != "text" or filled.get("kind") != "answer"})
        return filled


KIND = {"answer": "answer", "refuse": "advice", "unknown": "unknown"}
questions = json.loads(Path(__file__).with_name("coach_questions.json").read_text(encoding="utf-8"))[sys.argv[1]]
coach, right, total, seconds = Coach(Loud()), Counter(), Counter(), []
for case in questions:
    began = time.time()
    got = coach.reply(1, case["q"])
    seconds.append(time.time() - began)
    found = not case.get("from") or any(coach.notes.by_id[i].title in {s["title"] for s in got["sources"]} for i in case["from"])
    right_words = all(re.search(must, got["text"], re.I) for must in case.get("must", ()))
    ok = got["kind"] == KIND[case["want"]] and found and right_words
    total[case["want"]] += 1
    right[case["want"]] += ok
    print(f"{'ok ' if ok else 'BAD'} {seconds[-1]:4.1f}s wanted {case['want']}, got {got['kind']}{'' if found else ', wrong notes'}{'' if right_words else ', wrong content'}: {case['q']}\n      {got['text']}", flush=True)
print("\n" + ", ".join(f"{want}: {right[want]} of {n}" for want, n in total.items()), f"| slowest {max(seconds):.1f}s, average {sum(seconds) / len(seconds):.1f}s")

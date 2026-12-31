"""What the Coach knows: the lessons and guides, cut into short passages, and a search by meaning."""
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from ..config import CONTENT_PATH, GUIDES_PATH

# How alike a question and a passage must be, from 0 to 1. Chosen with the questions in tests/coach_questions.json.
# It keeps out most questions about other things, and the AI turns away the rest.
CLOSE = 0.575
MOST, SPREAD = 4, 0.12  # at most this many passages, and none this much further than the closest


@dataclass(frozen=True)
class Passage:
    id: str
    title: str
    text: str
    link: str  # the page in the app that it is about
    asks: tuple[str, ...] = ()  # questions it answers


def load() -> list[Passage]:
    lessons = json.loads(CONTENT_PATH.read_text(encoding="utf-8"))["lessons"]
    found = [Passage(l["id"], l["title"], "\n".join(l["body"]), f"#/learn/{l['id']}", tuple(l["asks"])) for l in lessons]
    guides = re.sub(r"<!--.*?-->", "", GUIDES_PATH.read_text(encoding="utf-8"), flags=re.S)
    for topic in re.split(r"^# ", guides, flags=re.M)[1:]:
        heading, *parts = re.split(r"^## ", topic, flags=re.M)
        link = heading.split("|")[1].strip()
        for part in parts:
            title, asks, text = part.split("\n", 2)
            found.append(Passage(re.sub(r"\W+", "-", title.lower()).strip("-"), title.strip(), text.strip(), link,
                                 tuple(re.findall(r"[^?]+\?", asks.removeprefix("? ")))))
    return found


def unit(vector: list[float]) -> list[float]:
    length = math.hypot(*vector)
    return [x / length for x in vector]


class Notes:
    def __init__(self, embed: Callable[[list[str]], list[list[float]]]):
        """`embed` turns texts into vectors that point the same way when the texts mean similar things."""
        self.embed = embed
        self.passages = load()
        self.by_id = {p.id: p for p in self.passages}
        self.vectors: list[tuple[Passage, list[float]]] | None = None  # for each passage, its text and its questions

    def scores(self, question: str) -> list[tuple[float, Passage]]:
        """Every passage with how close it is to the question, closest first."""
        if self.vectors is None:  # once, when the first question arrives
            texts = [(p, f"search_document: {p.title}\n{p.text}") for p in self.passages]
            texts += [(p, f"search_query: {ask.strip()}") for p in self.passages for ask in p.asks]
            self.vectors = [(p, unit(v)) for (p, _), v in zip(texts, self.embed([t for _, t in texts]))]
        asked = unit(self.embed([f"search_query: {question}"])[0])
        best: dict[Passage, float] = {}
        for passage, vector in self.vectors:
            best[passage] = max(best.get(passage, 0), sum(a * b for a, b in zip(asked, vector)))
        return sorted(((score, passage) for passage, score in best.items()), key=lambda pair: -pair[0])

    def search(self, *questions: str) -> list[Passage]:
        """The passages closest to any of the questions, or none if nothing is close."""
        best: dict[Passage, float] = {}
        for question in questions:
            for score, passage in self.scores(question):
                best[passage] = max(score, best.get(passage, 0))
        needed = max(CLOSE, max(best.values()) - SPREAD)
        return [p for p in sorted(best, key=best.get, reverse=True)[:MOST] if best[p] >= needed]

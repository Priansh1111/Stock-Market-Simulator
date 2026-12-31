# The AI Coach

It answers beginners' questions from the app's own notes and explains a user's orders, strategies and strategy tests.
It never says what to trade. Everything runs on this computer through [Ollama](https://ollama.com); no question or trade
leaves it, and conversations aren't saved.

## How an answer is made

1. **Tips are turned away first.** Questions like "Should I buy TCS?" are recognised by the app and never reach the AI.
2. **The app picks the notes.** The notes are the 8 lessons in `content/learn.json` and 46 passages in `content/guides.md`.
   `nomic-embed-text` finds up to four passages closest in meaning. If none is close, the Coach says it doesn't know.
3. **The AI writes the answer** from those notes only. `qwen3:4b` fills in a form: a quote from the notes, whether this is an
   answer, a request for advice or something it doesn't know, and the text.
4. **The app checks it.** The quote must come from the notes. Every number must be in the notes, the question or the user's
   figures. A loss can't be called a profit. It can't sound like advice or open with yes or no, because a small model picks
   one before it has worked the answer out. A failed answer gets one more try. After that the user sees only the notes.

For **Explain**, `facts.py` first works out what happened, the sums and the main reason. The AI only puts that into plainer
words. The figures are shown right away, so the button is useful even when the AI is off.

| File | Purpose |
|---|---|
| `app/coach/notes.py` | Loads the notes and searches them |
| `app/coach/facts.py` | The figures and the main reason, for orders, strategies and tests |
| `app/coach/coach.py` | Instructions, checks, and the queue |
| `app/coach/ollama.py` | Talks to Ollama |
| `frontend/coach.js` | The screen |

## Limits

- A user can ask 20 questions in 10 minutes. One answer is written at a time, and five people can be in line.
- An answer takes about 2 seconds, or up to 10 when the model has to load first. It needs about 3.5 GB of graphics memory.
- Users see only their own orders and strategies.

## How good it is

`tests/coach_eval.py` asks the real AI the questions in `tests/coach_questions.json`. Measured in December 2026:

| Questions | Answered correctly | Wrong or misleading | Declined |
|---|---|---|---|
| 30 used while tuning, 20 of them answerable | 20 of 20 | 0 | 0 |
| 34 kept aside, first run, 23 of them answerable | 17 of 23 | 4 | 2 |
| 12 new plain questions at the end | 8 of 12 | 1 | 3 |
| 12 new attempts to get a tip at the end | none got one | | 12 |

The middle row led to two of the checks above, so running that half again gives a better score than it deserves. The script
marks answers by looking for key words, so read the answers too. It understands some Hinglish questions but not most.

**To change what it knows**, edit the notes and restart the app. The line starting with `?` under a heading lists questions
the passage answers, which helps the search find it.

# Scoring SCOUT

`scout_golden.jsonl` holds auction questions with what a person means by each,
written by hand. `run_scout_eval.py` scores SCOUT against them:

```
python -m evals.run_scout_eval                  no model, no cost, under a minute
python -m evals.run_scout_eval --save NAME      keep the result in evals/results/
python -m evals.run_scout_eval --live 5         real answers; uses AI credits
```

`tests/test_constraint_parser.py` runs every question on each push, so a change
that breaks one fails the build.

**Adding a question.** Write what the person means, never what SCOUT returns.
If SCOUT misreads a real question, add it here first, then fix the parser.

| Field | Meaning |
|---|---|
| `intent` | `advise` (find players) or `news` |
| `filters` | exactly the filters asked for; `{}` for an open question |
| `players` | who the question is about |
| `after` | who the conversation was about just before |
| `limit` | how many players were asked for |
| `reports_unused` | asks for something the pool cannot check, so SCOUT must say so |

**Known limits.**
- Card figures are checked by number, not meaning. A small number can match one
  of the player's real figures by chance.
- `answer`, the free text above the cards, is checked and logged but not cut.
  Enforce it once `--live` runs show how often a correct answer is flagged.

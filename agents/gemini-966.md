<!-- bootstrap for gemini on issue #966 run:52828923616-1 -->

## Investigation and resolution (issue #966)

**Verdict:** The adversarial finding is a real defect. Unmastered prerequisites with no published prompt were dropped during prerequisite traversal, so Practice Next could select the blocked target without naming the blocker.

**Fix:** `d6234831cc71c7c547d44b8987827eca3d865810` — `_first_blocking_prerequisite` returns `(first_promptless_blocker, None)` when traversal finds no published prompt; `select_next_practice_prompt` preserves `first_promptless_blocker` across unmastered targets; `practice_next_route` / `_practice_next_surface` show the blocker notice when `prompt_id` is `None` and still allow fallback to other goals/targets.

**Validation:**

```bash
python -m pytest tests/scheduling/test_practice_next_selection.py tests/ui/test_practice_next.py --no-cov
black --check --line-length 100 --exclude '(\.workflows-lib|node_modules)' .
ruff check --extend-exclude .workflows-lib .
```
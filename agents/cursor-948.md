<!-- bootstrap for cursor on issue #948 run:51911342286-1 -->

## Continuation

Previous attempt stalled with bootstrap only. This continuation completed all remaining tasks:
- T1: Pass knowledge_node_id from _attempt_feedback_surface into _next_review_block
- T2: In _next_review_block, select matching knowledge_node_id item from overview.items, fallback to overview.items[0]
- A1: Add test_feedback_next_review_shows_practiced_node test
- A2: Temporarily restored item = overview.items[0], confirmed test fails, then reverted

## Test results
- pytest tests/ui/test_activity_attempt_flow.py::test_feedback_next_review_shows_practiced_node -q exits 0
- With deliberate item = overview.items[0] restored, same pytest target exits non-zero (AssertionError: assert 'node node-2' in HTML with 'node node-1')

## Files changed
- src/lms/ui/attempts.py: Added knowledge_node_id parameter to _next_review_block, matching logic
- tests/ui/test_activity_attempt_flow.py: Added test, updated _seed_prompt and _seed_rubric to avoid duplicate node creation

LOOP-TASKS-DONE: T1 T2 A1 A2 V1 V2

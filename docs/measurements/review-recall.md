# How many known defects the `defect_review` stage finds (SWYD-74)

Measured 2026-12-24. A record of one measurement, not a design.

## Method

The stage as a run builds it (`Runner.stage_prompt`, the `read` role, the guard plugin), on the diff as it was reviewed, before any fix. The answer key is the
defects that a separate `/code-review medium` found afterwards and that were fixed. A defect counts when the review names its cause; a neighbouring remark does not.
Model `claude-sonnet-5-6` unless the variant says otherwise, at the CLI's default effort. N = 2 runs per diff and variant. Scored by one reader, who also wrote the
reworded prompt. The commits are on the pull requests' branches (`refs/pull/<n>/head`), not on `main`.

## The 12 defects

| PR | commit | defect |
|---|---|---|
| 156 | `bf55fed` | a committed file edited again without a commit passes for committed |
| 156 | `bf55fed` | files of a merge commit are reported as not committed |
| 156 | `bf55fed` | a commit subject that is not UTF-8 stops the review stage |
| 158 | `bc5d715` | a run that asked a question does not survive a restart at a later stage |
| 158 | `bc5d715` | a lost browser during Restart now leaves the server restarting |
| 159 | `4a17514` | a merged capped child leaves its workflow unable to become ready |
| 160 | `1d4ded4` | an older usage figure ends the wait |
| 160 | `1d4ded4` | a refusal that passed still counts as a cut-off |
| 160 | `1d4ded4` | a cut-off design `fix` loses its reply on the pull request |
| 161 | `88ee8d2` | Try now counts toward the cut-off cap |
| 161 | `88ee8d2` | a failing wait comment ends the run |
| 161 | `88ee8d2` | a refusal that names no window leaves Try now without effect |

## Variants

- `now`: the prompt and model on `main`.
- `opus`: the same prompt on `claude-opus-5-6`.
- `hunt`: `now` with one section added to `review.md` (below).

| Variant | #156 (3) | #158 (2) | #159 (1) | #160 (3) | #161 (3) | found of 24 | mean turns | mean cost, USD at list price |
|---|---|---|---|---|---|---|---|---|
| now | 3, 3 | 1, 0 | 1, 1 | 1, 1 | 0, 0 | 11 | 18.7 | 0.62 |
| opus | 2, 1 | 1, 1 | 0, 0 | 1, 1 | 1, 0 | 8 | 13.8 | 0.80 |
| hunt | 3, 3 | 1, 1 | 1, 1 | 2, 2 | 2, 1 | 17 | 18.4 | 0.59 |

## A diff the reworded prompt was not written against

The `hunt` section was written knowing the 12 defects, so its 17 flatters it. Pull request 165 (`44effdb`) was reviewed by `/code-review medium` after the section was
written; its six important findings are the key: a branch listed for a deleted checkout; a child sent back under a replaced or stopped workflow; capped notes missing
when an earlier run's commits are pushed; the owner's merge counted as a gate crossing; no Mark done after a failed send-back; a pull request counted once per send-back.

| Variant | run 1 | run 2 | found of 12 |
|---|---|---|---|
| now | 3 | 2 | 5 |
| hunt | 2 | 3 | 5 |

## What this says

- No gain from the reworded prompt is shown: it ties on the one diff it was not written against.
- Opus 5.6 found fewer than Sonnet 5.6 on these diffs and cost more per run.
- The reviews differ from run to run and from variant to variant, so what one run misses another often finds.
- Six diffs and two runs are small numbers: a difference of one or two is noise.

**Recommendation:** change neither the prompt nor the model on these numbers. Keep the separate review before a merge. If recall matters more than cost, the next
measurement is two independent `defect_review` runs on fresh diffs with their findings joined, against one run. The owner decides.

## The added section of `hunt`

```
**How to look**
The diff shows what changed, not what it breaks. Before you write anything:
- For each function the diff adds or changes, open the file and read it whole, then search for its callers and read them. Unchanged code that now runs in a new situation is where most defects are.
- For each state, flag, stored row or file the diff writes, find every place that reads it, and ask what each reader does with the new value.
- For each new path, follow it to its end with a concrete input: an exception that nobody catches, a value that is missing or has an unknown name, the same action done twice or by a second party, an event that arrives late or out of order, a process that dies halfway.
- Check a suspicion in the code before you report it, and report it with the input or the sequence that makes it fail.
The criteria say what was asked for. Another reviewer judges them; a change can meet all of them and still be broken. Give each criterion one short line and spend your effort on the defects.
```

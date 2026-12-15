# Demo recordings (RC1-757)

Four screen recordings of the deployed desk and its sandbox ERP, made by `scripts/demo/record.py` on cases seeded
by `scripts/demo/seed_cases.py`. Each has a transcript with its captions and the facts read from the API during the
recording (revisions, statuses, timeline entries, hashes, counts). Synthetic data only: Harbor Office Supply and its
customers are fictional.

Captions appear three ways: drawn on screen in the desk's style (so they show with subtitles off), as a WebVTT file
next to each video (`NN-scene.vtt`, for a web player's captions track), and as an English subtitle track inside each
mp4. All three come from the same timed captions as the transcript.

| # | Video | Transcript | Shows |
|---|---|---|---|
| 1 | [01-clean.mp4](01-clean.mp4) | [01-clean.md](01-clean.md) | A PDF order with evidence, approved, created once; Harbor's command hash matches the ERP's record |
| 2 | [02-exception.mp4](02-exception.mp4) | [02-exception.md](02-exception.md) | A pasted email with four blockers, two evidenced corrections, and an approval refused as stale |
| 3 | [03-lost.mp4](03-lost.mp4) | [03-lost.md](03-lost.md) | The ERP commits and drops its reply: `outcome_unknown`, confirmed by lookup, one order and one create request |
| 4 | [04-declining.mp4](04-declining.mp4) | [04-declining.md](04-declining.md) | Unsupported freight terms block approval; a scanned PDF is refused at upload |

To re-record: `uv run python scripts/demo/login.py` (or `--from-cookie`), then
`uv run python scripts/demo/seed_cases.py --reset` and `uv run python scripts/demo/record.py`. The scenes approve
cases, so seed again before each full run. Scenes 2 and 3 share one case and run in that order.

What the recordings do not show: the screen has no upload form (intake goes through the API), it does not follow a
submission live (the recorder reloads it), and pasted email carries no trusted sender, so the customer is chosen by
a reviewer. Uploaded `.eml` (RC1-755) and the review inbox (RC1-756) are not built.

# Table II: agent token consumption by development activity (Sec. IV-A)

Tokens the coding agents used to implement SLED, by development activity, for the OAI implementation and for the
OCUDU implementation.

| file | what |
|---|---|
| `table2_agent_tokens.csv` | the data: one row per stack and activity |
| `make_table2.py` | `python3 make_table2.py`: prints the table, writes `table2_agent_tokens.md` and `.tex` |

## CSV columns

| column | meaning |
|---|---|
| `stack` | `OAI` or `OCUDU` |
| `activity` | Debugging, Implementation, Testing, Building, Infrastructure, Learning, Meta (OAI also has a `Total` row) |
| `prompts` | prompts that started or steered work of that activity |
| `input_mtok`, `output_mtok` | input tokens (including cached input) and output tokens, millions |
| `total_mtok`, `share_pct` | OAI rows only, as printed; for OCUDU the script computes them |
| `source` | `as_printed` (OAI) or `computed` (OCUDU) |

## How the OCUDU rows were counted

From the agent transcripts of the OCUDU development session (2026-10-22, 07:00-10:50 UTC): one coordinator agent and
eight worker and reviewer agents. Input = input + cache-creation + cache-read tokens of every model call, counted once
per message. The 53 prompts are 4 of ours and 49 the coordinator wrote to the agents; each prompt was labelled with an
activity from its text, and an agent's tokens count toward the activity of the task it was working on. The
coordinator's own tokens go to the activity of the next prompt it sent. Output tokens are a lower bound: the
subagent transcripts log output usage as streaming snapshots, so output is estimated from the logged content
(characters / 4; encrypted reasoning not counted).

The OAI rows are the values printed in the paper; their counting data are held by the OAI co-author. The
transcripts themselves are not released.

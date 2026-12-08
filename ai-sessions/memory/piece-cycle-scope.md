---
name: piece-cycle-scope
description: "How much verification each code piece needs in wb-stocks-test — mutation count, review rounds, handling of minor findings"
metadata:
  node_type: memory
  type: feedback
  originSessionId: b1ff2a2a-8ef2-4f8f-bbab-9c33b588af36
  modified: 2026-12-07T11:51:39.258Z
---

Per piece: mutation-check only on 3–5 key acceptance criteria; reviewer subagent runs one round (no re-review after fixes); minor risk-free findings can be logged in docs/decisions.md («Известные мелочи») instead of fixed — tell the user.

**Why:** after piece 1 (16 mutations, 8 review findings all fixed) the user said this was more than needed (2026-12-07).

After piece 2 (636 lines) the user also asked for more compact pieces: write only what WB actually needs per the verified facts in docs/decisions.md («Подтверждено чтением»), no speculative generality.

**How to apply:** still fix anything important (bugs, token leaks, WB writes, crashes on input data). Commit only after the user has looked at the diff. Encoded in .claude/skills/piece-cycle/SKILL.md.

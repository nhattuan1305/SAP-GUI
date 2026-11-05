---
description: Change which SAP transactions the sap-gui server blocks (the transaction policy)
argument-hint: [what to change, e.g. "allow SE16N" or "block ZHR*"]
disable-model-invocation: true
---

Help the user change the transaction policy of the sap-gui MCP server. The user asked: $ARGUMENTS

The policy is one per-user file that the server reads when it starts:
`%APPDATA%\mcp-sap-gui\policy.json` (on Windows `$env:APPDATA\mcp-sap-gui\policy.json`).
It has at most three keys:

```json
{
  "preset": "default",
  "block": [],
  "allow": []
}
```

- `preset`: the starting list. One of:
  - `default` (used when there is no file): blocks user and role administration (SU01, SU10, SU01D, PFCG, SU53), system logs and dumps (SM21, ST22), SE16N, the ABAP editor and program execution (SE38, SA38, SE80, SE37), basis tools (STMS, SCC4, RZ10, RZ11, SM36, SM59, STRUST, SICF, SM01), OS commands (SM49, SM69), the security audit log (SM18, SM19), and log off / close session commands.
  - `abap-dev`: the same, but SA38, SE11 and SE80 are allowed.
  - `strict`: blocks everything; only codes in `allow` can start.
- `block`: codes or glob patterns blocked on top of the preset, for example `ZHR*`.
- `allow`: codes or patterns that are always allowed. `allow` wins over `block`.

Steps:
1. Read the file if it exists and tell the user, in plain words, what is in effect now. No file means the `default` preset with nothing added.
2. If the request is unclear or empty, explain the three keys above briefly and ask what they want. Do not guess.
3. Show the exact new file content and what changes for the user (which transactions become allowed or blocked). If the change allows a transaction that `default` blocks, say plainly that the assistant will then be able to open it.
4. Write the file only after the user says yes. Create the folder if needed. Write valid JSON with only these keys, transaction codes in upper case, UTF-8 without a BOM.
5. Tell the user to restart the server so it reads the file: run `/mcp`, pick the sap-gui server, choose Reconnect (or restart Claude Code). If the server then fails to start, the file is invalid: fix it or delete it.

Rules:
- Change the policy only because the user asked for it in this command. Never use this to get past a block you hit while doing another task.
- The policy is a guard against assistant mistakes, not a security boundary: the SAP user's authorizations are the real limit. Mention this once if the user opens sensitive transactions.

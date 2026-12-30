# Trials for issue 978

Scripts that show how an app hands a TeamUp message to its model, and how the model reacts.
They are not product code. They start their own sessions in throwaway profiles, never answer a
permission prompt, and never contact a TeamUp Server.

| Script | Needs an account | Shows |
| --- | --- | --- |
| `cc_capture.py OUT` | no | the exact model input of Claude Code for a socket message, a hook and `CLAUDE.md` |
| `cc_edges.py OUT` | no | permission prompt, allowed step, session that skips prompts, message during a turn |
| `codex_capture.py OUT` | no | the exact model input of Codex for each way in |
| `cc_measure.py PROFILE OUT WAYS` | yes | the reactions of Claude Code, counted |
| `codex_measure.py HOME OUT WAYS` | yes | the reactions of Codex, counted |
| `dsh_capture.py OUT` | no | the exact model input of DSH for a message of the TeamUp wake plugin |
| `codex_desktop.py HOME DATA OUT WAY` | yes | a second Codex desktop window with a throwaway profile takes the message from the queue |
| `desk_send.py PID WAY CASE` | yes | sends one request to a temporary Claude Code desktop session that you opened yourself |
| `dsh_send.py SESSION_ID WAY CASE` | yes | sends one request to a temporary DSH desktop chat that you opened yourself |

`mock_model.py` replaces the model in the four scripts that need no account. `tasks.py` holds the six requests and the
message texts. The old text comes from the Client's own `_wake_prompt.py`.

Settings: `TRIAL_PROXY` (an HTTP proxy for the runs with a real
model) and `TRIAL_PARALLEL` (how many sessions run at once). Use the two `*_send.py` scripts with temporary sessions only.

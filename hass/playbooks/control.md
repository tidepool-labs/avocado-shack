# Undo, status, stop

```json
{"name": "control", "version": "1.1.0", "cues": "undo|back|revert|stop|hold|pause|resum|start|status|wait|go up|went|live|help|happen|cancel|put it|how it was|done", "executor": "control",
 "tests": ["undo-last", "ud-undo-words", "cx-status-words", "cx-stop-words"],
 "fields": {
  "command": {"type": "enum", "required": true, "choices": ["undo", "status", "stop", "resume", "help"]}}}
```

## Use when
- The owner wants to take back the last change ("undo that", "put it back how it was"), asks what is going on ("what's
  waiting?", "did it go up?"), wants everything to stop ("hold everything"), or wants to start again ("resume").

The exact one-word messages (`undo`, `undo <code>`, `status`, `stop`, `resume changes`, `yes <code>`, `no`, `cancel`) never
reach the model. Code handles them directly, and they always work the same way. This playbook is only for the same wishes
said in other words. It runs the same fixed command.

## Does NOT do
- Take a product off the website: `remove_product`.
- Take an item off the till: `till_remove`.
- Cancel the card still waiting for his yes: that is his word "no" or "cancel" (code, never the model).

## Examples
1. "put it back how it was" -> command undo.
2. "did my last change go up?" -> command status.
3. "hold everything" -> command stop.
4. "ok start again" (after a stop) -> command resume.
5. "take the figs off the site" -> NOT this playbook: `remove_product`.

## Preview, apply, readback, undo, status
Undo: the last applied change is shown as an undo card (`history.revert`), and it needs `yes <code>`. Code picks the
change to undo from the history, never the model.
Status: what is waiting, what went live, and what he needs to do next.
Stop: all changes are paused until `resume changes`.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).

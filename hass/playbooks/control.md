# Undo, status, stop

```json
{"name": "control", "executor": "control",
 "fields": {
  "command": {"type": "enum", "required": true, "choices": ["undo", "status", "stop", "resume", "help"]}}}
```

When: the owner wants to take back the last change ("undo that", "put it back how it was"), asks what is going on ("what's
waiting?", "did it go up?"), wants everything to stop ("stop", "hold everything"), or wants to start again ("resume").

The exact one-word messages (`undo`, `undo <code>`, `status`, `stop`, `resume changes`, `yes <code>`, `no`, `cancel`) never
reach the model. Code handles them directly, and they always work the same way. This playbook is only for the same wishes
said in other words. It runs the same fixed command.

Undo: the last applied change is shown as an undo card (`history.revert`), and it needs `yes <code>`.
Status: what is waiting, what went live, and what he needs to do next.
Stop: all changes are paused until `resume changes`.

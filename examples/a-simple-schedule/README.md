# a-simple-schedule

This pack shows the format of a scheduled task. `schedules/test-task/TASK.md` has a YAML header with `name` and a five-field `cron` expression, and a body that is sent to the model as a message when the task fires.

The `TASK.md` in this directory will never fire, because a hand-written or copied schedule has no approval record. psi-agent has no command to approve one. A schedule runs only when an agent creates it through the `schedule_manage` tool from `agents/desktop`, which records the approval in AppData:

```bash
uv run psi-agent session --agent agents/desktop --workspace ./my-project \
  --active-schedules '*' --channel-socket ./channel.sock --ai-socket ./ai.sock
```

Then ask in the chat, for example "remind me every minute to drink water". `./my-project` (user-created) is any directory you want the schedule stored in. `--active-schedules '*'` lets this Session fire every approved schedule in that workspace. Without it, a Session fires none.

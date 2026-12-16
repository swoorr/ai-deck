# Installing ai-deck

When the user asks you to install or update ai-deck, follow the
[agent installation procedure](docs/runbooks/agent-setup.md) yourself.
Use `--learn` for a new standard installation. Preserve explicit permission
choices and existing scopes. Read the setup JSON and carry out each
`agent_instructions` task after a successful apply. Verify the result and
report any blocked connections. A preview request ends with the plan.

For authorized chat import, include `--harvest-client CLIENT` in both setup
commands. Use only the app the user is working in. If authorized to process
history in that AI app, add `--harvest-engine agent` to both commands and
execute the resulting `harvest_chats` task. Follow the
[90-day import procedure](docs/runbooks/agent-setup.md#import-recent-chat-history)
and report its status separately. Do not forward history to a provider without
permission.

This procedure applies only to installation tasks. Leave client settings
alone during ordinary development and memory lookups.

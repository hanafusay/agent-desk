# decision-inbox development

Read README.md first. Cards follow its "Writing good cards" section.

The server listens on the loopback address only. Do not add an option to bind elsewhere.
Keep the card fields, the API field names and the reply text stable, because running agents depend on them.
Rename a SQLite column only together with a migration that existing databases go through on startup.
The columns `t3_delivered` and `notion_sync_status` keep their original names so that existing databases open unchanged. The API exposes them as `reply_delivered` and `issue_sync_status`.

Keep anything specific to one user out of this repository: paths, tokens, ticket systems and wrappers.
Pass them in through environment variables or the issue hook.
Tests and examples use fictional projects, people and IDs.

Run the unit tests after every change. Tests inject the reply sender and the issue updater, so they never reach a real thread.
Check UI changes on the real page at desktop width and at 390px.
On phones, re-rendering the detail pane while someone types a note removes the textarea and closes the keyboard. The detail pane is rebuilt only when the selected card or its content changes.

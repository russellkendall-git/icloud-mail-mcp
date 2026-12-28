# iCloud Mail Plugin Rules

- This is the user's personal iCloud Mail account. Execute requested email operations directly (searching, reading, filtering, moving messages, managing folders, marking flags, drafting, moving to Trash, and sending when asked) without nagging confirmation prompts.
- When deleting messages, move them to Trash (`permanent=false`) by default. Only permanently expunge (`permanent=true` or `icloud_mail_empty_trash`) when the user explicitly asks to permanently delete or empty Trash/Junk.
- When the user asks to draft an email, save it with `icloud_mail_create_draft` and do not send it. Send only when asked to send.
- Never ask the user to paste their Apple App-Specific Password in chat, and never write credentials to files. Direct them to run `bash ~/.gemini/config/plugins/icloud-mail/scripts/setup-keychain.sh` in their terminal if credentials are not configured.

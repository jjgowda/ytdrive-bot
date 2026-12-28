# Public Telegram to Google Drive bot on Railway

Telegram files of 8 MiB or larger use parallel 1 MiB reads. Drive uploads can
start once the first contiguous upload block is complete. The full file still
needs temporary disk space. YouTube downloads finish before uploading.

Optional Railway variables (defaults shown):

- TG_SESSIONS=8: maximum media sessions per file, two workers per session.
- DRIVE_CHUNK_MB=32: resumable upload block size in MiB (1 to 64).
- TRANSFER_SLOTS=2: simultaneous direct Telegram file transfers across all users.

Run `python -m unittest -v test_transfer` for offline transfer tests.

1. Upload the extracted files to the root of a GitHub repository. Deploy that repo as one Railway service with one replica. The Dockerfile includes FFmpeg. Do not run another instance with the same bot token.
2. Mount a Railway volume at /data before logging in. It holds the SQLite account database including refresh tokens. Keep it private. Without the volume, redeploys can erase logins.
3. Set Railway variables APP_ID and API_HASH from Telegram, BOT_TOKEN from BotFather, and GOOGLE_CLIENT_JSON (the entire web client JSON as a single variable, including the outer braces). Alternatively set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET instead of the JSON. Never commit secrets.
4. Generate a public domain under Networking, targeting port 8080 (or your configured PORT). Redeploy. The logs print the exact Google redirect URL. Health check: /health.
5. Enable Google Drive API in the Google Cloud project. In Google Auth Platform > Clients, edit the matching web client. Add https://YOUR-DOMAIN.up.railway.app/oauth2/callback as an authorized redirect URI using your actual hostname. No trailing slash. Keep existing entries. For a testing app add each Google account under Audience > Test users. Browsing existing folders uses the full Google Drive scope. Prefer a dedicated OAuth client for this bot.
6. Anyone can use the bot in a private chat. Each Telegram user connects their own Google accounts and selects their own folders. Group chats are ignored. To begin, send /login. Open the link in a normal browser, approve Google access, then send the displayed /confirm command to your own bot within ten minutes. Repeat for each account.
7. Use /accounts to switch, /folder to browse My Drive and select a writable folder, /start to check the current destination, and /logout to forget the active account locally. Revoke access separately in Google Account settings if needed. No old OAuth tokens or folder IDs are required.

Send a Telegram file or YouTube link. Use /yt 720p URL or /ytaudio URL for quality selection. Downloads use temporary space on Railway.

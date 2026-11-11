# ForexFactory Alert Bot (100% free)

Every day at 8:00 AM IST you get a Telegram message with today's:
- 🏦 Bank holidays
- 🔴 High impact (red) events
- 🟠 Medium impact (orange) events

Runs on GitHub Actions (free) and sends via Telegram (free). No card needed.

## Setup (about 10 minutes)

### 1. Create the Telegram bot
1. In Telegram, open **@BotFather** -> send `/newbot` -> pick a name and username.
2. Copy the **token** it gives you.
3. Open your new bot and press **Start** (send it any message).
4. Open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser.
   Find `"chat":{"id": 123456789` - that number is your **chat id**.

### 2. Put the code on GitHub
1. Create a free account at github.com and make a **new repository** (public is fine; secrets stay private).
2. Upload everything in this folder, including the `.github/workflows/alert.yml` file
   (keep the folder structure; "Add file -> Upload files" works if you drag the folders).

### 3. Add your secrets
Repo -> **Settings -> Secrets and variables -> Actions -> New repository secret**:
- `TELEGRAM_BOT_TOKEN` = your token
- `TELEGRAM_CHAT_ID` = your chat id

### 4. Test it
Repo -> **Actions** tab -> *ForexFactory Alert* -> **Run workflow**. You should get a message in seconds.

## Notes
- GitHub's scheduler can run a few minutes to ~30 minutes late at busy times. That's normal.
- GitHub pauses scheduled workflows if the repo has no activity for 60 days. If alerts stop, open
  Actions and click "Enable workflow" (or just push any small change).
- Weekends with no events send nothing. Weekdays with no events send a short "nothing today" note.
- Data comes from ForexFactory's public weekly feed; times are converted to IST.
- Local test without Telegram: `DRY_RUN=1 python bot.py`

# Timecard

A local time tracker with optional Google Calendar and Google Sheets sync.
Pure Python 3 standard library, so there is nothing to install.

```bash
python3 timecard.py                    # starts the app and opens it in a window
python3 timecard.py --install-desktop  # adds "Timecard" to your app menu
```

Options: `--port 8765` (default), `--open app|browser|none`, `--verbose`.

- If Chrome, Chromium, Brave or Edge is installed, it opens as a standalone app window. Otherwise it opens in your default browser.
- Closing the window doesn't stop the timer. Launching Timecard again reopens the running instance.
  Use **Quit Timecard** at the bottom of the page (or Ctrl+C in the terminal) to stop it.
- Data is stored in `~/.local/share/timecard/timecard.db` (SQLite). Back up that file to keep your history.
- The server only listens on `127.0.0.1`.

## Tray icon

Timecard runs in the background with an icon in the top bar. The icon is grey when idle and green
when tracking, and the elapsed time appears next to it. Click the icon for a menu with these items:

- What's running and for how long, and today's total
- **Stop timer** / **Start Deep work**
- **Switch to / Resume** one of your last three tasks
- **Open Timecard**, **Auto-track on wake/sleep** (on/off), **Quit Timecard**

The icon uses the StatusNotifierItem protocol through `python3-gi` (preinstalled on Ubuntu) and
appears with GNOME's AppIndicator extension (on by default in Ubuntu), KDE, XFCE and similar desktops.
Without a tray, Timecard keeps running without the icon. Use `--tray off` to disable it.

Recommended setup:

```bash
python3 timecard.py --autostart on      # start in the background (tray only) at login
python3 timecard.py --install-desktop   # app-menu launcher: opens the window, or reopens it if Timecard is running
```

## Features

- Start/stop timer with a description and project. The timer keeps running across restarts.
- Week log with edit, delete (with undo), "start again", and manual past entries.
- Weekly hour targets per project, a per-day stacked chart, and CSV export.

## Automation

On by default. To change it, use the **Auto-tracking & daily log** panel.

- **Wake/start:** when the computer wakes from sleep, or when Timecard starts, between 08:00 and 20:00,
  a *Deep work* timer starts. You can set the hours, description, project and weekdays-only in the panel.
- **Sleep:** any running timer stops at the moment the computer went to sleep. Timecard detects this by
  watching for a jump between the wall clock and the monotonic clock, so no extra packages are needed.
- **Shutdown:** on the next start, a timer left running stops at the last time Timecard was seen alive.
- **End of day:** the auto timer stops at 20:00.
- **Daily sheet log:** at 20:00 Timecard writes a `Daily` tab (one row per day) and refreshes the
  `Timecard` entries tab in your Google Sheet. If Timecard isn't running then, it catches up the
  next time it starts.
- **Start at login:** turn on *Start Timecard in the background when I log in*, or run `python3 timecard.py --autostart on`.
  Automation only works while Timecard is running.
- **Break reminder:** after 45 minutes of continuous tracking, a notification stays on screen until you
  dismiss it, and repeats every 45 minutes. Switching tasks doesn't reset the count. Stopping the timer for
  5 minutes or more (including sleep) does. You can change the interval or turn it off in the panel.
- **Notifications:** desktop notifications appear when `notify-send` is installed.

Not handled: screen lock without sleep, or being idle at the keyboard. Auto-tracking reacts only to sleep/wake and start/shutdown.

## Google setup (one time, about 5 minutes)

Timecard talks to Google with your own OAuth client, so your data goes only between this computer and Google.

1. Go to <https://console.cloud.google.com/>, then create or pick a project.
2. In **APIs & Services → Library**, enable **Google Calendar API** and **Google Sheets API**.
3. In **APIs & Services → OAuth consent screen**, choose *External*, fill in the app name and your email,
   and add yourself under **Test users**.
4. In **APIs & Services → Credentials → Create credentials → OAuth client ID**, set the application type
   to **Desktop app**, then download the JSON.
5. In Timecard's **Calendar & Sheets** panel, paste the JSON (or save it as
   `~/.config/timecard/client_secret.json`), then click **Connect Google account**.

Google will say the app isn't verified, which is normal for a personal OAuth client. Click *Continue*.
While the consent screen is in *Testing* mode, Google expires the sign-in after 7 days, and Timecard
will ask you to connect again. To avoid that, set the consent screen's publishing status to
*In production*. A personal app with only you as a user doesn't need Google's review to keep working.

Permissions requested: calendar events, the list of your calendars (read-only), and spreadsheets.
The token is stored in `~/.config/timecard/token.json` (mode 600). **Disconnect** revokes it.

### What sync does

| Feature | Behaviour |
|---|---|
| **Add finished entries to my calendar** | Each new or edited entry becomes an event on the chosen calendar and is marked *free*. Editing or deleting the entry updates or removes the event. |
| **Import events as entries** | Shows the timed events for the week you're viewing, so you can pick meetings to log. All-day events, declined events and Timecard's own events are skipped. Events already imported are marked. |
| **Keep a sheet updated** | Rewrites a tab named `Timecard` with all entries (Date, Start, End, Hours, Project, Description, Source, Entry ID) a few seconds after each change. Put pivots and charts on other tabs, because that tab is overwritten. |

Sync runs in the background. The badge in the top right shows its status and any error.
**Add missing (30 days)** retries entries that never reached the calendar.

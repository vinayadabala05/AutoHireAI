# Security: your accounts and your data

AutoHireAI runs on your computer and uses your job-board accounts. This page
explains what it stores, how it is protected, and what is left up to you.

## Your passwords

AutoHireAI never asks for, sees or stores your LinkedIn, Naukri, Indeed,
Foundit or Glassdoor password. When you press **Connect**, a normal browser
window opens on the board's own login page and you log in there yourself
(2FA and captcha included). AutoHireAI only waits until the page shows you as
logged in.

## Saved logins (session cookies)

After you log in, the board's session cookies are saved so later applications
don't need a new login. Anyone holding those cookies is logged in as you, so:

- They are **encrypted** in `data/sessions/<board>/storage_state.json`.
  - On Windows this uses DPAPI, the same protection Chrome and Edge use for
    saved passwords. Only your Windows account on this computer can decrypt
    the file. A copy taken to another computer or user account is useless.
  - On macOS and Linux it uses Fernet (AES + HMAC) with a key in
    `~/.autohire/secret.key` (owner-only), or `AUTOHIRE_SECRET_KEY` if set.
- The temporary browser profile used for logging in is **deleted** as soon as
  the login window closes, so no second copy of the cookies stays on disk.
- Files saved as plain text by older versions are encrypted automatically
  when the server starts.
- **Disconnect** on the Connections page deletes the saved login.

Workday career sites need one account per company. The generated passwords
are stored in `data/sessions/workday/accounts.json`, encrypted the same way.

## Who can use the dashboard

The dashboard can read your profile, change settings and start applications,
so it only answers you:

| Attack | Protection |
|---|---|
| Someone on the same Wi-Fi opens `http://<your-ip>:8000` | Refused: only this computer is accepted |
| A website you visit tries to press "Apply" through your browser | Refused: requests from other websites are blocked (`Origin` / `Sec-Fetch-Site`) |
| A website points its own domain at 127.0.0.1 (DNS rebinding) | Refused: the `Host` must be `localhost` or `127.0.0.1` |
| Another site shows the dashboard in a hidden frame (clickjacking) | Blocked by `X-Frame-Options` and `frame-ancestors` |
| A job posting contains script or a `javascript:` link | All job text is escaped, links must be `http(s)`, and a strict Content-Security-Policy blocks inline and outside scripts |
| A resume page tries to run a script | Generated documents are served with `default-src 'none'` |

### Using it from another device (optional)

Not needed for normal use. If you run it in Docker or want to open it from
another device, set both of these in `.env`:

```
DASHBOARD_ALLOW_REMOTE=true
DASHBOARD_TOKEN=<a long random string>
```

Then open `http://<host>:8000/app/?token=<token>` once; the browser keeps the
token in a cookie (HttpOnly, SameSite=Strict). Without a token, remote access
stays refused. Use HTTPS (a reverse proxy) if it leaves your home network.

## What stays private

- `config/` (your profile and settings), `data/` (logins, resumes,
  screenshots) and `.env` (API keys) are in `.gitignore` and are never pushed
  to GitHub.
- Nothing is sent anywhere except to the job sites you search and apply on,
  and to your AI provider if you set an API key (for resume tailoring).

## What you still need to do

- **Keep your Windows account protected** with a password or PIN. Anyone who
  is logged in as you on this computer can use your saved logins, just as they
  could use your normal browser.
- **Turn on two-factor login** on LinkedIn, Naukri and your email.
- **Don't run `--host 0.0.0.0`** unless you also set a token as above.
- **Account restrictions are the bigger risk, not hacking.** LinkedIn, Naukri,
  Indeed and Foundit don't allow automated applying in their terms and can
  restrict accounts that do it. Keep those boards in Review mode (you click
  Submit) and keep the daily caps low.
- If you think a saved login leaked, press **Disconnect** and log out of all
  sessions on the board's website (LinkedIn: Settings → Sign in & security →
  Where you're signed in).

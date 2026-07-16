# Gmail Mail Merge

Send personalized emails from a CSV using Gmail API OAuth and a template with `{{variable}}` placeholders.

## Requirements

- Python 3.10+
- A Google Cloud project with the Gmail API enabled
- An OAuth client file named `credentials.json` placed next to `gmail_mailmerge.py`

## Install

```bash
pip install -r requirements.txt
```

## Prepare your CSV

Use a CSV with at least an email column. The script also understands common aliases such as `email_address`, `name`, `company`, and `job_profile`.

You can start from [recipients.sample.csv](recipients.sample.csv) and rename it to something like `recipients.csv`.

## Run the script

Dry run first to preview the rendered emails without sending:

```bash
python gmail_mailmerge.py --csv recipients.csv --template template.html --dry-run
```

Send emails for real:

```bash
python gmail_mailmerge.py --csv recipients.csv --template template.html
```

Useful options:

```bash
python gmail_mailmerge.py --csv recipients.csv --template template.html --limit 10 --delay 12
python gmail_mailmerge.py --csv recipients.csv --template template.html --resend
```

On the first real send, the script opens a browser for Google consent and saves the OAuth token to `token.json` for reuse.

## Create Gmail API credentials

1. Go to the [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Open **APIs & Services** and enable the **Gmail API**.
3. Go to **OAuth consent screen** and configure it.
   - Choose **External** if you are using a personal Gmail account.
   - Fill in the app name, support email, and developer contact details.
   - Add yourself as a test user if the app is in testing mode.
4. Open **Credentials** and create an **OAuth client ID**.
   - Application type: **Desktop app**
5. Download the JSON file and rename it to `credentials.json`.
6. Place `credentials.json` in the same folder as `gmail_mailmerge.py`.
7. Run the script once without `--dry-run` so you can authorize access in the browser.

## Template format

`template.html` should start with a subject line, followed by a blank line and then the email body:

```text
Subject: Application for {{job_profile}} role at {{company}}

<p>Hi {{name}},</p>
<p>Your email body goes here.</p>
```

## Output files

- `token.json` stores the OAuth token after first login.
- `out/sent_log.csv` records sent emails so reruns can skip already-sent recipients.
- The script also writes merge status back into the CSV.

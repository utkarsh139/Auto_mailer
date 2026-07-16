"""
Gmail mail-merge — send personalized emails from a CSV, one per row.

Works like "Yet Another Mail Merge": you write ONE template containing
{{variable}} placeholders, and the script fills those in from each CSV row and
sends a separate email to every recipient.

Pipeline:
  1. Read the CSV. Each row's columns become variables ({{column_name}}).
  2. Resolve the three semantic fields, with fallbacks:
       email        -> REQUIRED. Row is skipped if missing / invalid.
       company      -> blank falls back to --default-company.
       job_profile  -> blank falls back to --default-profile (e.g. Software Developer).
  3. Render the template's Subject + Body per row, substituting {{variable}}.
  4. Send via the Gmail API (OAuth), pacing between sends.
  5. Append every result to a sent-log so re-runs skip already-sent recipients.

Template file (.html or .txt). The first line starting with "Subject:" is the
subject; everything after the following blank line is the body:

    Subject: Application for {{job_profile}} at {{company}}

    Hi {{first_name}},
    I'd love to be considered for the {{job_profile}} role at {{company}}.

Usage:
  # one-time: drop your Google OAuth credentials.json next to this file
  python gmail_mailmerge.py --csv recipients.csv --template template.html --dry-run
  python gmail_mailmerge.py --csv recipients.csv --template template.html
  python gmail_mailmerge.py --csv recipients.csv --template template.html --limit 10 --delay 12

First send opens a browser for Google consent; the token is saved to token.json
and reused. Only the gmail.send scope is requested (the script can send, not read).
"""

from __future__ import annotations

import argparse
import base64
import csv
import mimetypes
import os
import random
import re
import sys
import time
from datetime import datetime
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "out")
DEFAULT_CREDS = os.path.join(HERE, "credentials.json")
DEFAULT_TOKEN = os.path.join(HERE, "token.json")
DEFAULT_TEMPLATE = os.path.join(HERE, "template.html")
DEFAULT_SENT_LOG = os.path.join(DEFAULT_OUT, "sent_log.csv")

# send-only: the script can send mail but cannot read your inbox/drafts.
SCOPES = ["https://www.googleapis.com/auth/gmail.send"]

VAR_RE = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# CSV header aliases -> canonical variable. Headers are matched case-insensitively
# after normalizing (lowercase, spaces/hyphens -> underscore).
ALIASES = {
    "email": ["email", "email_address", "e_mail", "mail", "to", "recipient"],
    "company": ["company", "company_name", "companyname", "organization",
                "organisation", "org", "employer"],
    "job_profile": ["job_profile", "jobprofile", "profile", "role", "position",
                    "job_title", "jobtitle", "job", "title", "designation"],
    "name": ["name", "first_name", "firstname", "full_name", "fullname",
             "contact", "contact_name"],
    "merge_status": ["merge_status", "merge status", "status", "mail_merge_status",
                     "sent_status"],
}

# A "Merge status" cell starting with one of these means the row was already
# sent (YAMM writes "EMAIL_SENT"); such rows are skipped on re-runs.
SENT_MARKER_RE = re.compile(r"^(email_sent|sent)\b", re.I)


def is_sent_status(cell: str) -> bool:
    return bool(SENT_MARKER_RE.match((cell or "").strip()))


# ---------------------------------------------------------------------------
# CSV + variables
# ---------------------------------------------------------------------------

def norm_key(s: str) -> str:
    return re.sub(r"[\s\-]+", "_", (s or "").strip().lower())


def build_header_map(fieldnames) -> dict:
    """Map each canonical name (email/company/job_profile) to the actual CSV
    header that supplies it, using ALIASES. Returns {canonical: real_header}."""
    norm_to_real = {norm_key(h): h for h in (fieldnames or []) if h}
    resolved = {}
    for canonical, names in ALIASES.items():
        for cand in names:
            if cand in norm_to_real:
                resolved[canonical] = norm_to_real[cand]
                break
    return resolved


def row_variables(row: dict, header_map: dict, defaults: dict) -> dict:
    """All {{variables}} for a row: every column (normalized key) plus the
    canonical company/job_profile/email with fallbacks applied."""
    variables = {norm_key(k): (v or "").strip() for k, v in row.items() if k}

    email = (row.get(header_map["email"], "") if "email" in header_map else "").strip()
    variables["email"] = email

    if "name" in header_map:        # expose {{name}} even if the column is "First Name"
        variables["name"] = (row.get(header_map["name"], "") or "").strip()

    for canonical, default in (("company", defaults["company"]),
                               ("job_profile", defaults["job_profile"])):
        real = header_map.get(canonical)
        value = (row.get(real, "") if real else "").strip()
        variables[canonical] = value or default
    return variables


def render(text: str, variables: dict, missing: set) -> str:
    """Substitute {{var}} from `variables`. Unknown vars -> "" (and recorded
    in `missing` so we can warn), so recipients never see a raw {{placeholder}}."""
    def sub(m):
        key = norm_key(m.group(1))
        if key in variables:
            return variables[key]
        missing.add(m.group(1))
        return ""
    return VAR_RE.sub(sub, text)


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------

def load_template(path: str) -> tuple[str, str, bool]:
    """Return (subject, body, is_html). A leading 'Subject:' line sets the
    subject; the body is everything after the first blank line (or the whole
    file if there's no Subject line). is_html is inferred from the extension."""
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    is_html = path.lower().endswith((".html", ".htm"))

    subject = ""
    body = raw
    lines = raw.splitlines()
    if lines and lines[0].lower().startswith("subject:"):
        subject = lines[0].split(":", 1)[1].strip()
        rest = lines[1:]
        if rest and rest[0].strip() == "":   # drop one blank separator line
            rest = rest[1:]
        body = "\n".join(rest)
    return subject, body, is_html


def html_to_text(html: str) -> str:
    """Crude HTML -> plain-text for the multipart text/plain alternative."""
    text = re.sub(r"(?i)<\s*br\s*/?>", "\n", html)
    text = re.sub(r"(?i)</\s*(p|div|tr|h[1-6]|li)\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text).replace("&gt;", ">")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def build_attachment(path: str) -> MIMEBase:
    """Read a file into a MIME attachment part (resume PDF, etc.)."""
    ctype, encoding = mimetypes.guess_type(path)
    if ctype is None or encoding is not None:
        ctype = "application/octet-stream"
    maintype, subtype = ctype.split("/", 1)
    with open(path, "rb") as f:
        part = MIMEBase(maintype, subtype)
        part.set_payload(f.read())
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", "attachment",
                    filename=os.path.basename(path))
    return part


def build_message(to_addr, subject, body, is_html, from_addr=None,
                  attachments=None) -> dict:
    """Build a Gmail API send body ({'raw': ...}) for one recipient.
    With attachments, the body is wrapped in a multipart/mixed message."""
    if is_html:
        body_part = MIMEMultipart("alternative")
        body_part.attach(MIMEText(html_to_text(body), "plain", "utf-8"))
        body_part.attach(MIMEText(body, "html", "utf-8"))
    else:
        body_part = MIMEText(body, "plain", "utf-8")

    if attachments:
        msg = MIMEMultipart("mixed")
        msg.attach(body_part)
        for path in attachments:
            msg.attach(build_attachment(path))
    else:
        msg = body_part

    msg["To"] = to_addr
    msg["Subject"] = subject
    if from_addr:
        msg["From"] = from_addr
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return {"raw": raw}


# ---------------------------------------------------------------------------
# Gmail service + sent-log
# ---------------------------------------------------------------------------

def gmail_service(creds_path: str, token_path: str):
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError:
        sys.exit("Missing Google libraries. Run:\n  pip install -r requirements.txt")

    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(creds_path):
                sys.exit(f"OAuth client file not found: {creds_path}\n"
                         "Create a Google Cloud project, enable the Gmail API, and "
                         "download the OAuth client as credentials.json next to this script.")
            flow = InstalledAppFlow.from_client_secrets_file(creds_path, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)


def load_sent(sent_log: str) -> set:
    """Emails already successfully sent, so re-runs can resume without double-sending."""
    if not os.path.exists(sent_log):
        return set()
    done = set()
    with open(sent_log, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if (r.get("status") or "").lower() == "sent":
                done.add((r.get("email") or "").strip().lower())
    return done


def write_csv_back(path: str, fieldnames: list, rows: list):
    """Rewrite the recipient CSV in place, preserving column order, so the
    updated 'Merge status' column persists (this is the resume state, YAMM-style)."""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore", restval="")
        w.writeheader()
        w.writerows(rows)


def append_log(sent_log: str, email, status, subject, detail=""):
    new = not os.path.exists(sent_log)
    os.makedirs(os.path.dirname(sent_log) or ".", exist_ok=True)
    with open(sent_log, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["timestamp", "email", "status", "subject", "detail"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    email, status, subject, detail])


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def run(args):
    if not os.path.exists(args.csv):
        sys.exit(f"CSV not found: {args.csv}")
    if not os.path.exists(args.template):
        sys.exit(f"Template not found: {args.template}")

    subject_tpl, body_tpl, is_html = load_template(args.template)
    if args.subject:
        subject_tpl = args.subject
    if not subject_tpl:
        sys.exit("No subject. Add a 'Subject:' line to the template or pass --subject.")

    attachments = args.attach or []
    for path in attachments:
        if not os.path.isfile(path):
            sys.exit(f"Attachment not found: {path}")

    defaults = {"company": args.default_company, "job_profile": args.default_profile}
    already = set() if args.resend else load_sent(args.sent_log)

    with open(args.csv, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        header_map = build_header_map(fieldnames)
        if "email" not in header_map:
            sys.exit("No email column found in the CSV (looked for: "
                     + ", ".join(ALIASES["email"]) + ").")
        rows = list(reader)

    # the "Merge status" column is written back per row (resume state); create it
    # if the CSV doesn't already have one.
    ms_header = header_map.get("merge_status") or "Merge status"
    if ms_header not in fieldnames:
        fieldnames.append(ms_header)
    for r in rows:
        r.setdefault(ms_header, "")

    service = None if args.dry_run else gmail_service(args.credentials, args.token)

    print(f"CSV: {args.csv} | rows: {len(rows)} | template: {os.path.basename(args.template)} "
          f"({'HTML' if is_html else 'text'}) | mode: {'DRY-RUN' if args.dry_run else 'SEND'}")
    if attachments:
        print(f"Attachments: {', '.join(os.path.basename(p) for p in attachments)}")
    print(f"Columns -> variables: {', '.join(sorted(norm_key(h) for h in (header_map and rows[0].keys()) or []))}"
          if rows else "CSV has no rows.")

    sent = skipped = failed = 0
    all_missing: set = set()

    for i, row in enumerate(rows, 1):
        variables = row_variables(row, header_map, defaults)
        email = variables["email"]
        status_cell = (row.get(ms_header, "") or "").strip()

        if not EMAIL_RE.match(email):
            print(f"[{i}/{len(rows)}] SKIP  no/invalid email ({email!r})")
            skipped += 1
            if not args.dry_run:
                row[ms_header] = "ERROR: no/invalid email"
                write_csv_back(args.csv, fieldnames, rows)
            continue
        if email.lower() in already or (not args.resend and is_sent_status(status_cell)):
            why = status_cell if is_sent_status(status_cell) else "already sent"
            print(f"[{i}/{len(rows)}] SKIP  {why} -> {email}")
            skipped += 1
            continue

        miss: set = set()
        subject = render(subject_tpl, variables, miss)
        body = render(body_tpl, variables, miss)
        all_missing |= miss

        if args.dry_run:
            print(f"\n[{i}/{len(rows)}] DRY-RUN -> {email}")
            print(f"  Subject: {subject}")
            preview = (html_to_text(body) if is_html else body).strip()
            for line in preview.splitlines()[:6]:
                print(f"  | {line}")
            if len(preview.splitlines()) > 6:
                print("  | ...")
            if attachments:
                print(f"  Attach: {', '.join(os.path.basename(p) for p in attachments)}")
            sent += 1
            continue

        try:
            service.users().messages().send(
                userId="me",
                body=build_message(email, subject, body, is_html, args.from_addr, attachments),
            ).execute()
            print(f"[{i}/{len(rows)}] SENT  -> {email}  ({subject})")
            row[ms_header] = f"EMAIL_SENT {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            write_csv_back(args.csv, fieldnames, rows)
            append_log(args.sent_log, email, "sent", subject)
            already.add(email.lower())
            sent += 1
        except Exception as e:
            print(f"[{i}/{len(rows)}] FAIL  -> {email}  {type(e).__name__}: {e}")
            row[ms_header] = f"ERROR: {type(e).__name__}: {e}"[:200]
            write_csv_back(args.csv, fieldnames, rows)
            append_log(args.sent_log, email, "failed", subject, f"{type(e).__name__}: {e}")
            failed += 1
            continue

        if i < len(rows):
            time.sleep(max(0.0, args.delay + random.uniform(0, args.jitter)))
        if args.limit and sent >= args.limit:
            print(f"\nReached --limit {args.limit}, stopping.")
            break

    if all_missing:
        print(f"\nWarning: template used variables not found in any column "
              f"(rendered as blank): {', '.join(sorted(all_missing))}")
    label = "rendered" if args.dry_run else "sent"
    print(f"\nDone. {sent} {label}, {skipped} skipped, {failed} failed.")
    if not args.dry_run:
        print(f"Log: {args.sent_log}")


def main():
    ap = argparse.ArgumentParser(description="Gmail mail-merge: send personalized emails from a CSV.")
    ap.add_argument("--csv", required=True, help="CSV with at least an email column")
    ap.add_argument("--template", default=DEFAULT_TEMPLATE,
                    help="template file (.html or .txt) with {{variable}} placeholders")
    ap.add_argument("--subject", help="override the template's Subject: line")
    ap.add_argument("--default-company", default="your company",
                    help="fallback when a row's company is blank")
    ap.add_argument("--default-profile", default="Software Developer",
                    help="fallback when a row's job profile is blank")
    ap.add_argument("--from", dest="from_addr",
                    help='optional From header, e.g. "Your Name <you@gmail.com>"')
    ap.add_argument("--attach", nargs="+", metavar="FILE",
                    help="file(s) to attach to every email, e.g. --attach resume.pdf")
    ap.add_argument("--delay", type=float, default=8.0,
                    help="base seconds to wait between sends (default 8)")
    ap.add_argument("--jitter", type=float, default=4.0,
                    help="random extra 0..N seconds added to each delay (default 4)")
    ap.add_argument("--limit", type=int, help="stop after sending this many emails")
    ap.add_argument("--dry-run", action="store_true",
                    help="render and preview every email without sending (no login needed)")
    ap.add_argument("--resend", action="store_true",
                    help="ignore the sent-log and send to everyone again")
    ap.add_argument("--credentials", default=DEFAULT_CREDS, help="OAuth client secrets file")
    ap.add_argument("--token", default=DEFAULT_TOKEN, help="saved OAuth token file")
    ap.add_argument("--sent-log", default=DEFAULT_SENT_LOG, help="CSV log of sends (resume state)")
    run(ap.parse_args())


if __name__ == "__main__":
    main()

"""
HDFC Email Backfill Script
───────────────────────────
Scans your ENTIRE Gmail history for HDFC Bank transaction alerts
and backfills them into the expenses database.

Run this ONCE before starting the bot to import all historical data.

Usage:
  export EMAIL_ADDRESS="your_email@gmail.com"
  export EMAIL_PASSWORD="your_gmail_app_password"
  python backfill.py [options]

Options:
  --since YYYY-MM-DD    Only import emails after this date (default: all time)
  --until YYYY-MM-DD    Only import emails before this date (default: today)
  --dry-run             Parse and show results without writing to DB
  --verbose             Show every parsed transaction
  --user-id NUMBER      Telegram user ID to associate (default: 0 for backfill)
  --db PATH             Path to SQLite database (default: $DB_PATH or expenses.db)
  --batch-size NUMBER   IMAP fetch batch size (default: 50)
"""

import sys
import argparse
import imaplib
import email
import sqlite3
import logging
import time
from datetime import datetime
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from db import (
    DB_PATH, init_db, txn_fingerprint, fingerprint_exists, same_txn_exists, insert_transaction,
)
from gmail import (
    IMAP_SERVER, IMAP_PORT, EMAIL_ADDRESS, login, get_email_body, get_email_date,
)
from hdfc_parser import parse_hdfc_email

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────
# MAIN BACKFILL LOGIC
# ──────────────────────────────────────────────────────────────
def build_search_criteria(since=None, until=None):
    """
    Build IMAP search query using Gmail's X-GM-RAW for partial sender matching.
    """
    gmail_query = "from:hdfcbank"

    if since:
        d = datetime.strptime(since, "%Y-%m-%d")
        gmail_query += f" after:{d.strftime('%Y/%m/%d')}"

    if until:
        d = datetime.strptime(until, "%Y-%m-%d")
        gmail_query += f" before:{d.strftime('%Y/%m/%d')}"

    return f'(X-GM-RAW "{gmail_query}")'


def select_mailbox(mail) -> str:
    """Open All Mail on Gmail (catches archived emails too), or INBOX elsewhere."""
    try:
        status, _ = mail.select('"[Gmail]/All Mail"', readonly=True)
        if status == "OK":
            return "[Gmail]/All Mail"
    except Exception:
        pass
    mail.select("INBOX", readonly=True)
    return "INBOX"


def read_alerts(msg_data, stats) -> list[tuple[str, str | None]]:
    """Extract (body, date) from each HDFC alert in a fetched batch."""
    alerts = []
    for item in msg_data:
        if not isinstance(item, tuple):
            continue
        try:
            msg = email.message_from_bytes(item[1])
            if "alerts@hdfcbank" not in msg.get("From", "").lower():
                stats["skipped_promo"] += 1
                continue
            body = get_email_body(msg, strip_styles=False)
            if not body:
                stats["empty_body"] += 1
                continue
            alerts.append((body, get_email_date(msg)))
        except Exception as e:
            stats["errors"] += 1
            logger.warning(f"  Error reading email: {e}")
    return alerts


def describe(txn) -> str:
    return (
        f"{txn['txn_date']} | "
        f"{txn['txn_type']:6s} | {txn['mode'] or '':12s} | "
        f"₹{txn['amount']:>10,.2f} | "
        f"{txn['merchant'] or 'Unknown':30s}"
    )


def import_transaction(cursor, txn, body, args, stats):
    """Store one parsed transaction, or only report it on a dry run."""
    fingerprint = txn_fingerprint(body)
    # The content check catches emails stored under an older fingerprint
    if fingerprint_exists(cursor, fingerprint) or same_txn_exists(cursor, args.user_id, txn):
        stats["duplicates"] += 1
        return

    if args.dry_run:
        stats["would_import"] += 1
        if args.verbose:
            logger.info(f"  [DRY RUN] {describe(txn)}")
            if not txn["merchant"] and args.debug:
                logger.info(f"  [EMAIL BODY]:\n{body[:600]}\n")
        return

    category = insert_transaction(cursor, args.user_id, txn, fingerprint)
    stats["imported"] += 1
    if args.verbose:
        logger.info(f"  ✅ {describe(txn)} [{category}]")


def import_alerts(cursor, alerts, args, stats):
    """Parse alerts in parallel and import each one as its result arrives."""
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(parse_hdfc_email, body): (body, date) for body, date in alerts}
        for future in as_completed(futures):
            body, email_date = futures[future]
            txn = future.result()
            if not txn:
                stats["unparseable"] += 1
                continue
            if email_date:
                txn["txn_date"] = email_date
            try:
                import_transaction(cursor, txn, body, args, stats)
            except Exception as e:
                stats["errors"] += 1
                logger.warning(f"  Error processing email: {e}")


def log_progress(processed, total, start_time):
    rate = processed / (time.time() - start_time)
    logger.info(
        f"  Progress: {processed}/{total} "
        f"({processed/total*100:.0f}%) | "
        f"{rate:.1f} emails/sec | "
        f"~{(total - processed) / rate:.0f}s remaining"
    )


def print_summary(stats, dry_run, elapsed):
    print("\n" + "═" * 55)
    print("  BACKFILL COMPLETE")
    print("═" * 55)
    print(f"  Total HDFC emails found:    {stats['total_emails']:>8,}")
    print(f"  Skipped (promotional):      {stats['skipped_promo']:>8,}")
    print(f"  Skipped (empty body):       {stats['empty_body']:>8,}")
    print(f"  Could not parse:            {stats['unparseable']:>8,}")
    print(f"  Duplicates skipped:         {stats['duplicates']:>8,}")
    print(f"  Errors:                     {stats['errors']:>8,}")
    print("  " + "─" * 53)
    if dry_run:
        print(f"  Would import:               {stats['would_import']:>8,}")
        print("  (re-run without --dry-run to actually import)")
    else:
        print(f"  ✅ Imported:                 {stats['imported']:>8,}")
    print(f"  Time elapsed:               {elapsed:>7.1f}s")
    print("═" * 55)


def print_data_span(cursor, user_id):
    cursor.execute("""
        SELECT MIN(txn_date), MAX(txn_date), COUNT(*), SUM(amount), COUNT(DISTINCT category)
        FROM transactions WHERE user_id = ?
    """, (user_id,))
    earliest, latest, count, total, categories = cursor.fetchone()
    print("\n  📊 Your expense data now spans:")
    print(f"     {earliest}  →  {latest}")
    print(f"     {count:,} transactions totalling ₹{total:,.2f}")
    print(f"     across {categories} categories")
    print("\n  Start the bot and use /summary or /monthly to explore!")


def backfill(args):
    init_db(args.db)

    logger.info(f"Connecting to {IMAP_SERVER}:{IMAP_PORT} as {EMAIL_ADDRESS}...")
    try:
        mail = login()
    except imaplib.IMAP4.error as e:
        logger.error(f"IMAP login failed: {e}")
        logger.error("Make sure you're using an App Password for Gmail.")
        sys.exit(1)

    logger.info(f"Searching in: {select_mailbox(mail)}")
    criteria = build_search_criteria(args.since, args.until)
    logger.info(f"IMAP search: {criteria}")
    status, message_ids = mail.search(None, criteria)

    if status != "OK" or not message_ids[0]:
        logger.info("No HDFC emails found matching criteria.")
        mail.logout()
        return

    all_ids = message_ids[0].split()
    total_emails = len(all_ids)
    logger.info(f"Found {total_emails} HDFC emails to process")

    stats = Counter(total_emails=total_emails)
    conn = sqlite3.connect(args.db)
    c = conn.cursor()
    start_time = time.time()

    for batch_start in range(0, total_emails, args.batch_size):
        batch_ids = all_ids[batch_start:batch_start + args.batch_size]
        batch_end = batch_start + len(batch_ids)

        status, msg_data = mail.fetch(b",".join(batch_ids), "(RFC822)")
        if status != "OK":
            logger.warning(f"Failed to fetch batch {batch_start}-{batch_end}")
            continue

        import_alerts(c, read_alerts(msg_data, stats), args, stats)
        conn.commit()
        log_progress(batch_end, total_emails, start_time)

    mail.logout()
    print_summary(stats, args.dry_run, time.time() - start_time)
    if stats["imported"] > 0:
        print_data_span(c, args.user_id)
    conn.close()


# ──────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Backfill HDFC Bank transaction emails into expense tracker",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Dry run — see what would be imported
  python backfill.py --dry-run --verbose

  # Import everything
  python backfill.py

  # Import only last 6 months
  python backfill.py --since 2025-09-01

  # Import a specific date range
  python backfill.py --since 2024-01-01 --until 2024-12-31 --verbose
        """
    )
    parser.add_argument("--since", type=str, default=None,
                        help="Only import emails after YYYY-MM-DD")
    parser.add_argument("--until", type=str, default=None,
                        help="Only import emails before YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true",
                        help="Parse and display without writing to DB")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Show every transaction as it's processed")
    parser.add_argument("--user-id", type=int, default=0,
                        help="Telegram user ID to associate (default: 0)")
    parser.add_argument("--db", type=str, default=DB_PATH,
                        help="SQLite database path (default: $DB_PATH or expenses.db)")
    parser.add_argument("--batch-size", type=int, default=50,
                        help="IMAP fetch batch size (default: 50)")
    parser.add_argument("--workers", type=int, default=2,
                        help="Parallel LLM workers (default: 2)")
    parser.add_argument("--debug", action="store_true",
                        help="Print email body when merchant is Unknown")

    args = parser.parse_args()

    # Validate dates
    for date_arg, name in [(args.since, "--since"), (args.until, "--until")]:
        if date_arg:
            try:
                datetime.strptime(date_arg, "%Y-%m-%d")
            except ValueError:
                logger.error(f"{name} must be in YYYY-MM-DD format")
                sys.exit(1)

    if EMAIL_ADDRESS == "your_email@gmail.com":
        print("⚠️  Set your email credentials first:")
        print("   export EMAIL_ADDRESS='your_email@gmail.com'")
        print("   export EMAIL_PASSWORD='your_gmail_app_password'")
        sys.exit(1)

    backfill(args)


if __name__ == "__main__":
    main()

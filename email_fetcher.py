"""
HDFC Email Fetcher
──────────────────
Polls Gmail via IMAP for new HDFC Bank transaction alerts,
parses them, and saves transactions directly to the SQLite DB.

Run this as a background service alongside bot.py.
"""

import os
import sys
import time
import imaplib
import email
import sqlite3
from datetime import datetime, timedelta
import logging

from db import (
    DB_PATH, init_db, txn_fingerprint, fingerprint_exists, ref_no_exists,
    same_txn_exists, insert_transaction,
)
from hdfc_parser import parse_hdfc_email
from gmail import EMAIL_ADDRESS, login, decode_mime_words, get_email_body, get_email_date

CHAT_ID       = int(os.environ.get("CHAT_ID", "0"))
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "60"))  # seconds

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)


def save_email(cursor, msg) -> bool:
    """Save the transaction in an email. Returns False if there is nothing new to save."""
    body = get_email_body(msg)
    if not body:
        return False
    subject = decode_mime_words(msg.get("Subject", ""))[:60]

    # Check the fingerprint first, because parsing costs an LLM call
    fingerprint = txn_fingerprint(body)
    if fingerprint_exists(cursor, fingerprint):
        logger.debug(f"Duplicate skipped: {subject}")
        return False

    txn = parse_hdfc_email(body)
    if not txn:
        logger.debug(f"Could not parse: {subject}")
        return False

    # Always use the email Date: header as ground truth
    txn["txn_date"] = get_email_date(msg) or datetime.now().strftime("%Y-%m-%d")

    if txn["ref_no"] and ref_no_exists(cursor, txn["ref_no"]):
        logger.debug(f"Duplicate skipped (ref_no match): {subject}")
        return False
    if same_txn_exists(cursor, CHAT_ID, txn):
        logger.debug(f"Duplicate skipped (content match): {subject}")
        return False

    category = insert_transaction(cursor, CHAT_ID, txn, fingerprint)
    logger.info(
        f"Saved: {txn['txn_date']} | "
        f"{txn['txn_type']} | {txn['mode']} | "
        f"Rs{txn['amount']:,.2f} | "
        f"{txn['merchant'] or 'Unknown'} [{category}]"
    )
    return True


def fetch_and_save():
    """Fetch recent HDFC emails and save new transactions to DB."""
    try:
        mail = login()
        mail.select("inbox")

        since = (datetime.now() - timedelta(days=2)).strftime("%Y/%m/%d")
        status, message_ids = mail.search(None, f'(X-GM-RAW "from:hdfcbank.bank.in after:{since}")')
        if status != "OK" or not message_ids[0]:
            logger.debug("No new HDFC emails")
            mail.logout()
            return

        ids = message_ids[0].split()
        logger.info(f"Found {len(ids)} new HDFC email(s)")

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        saved = 0

        for mid in ids:
            status, msg_data = mail.fetch(mid, "(RFC822)")
            if status != "OK":
                continue
            try:
                if save_email(c, email.message_from_bytes(msg_data[0][1])):
                    saved += 1
            except Exception as e:
                logger.error(f"Error processing email: {e}")

        conn.commit()
        conn.close()
        mail.logout()

        if saved:
            logger.info(f"Saved {saved} new transaction(s) to DB")

    except imaplib.IMAP4.error as e:
        logger.error(f"IMAP error: {e}")
    except Exception as e:
        logger.error(f"Unexpected error: {e}")


def main():
    if EMAIL_ADDRESS == "your_email@gmail.com":
        print("Set EMAIL_ADDRESS, EMAIL_PASSWORD, CHAT_ID env vars first.")
        sys.exit(1)

    init_db()

    logger.info(f"Email fetcher started — polling every {POLL_INTERVAL}s")
    logger.info(f"Monitoring: {EMAIL_ADDRESS}")

    while True:
        fetch_and_save()
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()

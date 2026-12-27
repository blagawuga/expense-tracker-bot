"""Turns an HDFC Bank alert email into a transaction, using an LLM.

Set LLM_PROVIDER=ollama to parse locally, or LLM_PROVIDER=groq to use Groq Cloud.
"""

import json
import logging
import os
import re
import threading
from datetime import datetime

logger = logging.getLogger(__name__)

LLM_PROVIDER   = os.environ.get("LLM_PROVIDER", "groq")   # "ollama" or "groq"
OLLAMA_HOST    = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL   = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
GROQ_MODEL     = os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant")

PARSE_PROMPT = """You are a bank transaction email parser for HDFC Bank India.

Extract transaction details from the email text and return a JSON object.

Rules:
- amount: transaction amount as a number. null if not a transaction.
- txn_type: "DEBIT" if money left the account, "CREDIT" if money came in.
- mode: payment method — one of: "Credit Card", "Debit Card", "UPI", "UPI Mandate", "NEFT", "IMPS", "Auto Debit". null if unknown.
- merchant: short clean merchant/person name. For UPI, extract the READABLE NAME that appears AFTER the VPA handle (after the @domain part). E.g. "q889129699@ybl TAMANNA KHATUN" → merchant is "Tamanna Khatun". For cards, use the merchant name. null if truly unknown.
- card_last4: last 4 digits of card/account if mentioned, else null.
- ref_no: transaction reference number if present, else null.
- txn_date: date in YYYY-MM-DD format. Dates like "10-03-26" mean 2026-03-10. null if not found.
- is_transaction: true only for real money movements. false for OTP, login alerts, promo, mandate setup.

Return ONLY valid JSON, no explanation, no markdown.

Examples:
Input: "Rs.150.00 has been debited from account 0139 to VPA ibkpos.ep191406@icici M S ABC OUTMEDIA on 10-03-26. UPI ref 600661287781"
Output: {"amount": 150.0, "txn_type": "DEBIT", "mode": "UPI", "merchant": "M S ABC Outmedia", "card_last4": "0139", "ref_no": "600661287781", "txn_date": "2026-03-10", "is_transaction": true}

Input: "Thank you for using your HDFC Bank Credit Card ending 9407 for Rs 963.00 at SWIGGY on 04-10-2022"
Output: {"amount": 963.0, "txn_type": "DEBIT", "mode": "Credit Card", "merchant": "Swiggy", "card_last4": "9407", "ref_no": null, "txn_date": "2022-10-04", "is_transaction": true}

Input: "Rs.120.00 has been debited from account 0139 to VPA q889129699@ybl TAMANNA KHATUN on 11-03-26. UPI ref 398758306583"
Output: {"amount": 120.0, "txn_type": "DEBIT", "mode": "UPI", "merchant": "Tamanna Khatun", "card_last4": "0139", "ref_no": "398758306583", "txn_date": "2026-03-11", "is_transaction": true}

Email:
{email_text}"""


def _build_prompt(email_snippet: str) -> str:
    return PARSE_PROMPT.replace("{email_text}", email_snippet)


def _call_ollama(email_snippet: str) -> str:
    import requests
    response = requests.post(
        f"{OLLAMA_HOST}/api/chat",
        json={
            "model": OLLAMA_MODEL,
            "messages": [{"role": "user", "content": _build_prompt(email_snippet)}],
            "stream": False,
            "format": "json",
        },
        timeout=60,
    )
    response.raise_for_status()
    return response.json()["message"]["content"]


_groq_local = threading.local()

def _get_groq_client():
    if not hasattr(_groq_local, "client"):
        from groq import Groq
        _groq_local.client = Groq()
    return _groq_local.client


def _call_groq(email_snippet: str) -> str:
    client = _get_groq_client()
    response = client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[{"role": "user", "content": _build_prompt(email_snippet)}],
        max_completion_tokens=256,
        temperature=0,
        stream=False,
        response_format={"type": "json_object"},
    )
    return response.choices[0].message.content


def _clean_email(text: str) -> str:
    """Strip CSS/HTML noise and extract only human-readable content."""
    # Remove everything before Dear (CSS, media queries etc.)
    m = re.search(r"(Dear\s+(?:Customer|Card\s+Member|Cardholder).*)", text, re.IGNORECASE | re.DOTALL)
    if m:
        text = m.group(1)
    # Strip any remaining HTML tags
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_hdfc_email(text: str) -> dict | None:
    """
    Parse HDFC Bank email using LLM (Ollama locally or Groq on cloud).
    Returns dict with: amount, txn_type, merchant, card_last4, ref_no, txn_date
    or None if not a transaction email.
    """
    raw = ""
    try:
        email_snippet = _clean_email(text)[:800]
        if LLM_PROVIDER == "ollama":
            raw = _call_ollama(email_snippet)
        else:
            raw = _call_groq(email_snippet)
        # Strip markdown code fences if model ignores format instruction
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-z]*\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw)

        data = json.loads(raw)

        if not isinstance(data, dict):
            logger.error(f"LLM returned non-dict: {raw[:200]}")
            return None
        if not data.get("is_transaction"):
            return None
        if not data.get("amount"):
            return None
        return {
            "amount": float(str(data["amount"]).replace(",", "")),
            "txn_type": data.get("txn_type", "DEBIT"),
            "mode": data.get("mode"),
            "merchant": data.get("merchant"),
            "card_last4": data.get("card_last4"),
            "ref_no": data.get("ref_no"),
            "txn_date": data.get("txn_date") or datetime.now().strftime("%Y-%m-%d"),
        }

    except Exception as e:
        logger.error(f"LLM parser error ({LLM_PROVIDER}): {e}")
        if raw:
            logger.error(f"  Raw response was: {raw[:300]}")
        return None

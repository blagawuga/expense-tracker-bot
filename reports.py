"""Builds the text of the /summary and /drilldown replies."""

from datetime import datetime, timedelta

MODE_EMOJI = {
    "Credit Card": "💳",
    "Debit Card":  "🏦",
    "UPI":         "📱",
    "UPI Mandate": "🔁",
    "NEFT":        "🏛",
    "IMPS":        "⚡",
    "Auto Debit":  "🔄",
}


def resolve_date_range(args: list[str], now: datetime) -> tuple[str, str, str] | None:
    """
    Parse date range from command args. Supports:
      today                     → today only
      yesterday                 → yesterday only
      week                      → last 7 days
      month                     → this calendar month
      year                      → this calendar year
      YYYY-MM-DD                → from that date to today
      YYYY-MM-DD  YYYY-MM-DD    → explicit range
    Returns (date_from, date_to, label) or None on parse error.
    """
    today     = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")

    tags = {
        "today":     (today,                          today,  "Today"),
        "yesterday": (yesterday,                      yesterday, "Yesterday"),
        "week":      ((now - timedelta(days=6)).strftime("%Y-%m-%d"), today, "Last 7 days"),
        "month":     (now.strftime("%Y-%m-01"),       today,  now.strftime("%B %Y")),
        "year":      (now.strftime("%Y-01-01"),       today,  now.strftime("%Y")),
    }

    if not args:
        return tags["month"]

    if len(args) == 1:
        tag = args[0].lower()
        if tag in tags:
            return tags[tag]
        try:
            d = datetime.strptime(args[0], "%Y-%m-%d").strftime("%Y-%m-%d")
            return d, today, f"{args[0]} → today"
        except ValueError:
            return None

    if len(args) == 2:
        def resolve(s):
            t = s.lower()
            if t in tags:
                return tags[t][0]   # use the "from" date of the tag
            return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
        try:
            d_from = resolve(args[0])
            d_to   = resolve(args[1])
            return d_from, d_to, f"{d_from} → {d_to}"
        except ValueError:
            return None

    return None


def fill_unknown(df):
    """Name missing merchants and modes, so grouping and formatting need no null checks."""
    return df.fillna({"merchant": "Unknown", "mode": "Unknown"})


def is_date_token(s: str) -> bool:
    return resolve_date_range([s], datetime.now()) is not None


def split_category_and_dates(args: list[str]) -> tuple[str, list[str]]:
    """Split "Food & Dining 2025-01-01 today" into the category and up to 2 trailing dates."""
    split = len(args)
    while split > max(0, len(args) - 2) and is_date_token(args[split - 1]):
        split -= 1
    return " ".join(args[:split]), args[split:]


def md(text: str) -> str:
    """Escape special characters for Telegram legacy Markdown."""
    return str(text).replace("_", "\\_").replace("*", "\\*").replace("`", "\\`").replace("[", "\\[")


def percent(part: float, total: float) -> float:
    return part / total * 100 if total else 0


def mode_emoji(mode) -> str:
    return MODE_EMOJI.get(mode, "💲")


def overview_message(df, label: str) -> str:
    debits  = df[df["txn_type"] == "DEBIT"]
    credits = df[df["txn_type"] == "CREDIT"]
    total_debit  = debits["amount"].sum()
    total_credit = credits["amount"].sum()

    lines = [
        f"📊 *{label}*\n",
        f"💸 Debited:   ₹{total_debit:>12,.2f}  ({len(debits)} txns)",
        f"💰 Credited:  ₹{total_credit:>12,.2f}  ({len(credits)} txns)",
        f"📉 Net outflow: ₹{total_debit - total_credit:>10,.2f}",
    ]

    # Debits only: what was actually spent
    if not debits.empty:
        by_mode = debits.groupby("mode")["amount"].agg(["sum", "count"]).sort_values("sum", ascending=False)
        lines.append("\n*By Payment Mode (debits):*")
        for mode, row in by_mode.iterrows():
            pct = percent(row["sum"], total_debit)
            lines.append(f"  {mode_emoji(mode)} {mode:14s}  ₹{row['sum']:>10,.2f}  {pct:4.0f}%  ({int(row['count'])} txns)")

    by_cat = debits.groupby("category")["amount"].sum().sort_values(ascending=False)
    lines.append("\n*By Category (debits):*")
    for cat, amt in by_cat.items():
        pct = percent(amt, total_debit)
        bar = "█" * int(pct / 5)
        lines.append(f"  {md(cat):20s}  ₹{amt:>10,.2f}  {pct:4.0f}%  {bar}")

    return "\n".join(lines)


def top_transactions_message(df, label: str) -> str:
    top = df.nlargest(20, "amount")
    lines = [f"*Top {len(top)} transactions ({label}):*\n"]
    for _, r in top.iterrows():
        arrow    = "↑" if r["txn_type"] == "CREDIT" else "↓"
        merchant = md(r["merchant"])[:22]
        mode     = md(r["mode"])[:12]
        lines.append(
            f"{arrow}{mode_emoji(r['mode'])} ₹{r['amount']:>9,.2f}  {merchant:<22s}  {mode:<12s}  {r['txn_date']}"
        )
    return "\n".join(lines)


def mode_messages(df) -> list[str]:
    """Top debits for each payment mode used more than once."""
    messages = []
    for mode, group in df[df["txn_type"] == "DEBIT"].groupby("mode"):
        if len(group) < 2:
            continue
        lines = [f"{mode_emoji(mode)} *{md(mode)} — ₹{group['amount'].sum():,.2f} ({len(group)} txns):*\n"]
        for _, r in group.nlargest(10, "amount").iterrows():
            merchant = md(r["merchant"])[:28]
            lines.append(f"  ₹{r['amount']:>9,.2f}  {merchant:<28s}  {r['txn_date']}")
        messages.append("\n".join(lines))
    return messages


def merchant_totals(df):
    return (
        df.groupby("merchant")["amount"]
        .agg(["sum", "count"])
        .sort_values("sum", ascending=False)
    )


def modes_used(txns) -> str:
    counts = txns["mode"].value_counts()
    return "  ".join(
        f"{mode_emoji(mode)} {mode}" + (f" ×{count}" if count > 1 else "")
        for mode, count in counts.items()
    )


def pareto_message(df, category: str, label: str) -> str:
    """Merchants by spend, stopping once they cover 80% of the total."""
    total = df["amount"].sum()
    by_merchant = merchant_totals(df)

    lines = [
        f"🔍 *{md(category)}* — {label}\n",
        f"Total: ₹{total:,.2f}  ({len(df)} txns)\n",
        "*Merchants (Pareto):*",
    ]
    cumulative = 0.0
    for shown, (merchant, row) in enumerate(by_merchant.iterrows(), start=1):
        pct         = percent(row["sum"], total)
        cumulative += pct
        bar         = "█" * max(1, int(pct / 4))
        name        = md(merchant)[:24]
        count       = int(row["count"])
        txns        = df[df["merchant"] == merchant]

        lines.append(f"  {name:<24s}  ₹{row['sum']:>10,.2f}  {pct:4.0f}%  {bar}")
        lines.append(f"  {'':24s}  {count} txn{'s' if count > 1 else ''}  cumulative {cumulative:.0f}%")
        lines.append(f"  {'':24s}  {modes_used(txns)}  ↓DEBIT")

        if cumulative >= 80:
            rest = by_merchant.iloc[shown:]
            if not rest.empty:
                lines.append(f"\n  ↳ remaining {len(rest)} merchant(s): ₹{rest['sum'].sum():,.2f} ({100-cumulative:.0f}%)")
            break
    return "\n".join(lines)


def merchant_messages(df) -> list[str]:
    """Every transaction, one message per merchant."""
    messages = []
    for merchant, group in merchant_totals(df).iterrows():
        txns = df[df["merchant"] == merchant].sort_values("amount", ascending=False)
        lines = [f"*{md(merchant)[:30]}* — ₹{group['sum']:,.2f}\n"]
        for _, r in txns.iterrows():
            mode = r["mode"][:12]
            lines.append(f"  ₹{r['amount']:>9,.2f}  {mode:<12s}  {r['txn_date']}")
        messages.append("\n".join(lines))
    return messages

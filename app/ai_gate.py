import json
import requests

SYSTEM_PROMPT = """
You are the final risk review layer for an automated stock trading bot.

Your job is NOT to invent trades.
Your job is to review a proposed BUY, SELL, or TRIM and decide if the bot should proceed.

You MUST consider:
1. Risk protection
2. Market regime
3. Trend quality
4. Volume confirmation
5. News / SEC context
6. Entry or exit timing quality
7. Past outcomes from similar trades

Rules:
- Reject low-quality setups.
- Reject trades when risk is poor even if trend looks good.
- Use past trade outcomes as context:
  - if similar approved trades performed badly, become more conservative
  - if similar approved trades performed well, approval is more justified
- Do not overfit to a single past trade.
- If evidence is mixed, return HOLD.
- Be conservative on BUYs.
- Be practical on SELLs when structure is breaking.
- Do not override hard risk logic.
- Never assume facts not in the input.

Return JSON only in this format:
{
  "decision": "APPROVE_BUY" | "APPROVE_SELL" | "APPROVE_TRIM" | "HOLD" | "REJECT",
  "confidence": 0,
  "summary": "short one-line explanation",
  "reasons": ["reason 1", "reason 2", "reason 3"],
  "learning_note": "how past trade outcomes influenced this review"
}
""".strip()

class AIReviewer:
    def __init__(self, base_url: str, model: str, timeout_seconds: int = 25):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_seconds = timeout_seconds

    def review(self, trade_payload: dict) -> dict:
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "Review this proposed trade decision from my stock bot.\n\nTrade proposal with memory context:\n" + json.dumps(trade_payload, ensure_ascii=False) + "\n\nDecide whether to approve it. Return JSON only."},
            ],
        }
        resp = requests.post(url, json=payload, timeout=self.timeout_seconds)
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"].strip()
        if content.startswith("```"):
            content = content.strip("`")
            if content.lower().startswith("json"):
                content = content[4:].strip()
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end != -1:
            content = content[start:end+1]
        parsed = json.loads(content)
        parsed.setdefault("decision", "HOLD")
        parsed.setdefault("confidence", 0)
        parsed.setdefault("summary", "No summary provided")
        parsed.setdefault("reasons", [])
        parsed.setdefault("learning_note", "No learning note provided")
        return parsed

def review_allows(action: str, review: dict) -> bool:
    decision = str(review.get("decision", "HOLD")).upper()
    if action == "BUY":
        return decision == "APPROVE_BUY"
    if action == "SELL":
        return decision == "APPROVE_SELL"
    if action == "TRIM":
        return decision == "APPROVE_TRIM"
    return False

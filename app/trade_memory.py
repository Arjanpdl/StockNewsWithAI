import json
import os
from collections import deque

class TradeMemory:
    def __init__(self, path: str, max_records: int = 500):
        self.path = path
        self.max_records = max_records
        self.records = deque(maxlen=max_records)
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                data = json.load(open(self.path, "r", encoding="utf-8"))
                if isinstance(data, list):
                    for row in data[-self.max_records:]:
                        if isinstance(row, dict):
                            self.records.append(row)
            except Exception:
                pass

    def save(self):
        json.dump(list(self.records), open(self.path, "w", encoding="utf-8"), indent=2)

    def add_record(self, record: dict):
        self.records.append(record)
        self.save()

    def last_n(self, n: int = 20):
        return list(self.records)[-n:]

    def similar_trades(self, symbol: str, action: str, min_score=None, confidence=None, limit: int = 6):
        rows = []
        for r in reversed(self.records):
            if r.get("symbol") != symbol:
                continue
            if r.get("action") != action:
                continue
            if min_score is not None and int(r.get("score", 0)) < int(min_score) - 2:
                continue
            if confidence is not None and abs(int(r.get("confidence", 0)) - int(confidence)) > 2:
                continue
            rows.append(r)
            if len(rows) >= limit:
                break
        return rows

    def action_stats(self, action: str, last_n: int = 50):
        rows = [r for r in self.last_n(last_n) if r.get("action") == action and r.get("pnl_pct") is not None]
        if not rows:
            return {"count": 0, "win_rate": 0.0, "avg_pnl_pct": 0.0}
        wins = sum(1 for r in rows if float(r.get("pnl_pct", 0.0)) > 0)
        avg = sum(float(r.get("pnl_pct", 0.0)) for r in rows) / len(rows)
        return {"count": len(rows), "win_rate": wins / len(rows), "avg_pnl_pct": avg}

    def symbol_stats(self, symbol: str, last_n: int = 20):
        rows = [r for r in self.last_n(last_n) if r.get("symbol") == symbol and r.get("pnl_pct") is not None]
        if not rows:
            return {"count": 0, "win_rate": 0.0, "avg_pnl_pct": 0.0}
        wins = sum(1 for r in rows if float(r.get("pnl_pct", 0.0)) > 0)
        avg = sum(float(r.get("pnl_pct", 0.0)) for r in rows) / len(rows)
        return {"count": len(rows), "win_rate": wins / len(rows), "avg_pnl_pct": avg}

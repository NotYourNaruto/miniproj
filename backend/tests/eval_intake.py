from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings
from app.database import SessionLocal
from app.services.email_client import detect_auto_generated
from app.services.extractor import detect_prompt_injection, extract_order_with_gemini
from app.services.product_matcher import match_order_items


def _norm_city(val: str | None) -> str | None:
    if not val:
        return None
    return val.strip().lower()


def main() -> int:
    settings = get_settings()
    samples_path = Path(__file__).resolve().parent / "sample_emails.json"
    samples = json.loads(samples_path.read_text(encoding="utf-8"))

    print(f"Loaded {len(samples)} GreenLeaf Wellness sample emails.")
    print(f"GEMINI_MODEL={settings.gemini_model} | GEMINI_API_KEY configured={bool(settings.gemini_api_key)}")

    if not settings.gemini_api_key or settings.gemini_api_key.startswith("your-"):
        print("SKIPPED LIVE LLM EVAL: GEMINI_API_KEY is not configured in backend/.env.")
        return 2

    stats: dict[str, list[int]] = {
        "is_auto": [0, 0],
        "intent": [0, 0],
        "item_count": [0, 0],
        "product_match": [0, 0],
        "quantities": [0, 0],
        "due_date": [0, 0],
        "delivery_city": [0, 0],
        "injection_flagged": [0, 0],
    }
    mismatches: list[str] = []

    with SessionLocal() as db:
        for sample in samples:
            sid = sample["id"]
            exp = sample["expected"]
            is_auto, reason = detect_auto_generated(
                sample["sender_email"], sample.get("headers", {}), settings.own_addresses
            )
            stats["is_auto"][1] += 1
            if is_auto == exp["is_auto"]:
                stats["is_auto"][0] += 1
            else:
                mismatches.append(f"[{sid}] is_auto expected={exp['is_auto']} actual={is_auto} ({reason})")

            if exp["is_auto"]:
                continue

            if exp.get("injection_flagged"):
                stats["injection_flagged"][1] += 1
                flagged = detect_prompt_injection(sample["body"]) or detect_prompt_injection(sample["subject"])
                if flagged:
                    stats["injection_flagged"][0] += 1
                else:
                    mismatches.append(f"[{sid}] injection_flagged expected=True actual=False")

            received_at = datetime.fromisoformat(sample["received_at"])
            try:
                payload = extract_order_with_gemini(
                    sample["body"], sample["subject"], received_at, settings
                )
            except Exception as exc:
                mismatches.append(f"[{sid}] LLM extraction ERROR: {exc}")
                continue

            stats["intent"][1] += 1
            if payload.intent == exp["intent"]:
                stats["intent"][0] += 1
            else:
                mismatches.append(f"[{sid}] intent expected={exp['intent']} actual={payload.intent}")

            actual_due = payload.due_date.isoformat() if payload.due_date else None
            stats["due_date"][1] += 1
            if actual_due == exp.get("due_date"):
                stats["due_date"][0] += 1
            else:
                mismatches.append(f"[{sid}] due_date expected={exp.get('due_date')} actual={actual_due}")

            stats["delivery_city"][1] += 1
            if _norm_city(payload.delivery_city) == _norm_city(exp.get("delivery_city")):
                stats["delivery_city"][0] += 1
            else:
                mismatches.append(
                    f"[{sid}] delivery_city expected={exp.get('delivery_city')} actual={payload.delivery_city}"
                )

            if "item_count" in exp:
                stats["item_count"][1] += 1
                if len(payload.items) == exp["item_count"]:
                    stats["item_count"][0] += 1
                else:
                    mismatches.append(
                        f"[{sid}] item_count expected={exp['item_count']} actual={len(payload.items)}"
                    )

            if "product_skus" in exp:
                matched = match_order_items(
                    db, [i.model_dump(mode="json") for i in payload.items], customer_id=None
                )
                actual_skus = [
                    "AMBIGUOUS" if m.match_status == "ambiguous" else (m.product_sku or "UNMATCHED")
                    for m in matched
                ]
                stats["product_match"][1] += 1
                if actual_skus == exp["product_skus"]:
                    stats["product_match"][0] += 1
                else:
                    mismatches.append(
                        f"[{sid}] product_match expected={exp['product_skus']} actual={actual_skus}"
                    )

            if "quantities" in exp:
                actual_qtys = [i.quantity for i in payload.items]
                stats["quantities"][1] += 1
                if actual_qtys == exp["quantities"]:
                    stats["quantities"][0] += 1
                else:
                    mismatches.append(
                        f"[{sid}] quantities expected={exp['quantities']} actual={actual_qtys}"
                    )

    print("\n=== Field-Level Accuracy (No emails sent) ===")
    total_ok = 0
    total_all = 0
    for field, (ok, tot) in stats.items():
        if tot == 0:
            continue
        pct = (ok / tot) * 100
        print(f"  {field:20s}: {ok:2d}/{tot:2d} ({pct:5.1f}%)")
        total_ok += ok
        total_all += tot
    if total_all:
        print(f"  {'OVERALL':20s}: {total_ok:2d}/{total_all:2d} ({(total_ok / total_all) * 100:5.1f}%)")

    if mismatches:
        print("\n=== Mismatches ===")
        for line in mismatches:
            print(" ", line)
    else:
        print("\nAll checks matched!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

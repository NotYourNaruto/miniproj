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

    print(f"Loaded {len(samples)} sample emails.")
    print(f"GEMINI_MODEL={settings.gemini_model} | GEMINI_API_KEY configured={bool(settings.gemini_api_key)}")

    if not settings.gemini_api_key or settings.gemini_api_key.startswith("your-"):
        print(
            "\nSKIPPED LIVE LLM EVAL: GEMINI_API_KEY is not configured in backend/.env.\n"
            "Set GEMINI_API_KEY and GEMINI_MODEL in backend/.env and re-run:\n"
            "  python tests/eval_intake.py"
        )
        # Still verify deterministic auto-reply & injection detection across the 15 samples
        auto_ok = 0
        auto_total = 0
        inj_ok = 0
        inj_total = 0
        for s in samples:
            exp = s["expected"]
            is_auto, _ = detect_auto_generated(s["sender_email"], s.get("headers", {}), settings.own_addresses)
            auto_total += 1
            if is_auto == exp["is_auto"]:
                auto_ok += 1
            if exp.get("injection_flagged"):
                inj_total += 1
                if detect_prompt_injection(s["body"]):
                    inj_ok += 1
        print(f"Offline safety checks -> auto_detect: {auto_ok}/{auto_total}, injection_flag: {inj_ok}/{inj_total}")
        return 2

    stats: dict[str, list[int]] = {
        "is_auto": [0, 0],
        "intent": [0, 0],
        "item_count": [0, 0],
        "product_match": [0, 0],
        "quantities": [0, 0],
        "ply": [0, 0],
        "dimensions": [0, 0],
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

            # Intent
            stats["intent"][1] += 1
            if payload.intent == exp["intent"]:
                stats["intent"][0] += 1
            else:
                mismatches.append(f"[{sid}] intent expected={exp['intent']} actual={payload.intent}")

            # Due date
            actual_due = payload.due_date.isoformat() if payload.due_date else None
            stats["due_date"][1] += 1
            if actual_due == exp.get("due_date"):
                stats["due_date"][0] += 1
            else:
                mismatches.append(f"[{sid}] due_date expected={exp.get('due_date')} actual={actual_due}")

            # Delivery city
            stats["delivery_city"][1] += 1
            if _norm_city(payload.delivery_city) == _norm_city(exp.get("delivery_city")):
                stats["delivery_city"][0] += 1
            else:
                mismatches.append(
                    f"[{sid}] delivery_city expected={exp.get('delivery_city')} actual={payload.delivery_city}"
                )

            # Item count
            if "item_count" in exp:
                stats["item_count"][1] += 1
                if len(payload.items) == exp["item_count"]:
                    stats["item_count"][0] += 1
                else:
                    mismatches.append(
                        f"[{sid}] item_count expected={exp['item_count']} actual={len(payload.items)}"
                    )

            # Product match (via deterministic matcher)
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

            if "ply" in exp:
                actual_plies = [i.ply for i in payload.items]
                stats["ply"][1] += 1
                if actual_plies == exp["ply"]:
                    stats["ply"][0] += 1
                else:
                    mismatches.append(f"[{sid}] ply expected={exp['ply']} actual={actual_plies}")

            if "dimensions" in exp:
                actual_dims = [
                    i.dimensions.model_dump() if i.dimensions else None for i in payload.items
                ]
                stats["dimensions"][1] += 1
                if actual_dims == exp["dimensions"]:
                    stats["dimensions"][0] += 1
                else:
                    mismatches.append(
                        f"[{sid}] dimensions expected={exp['dimensions']} actual={actual_dims}"
                    )

    print("\n=== Field-Level Accuracy ===")
    for field, (passed, total) in stats.items():
        if total == 0:
            continue
        pct = (passed / total) * 100.0
        print(f"  {field:20s}: {passed:2d}/{total:2d} ({pct:5.1f}%)")

    print(f"\n=== Mismatches ({len(mismatches)}) ===")
    if not mismatches:
        print("  None.")
    else:
        for line in mismatches:
            print(f"  - {line}")
    return 0 if not mismatches else 1


if __name__ == "__main__":
    raise SystemExit(main())

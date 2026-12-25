"""
DocuFlow AI — Standalone Ground Truth Evaluation Script
Usage: python eval_accuracy.py --gt ./data/ground_truth --pred ./data/predicted
"""
from __future__ import annotations
import argparse, json
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_FIELDS = ["vendor", "invoice_number", "date", "currency", "subtotal", "tax", "total"]
DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

def norm(value: Any) -> str:
    if value is None: return ""
    s = str(value).translate(DIGIT_TRANS).strip().lower()
    try: return f"{float(s.replace(',', '')):.2f}"
    except ValueError: return s

def evaluate_pairs(gt_dir: Path, pred_dir: Path, fields: List[str]) -> Dict[str, Any]:
    gt_files = sorted(gt_dir.glob("*.json"))
    if not gt_files: raise SystemExit(f"No Ground Truth JSON files found in {gt_dir}")
    total_docs, total_fields, ok_fields, null_fields, exact_docs, corr_docs, stp_docs = len(gt_files), 0, 0, 0, 0, 0, 0
    for gp in gt_files:
        pp = pred_dir / gp.name
        if not pp.exists(): continue
        gt, pr = json.loads(gp.read_text("utf-8")), json.loads(pp.read_text("utf-8"))
        payload, audit = pr.get("payload", pr), pr.get("audit_log", [])
        is_exact = True
        for f in fields:
            total_fields += 1
            pv = payload.get(f)
            if pv is None or str(pv).strip() == "": null_fields += 1
            if norm(pv) == norm(gt.get(f)): ok_fields += 1
            else: is_exact = False
        if is_exact: exact_docs += 1
        if audit: corr_docs += 1
        if is_exact and pr.get("validation_status") == "VALID" and not audit: stp_docs += 1
    return {
        "documents_evaluated": total_docs,
        "field_accuracy_pct": round((ok_fields / max(1, total_fields)) * 100, 2),
        "exact_match_pct": round((exact_docs / max(1, total_docs)) * 100, 2),
        "missing_null_rate_pct": round((null_fields / max(1, total_fields)) * 100, 2),
        "human_correction_rate_pct": round((corr_docs / max(1, total_docs)) * 100, 2),
        "stp_pct": round((stp_docs / max(1, total_docs)) * 100, 2),
    }

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gt", type=Path, required=True)
    ap.add_argument("--pred", type=Path, required=True)
    ap.add_argument("--fields", nargs="+", default=DEFAULT_FIELDS)
    args = ap.parse_args()
    print(json.dumps(evaluate_pairs(args.gt, args.pred, args.fields), indent=2, ensure_ascii=False))

if __name__ == "__main__":
    main()

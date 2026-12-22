"""Quét lại `work/` để bổ sung (backfill) lịch sử bài đã duyệt và phản hồi nghi hủy vào bộ nhớ tự học."""
from __future__ import annotations

import copy
from datetime import datetime
from pathlib import Path

from .. import STYLES
from ..eval_opt.features import length_bucket, truncate_on_sentence_boundary
from ..state import STATUS_APPROVED, STATUS_EXPORTED, read_json
from ..textutil import count_words, nfc
from .retrieval import _build_representative_snippet, _full_text_from_units, extract_document_features
from .store import (
    MAX_APPROVED_HISTORY,
    MAX_LABEL_CORRECTIONS,
    MAX_STYLE_EXAMPLES_PER_STYLE,
    MAX_SUSPICIOUS_HISTORY,
    _MEMORY_LOCK,
    _load_memory_cached_unlocked,
    _load_memory_snapshot_unlocked,
    _prune_approved_history,
    _save_memory_unlocked,
    get_memory_summary,
    recompute_suspicious_rule_stats,
)


def backfill_memory_from_workspace(work_dir: Path) -> dict:
    """Quét các thư mục `work/<stem>/` hiện có để nạp bài đã duyệt & quyết định nghi hủy vào kho tìm kiếm."""
    from ..checks.suspicious import evaluate_suspicious_rules

    work_path = Path(work_dir)
    if not work_path.exists():
        return {"imported_approved": 0, "imported_suspicious": 0, "summary": get_memory_summary(work_dir)}

    imported_app = 0
    imported_susp = 0
    now_str = datetime.now().isoformat(timespec="seconds")

    with _MEMORY_LOCK:
        mem = copy.deepcopy(_load_memory_cached_unlocked(work_dir))
        existing_app_stems = {str(h.get("stem") or "") for h in mem["approved_history"]}
        existing_corr_stems = {str(c.get("stem") or "") for c in mem["label_corrections"]}
        existing_susp_stems = {str(h.get("stem") or "") for h in mem["suspicious_history"]}

        for sub in sorted(work_path.iterdir()):
            if not sub.is_dir():
                continue
            st_path = sub / "state.json"
            u_path = sub / "units.json"
            if not st_path.exists() or not u_path.exists():
                continue
            st = read_json(st_path)
            units = read_json(u_path)
            if not isinstance(st, dict) or not isinstance(units, dict):
                continue
            stem = str(st.get("stem") or sub.name).replace(".docx", "").strip()
            if not stem:
                continue

            status = str(st.get("status") or "")
            if status in ("da_duyet", "da_xuat") and stem not in existing_app_stems:
                lb = st.get("label") or {}
                final_style = nfc(str(lb.get("value") or "")).strip()
                final_ext = nfc(str((st.get("extract") or {}).get("text") or "")).strip()
                final_abs = nfc(str((st.get("abstract") or {}).get("text") or "")).strip()
                if final_style in STYLES and final_ext and final_abs:
                    ai_label = nfc(str(lb.get("model_label") or lb.get("ai_value") or final_style)).strip()
                    ai_conf = str(lb.get("ai_confidence") or lb.get("confidence") or "").strip()
                    label_corrected = bool(ai_label and ai_label != final_style)
                    total_w = int((units.get("budget") or {}).get("total_words") or 0)
                    n_ext = count_words(final_ext)
                    n_abs = count_words(final_abs)
                    compress = round(n_ext / total_w, 3) if total_w else 0.3
                    ratio_bt = round(n_abs / n_ext, 3) if n_ext else 0.6
                    snippet = truncate_on_sentence_boundary(_build_representative_snippet(units, max_chars=700), 600)
                    full_snip = truncate_on_sentence_boundary(_full_text_from_units(units, max_chars=1500), 1200)
                    ext_clean = truncate_on_sentence_boundary(final_ext, 1400)
                    abs_clean = truncate_on_sentence_boundary(final_abs, 1600)
                    has_q = bool(str(units.get("query") or "").strip())

                    mem["approved_history"].append({
                        "stem": stem,
                        "n_docs": len(units.get("docs") or []),
                        "has_query": has_q,
                        "total_words": total_w,
                        "length_bucket": length_bucket(total_w) if total_w > 0 else "",
                        "extract_words": n_ext,
                        "abstract_words": n_abs,
                        "ai_guessed": ai_label or final_style,
                        "ai_confidence": ai_conf,
                        "human_approved": final_style,
                        "label_corrected": label_corrected,
                        "snippet": full_snip,
                        "features": extract_document_features(units),
                        "compress": compress,
                        "ratio_bt": ratio_bt,
                        "extract_sample": ext_clean,
                        "abstract_sample": abs_clean,
                        "abstract_edited": False,
                        "edits_note": "",
                        "learned_at": st.get("updated_at") or now_str,
                    })
                    existing_app_stems.add(stem)
                    imported_app += 1

                    if (label_corrected or ai_conf in ("thap", "trung_binh")) and stem not in existing_corr_stems:
                        mem["label_corrections"].append({
                            "stem": stem,
                            "ai_guessed": ai_label or "(không rõ)",
                            "ai_confidence": ai_conf,
                            "human_approved": final_style,
                            "label_corrected": label_corrected,
                            "snippet": snippet,
                            "learned_at": st.get("updated_at") or now_str,
                        })
                        existing_corr_stems.add(stem)

                    bucket = mem["style_examples"].setdefault(final_style, [])
                    if len(bucket) < MAX_STYLE_EXAMPLES_PER_STYLE and not any(x.get("stem") == stem for x in bucket):
                        bucket.append({
                            "stem": stem,
                            "style": final_style,
                            "n_docs": len(units.get("docs") or []),
                            "has_query": has_q,
                            "total_words": total_w,
                            "length_bucket": length_bucket(total_w) if total_w > 0 else "",
                            "extract_words": n_ext,
                            "abstract_words": n_abs,
                            "compress": compress,
                            "ratio_bt": ratio_bt,
                            "extract_sample": ext_clean,
                            "abstract_sample": abs_clean,
                            "edits_note": "",
                            "learned_at": st.get("updated_at") or now_str,
                        })

            susp_dec = str(st.get("suspicious_decision") or "").strip().lower()
            if susp_dec in ("invalid", "valid") and stem not in existing_susp_stems:
                rule_hits = [h["rule_id"] for h in evaluate_suspicious_rules(units)]
                source = "auto_flagged" if rule_hits else "manual"
                mem["suspicious_history"].append({
                    "stem": stem,
                    "decision": susp_dec,
                    "source": source,
                    "user_reason": nfc(str(st.get("suspicious_note") or "")).strip()[:240],
                    "triggered_rules": sorted(set(rule_hits)),
                    "features": extract_document_features(units),
                    "snippet": _full_text_from_units(units, max_chars=900),
                    "decided_at": st.get("suspicious_decided_at") or st.get("updated_at") or now_str,
                })
                existing_susp_stems.add(stem)
                imported_susp += 1

        if imported_app or imported_susp:
            mem["approved_history"] = _prune_approved_history(mem["approved_history"], MAX_APPROVED_HISTORY)
            mem["label_corrections"] = mem["label_corrections"][:MAX_LABEL_CORRECTIONS]
            mem["suspicious_history"] = mem["suspicious_history"][:MAX_SUSPICIOUS_HISTORY]
            mem["suspicious_rule_stats"] = recompute_suspicious_rule_stats(mem["suspicious_history"])
            mem["total_approved_learned"] = max(
                int(mem.get("total_approved_learned") or 0),
                len(mem["approved_history"]),
            )
            _save_memory_unlocked(work_dir, mem)

    return {
        "ok": True,
        "imported_approved": imported_app,
        "imported_suspicious": imported_susp,
        "summary": get_memory_summary(work_dir),
    }

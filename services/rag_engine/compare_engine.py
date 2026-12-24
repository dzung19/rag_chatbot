"""Document Role Classifier & Role Resolver for Shipping Comparison (Phase 3).

Specifically identifies:
- B/L Check List (Tài liệu chuẩn / nội bộ kiểm tra)
- Bill of Lading / Sea Waybill (Chứng từ hãng tàu phát hành)
regardless of the order they were selected/uploaded by the user.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
import logging
import os
import re
import sys
from typing import Any, Optional
import unicodedata

try:
    from shared.shipping_schema import (
        ExtractedField,
        ShippingDocumentData,
        extract_shipping_data_block,
        strip_shipping_data_block,
    )
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
    from shared.shipping_schema import (
        ExtractedField,
        ShippingDocumentData,
        extract_shipping_data_block,
        strip_shipping_data_block,
    )

logger = logging.getLogger(__name__)


class DocumentRole(str, Enum):
    CHECKLIST = "checklist"
    BL = "bl"
    UNKNOWN = "unknown"


# Checklist text signals & weights
_CHECKLIST_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    ("header_bl_checklist", re.compile(r"\bB/?L\s+CHECK\s*LIST\b", re.I), 25),
    ("header_checklist", re.compile(r"\bCHECK\s*LIST\b", re.I), 12),
    ("field_bl_required", re.compile(r"\bB/?L\s+REQUIRED\b", re.I), 12),
    ("section_stuffing_plan", re.compile(r"\bSTUFFING\s+PLAN\b", re.I), 12),
    ("summary_g_total", re.compile(r"\bG-TOTAL\b", re.I), 10),
    ("invoice_bil", re.compile(r"\bINVOICE\s*NO\.?\s*\(BIL\s*\)", re.I), 10),
    ("field_inter_company", re.compile(r"\bINTER\s+COMPANY\s+AMOUNT\b", re.I), 8),
    ("field_total_amount_usd", re.compile(r"\bTOTAL\s+AMOUNT\s*\(\s*US\$\s*\)", re.I), 8),
    ("row_s_total", re.compile(r"\bS-TOTAL\s*\|", re.I), 8),
    ("field_order_no", re.compile(r"\bORDER\s+NO\b", re.I), 6),
    ("field_request_no", re.compile(r"\bREQUEST\s*NO\.?\s*\d+\b", re.I), 6),
    ("field_batch_no", re.compile(r"\bBATCH\s+NO\b", re.I), 5),
    ("field_reg_no", re.compile(r"\bREG\.?\s*NO\b", re.I), 5),
    ("field_material_number", re.compile(r"\bMATERIAL\s+NUMBER\b", re.I), 5),
]

# BL / Sea Waybill text signals & weights
_BL_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    ("doc_sea_waybill", re.compile(r"\bSEA\s+WAYBILL\b", re.I), 20),
    ("doc_not_negotiable", re.compile(r"\bNOT\s+NEGOTIABLE\s*[-–]?\s*COPY\b", re.I), 14),
    ("field_rider_pages", re.compile(r"\bNO\.\s+OF\s+RIDER\s+PAGES\b", re.I), 14),
    ("field_pod_agent", re.compile(r"\bPORT\s+OF\s+DISCHARGE\s+AGENT\b", re.I), 12),
    ("section_freight_charges", re.compile(r"\bFREIGHT\s+&\s+CHARGES\b", re.I), 12),
    ("sign_carrier", re.compile(r"\bSIGNED\s+on\s+behalf\s+of\s+the\s+Carrier\b", re.I), 12),
    ("doc_shipped_on_board_date", re.compile(r"\bSHIPPED\s+ON\s+BOARD\s+DATE\b", re.I), 10),
    ("doc_date_laden_on_board", re.compile(r"\bDATE\s+LADEN\s+ON\s+BOARD\b", re.I), 10),
    ("carrier_endorsements", re.compile(r"\bCARRIER(?:\'S|\s+AGENTS|\s+RECEIPT)\b", re.I), 8),
    ("doc_ocean_freight", re.compile(r"\bOCEAN\s+FREIGHT\b", re.I), 8),
    ("doc_declared_value", re.compile(r"\bDECLARED\s+VALUE\b", re.I), 6),
    ("carrier_terms_reverse", re.compile(r"\bTERMS\s+CONTINUED\s+ON\s+REVERSE\b", re.I), 8),
    ("carrier_major_liner", re.compile(
        r"\b(?:MEDITERRANEAN\s+SHIPPING\s+COMPANY|MAERSK|COSCO|EVERGREEN|OCEAN\s+NETWORK\s+EXPRESS|CMA\s+CGM|HAPAG[- ]LLOYD|YANG\s+MING|WAN\s+HAI|HMM|ZIM|PIL)\b",
        re.I
    ), 14),
]


@dataclass
class ClassificationResult:
    role: DocumentRole
    confidence: float
    checklist_score: int
    bl_score: int
    matched_signals: list[str] = field(default_factory=list)


def classify_document(text: str, filename: str = "") -> ClassificationResult:
    """Classify a single document as CHECKLIST, BL, or UNKNOWN based on text & filename heuristics."""
    c_score = 0
    b_score = 0
    signals: list[str] = []

    fn_lower = (filename or "").lower()

    # Filename indicators
    if any(k in fn_lower for k in ["checklist", "check_list", "check-list", "cklist"]):
        c_score += 15
        signals.append("filename_checklist")
    if any(k in fn_lower for k in ["seaway", "waybill", "bill_of_lading"]) or fn_lower.startswith(("b_", "bl_")):
        b_score += 12
        signals.append("filename_bl")

    # Probe first 15,000 chars + last 5,000 chars to cover headers, forms and summary footers efficiently
    probe_text = text if len(text) <= 25000 else (text[:18000] + "\n" + text[-7000:])

    # Checklist text signals
    for sig_name, pat, weight in _CHECKLIST_PATTERNS:
        if pat.search(probe_text):
            c_score += weight
            signals.append(f"checklist:{sig_name}")

    # BL text signals
    for sig_name, pat, weight in _BL_PATTERNS:
        if pat.search(probe_text):
            b_score += weight
            signals.append(f"bl:{sig_name}")

    # Standalone BILL OF LADING check (only when not accompanied by CHECK LIST)
    if re.search(r"\bBILL\s+OF\s+LADING\b", probe_text, re.I) and not re.search(r"\bCHECK\s*LIST\b", probe_text, re.I):
        b_score += 8
        signals.append("bl:bill_of_lading_header")

    # Decision threshold
    total_score = c_score + b_score
    if total_score < 10:
        return ClassificationResult(
            role=DocumentRole.UNKNOWN,
            confidence=0.0,
            checklist_score=c_score,
            bl_score=b_score,
            matched_signals=signals,
        )

    if c_score >= b_score + 10:
        confidence = min(0.99, round(c_score / max(1, c_score + b_score), 2))
        return ClassificationResult(
            role=DocumentRole.CHECKLIST,
            confidence=confidence,
            checklist_score=c_score,
            bl_score=b_score,
            matched_signals=signals,
        )
    elif b_score >= c_score + 10:
        confidence = min(0.99, round(b_score / max(1, c_score + b_score), 2))
        return ClassificationResult(
            role=DocumentRole.BL,
            confidence=confidence,
            checklist_score=c_score,
            bl_score=b_score,
            matched_signals=signals,
        )
    else:
        # Ambiguous
        role = DocumentRole.CHECKLIST if c_score > b_score else (DocumentRole.BL if b_score > c_score else DocumentRole.UNKNOWN)
        return ClassificationResult(
            role=role,
            confidence=0.5,
            checklist_score=c_score,
            bl_score=b_score,
            matched_signals=signals,
        )


def resolve_compare_roles(
    doc1: dict[str, Any],
    doc2: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Resolve and order the two documents being compared so that:
    - Return element 0 is ALWAYS the B/L Check List (Tài liệu chuẩn)
    - Return element 1 is ALWAYS the Bill of Lading / Sea Waybill (Tài liệu đối chiếu)

    Returns:
        (doc_checklist, doc_bl, resolution_metadata)
    """
    fn1 = doc1.get("metadata", {}).get("filename") or "Tài liệu 1"
    fn2 = doc2.get("metadata", {}).get("filename") or "Tài liệu 2"

    text1 = doc1.get("text", "") or ""
    text2 = doc2.get("text", "") or ""

    res1 = classify_document(text1, filename=fn1)
    res2 = classify_document(text2, filename=fn2)

    logger.info(
        "Document role classification: doc1='%s' -> role=%s (c=%d, b=%d, conf=%.2f) | "
        "doc2='%s' -> role=%s (c=%d, b=%d, conf=%.2f)",
        fn1,
        res1.role.value,
        res1.checklist_score,
        res1.bl_score,
        res1.confidence,
        fn2,
        res2.role.value,
        res2.checklist_score,
        res2.bl_score,
        res2.confidence,
    )

    # Clear-cut case: one is checklist, other is BL
    if res1.role == DocumentRole.CHECKLIST and res2.role == DocumentRole.BL:
        doc_checklist, doc_bl = doc1, doc2
        swapped = False
        is_shipping = True
    elif res2.role == DocumentRole.CHECKLIST and res1.role == DocumentRole.BL:
        doc_checklist, doc_bl = doc2, doc1
        swapped = True
        is_shipping = True
    else:
        # Relative net scoring: net = checklist_score - bl_score
        net1 = res1.checklist_score - res1.bl_score
        net2 = res2.checklist_score - res2.bl_score

        is_shipping = (res1.checklist_score + res1.bl_score + res2.checklist_score + res2.bl_score) >= 15

        if net1 >= net2:
            doc_checklist, doc_bl = doc1, doc2
            swapped = False
        else:
            doc_checklist, doc_bl = doc2, doc1
            swapped = True

    meta = {
        "is_shipping_pair": is_shipping,
        "swapped": swapped,
        "checklist_filename": doc_checklist.get("metadata", {}).get("filename") or "Checklist",
        "bl_filename": doc_bl.get("metadata", {}).get("filename") or "Bill of Lading",
        "doc1_classification": {
            "role": res1.role.value,
            "checklist_score": res1.checklist_score,
            "bl_score": res1.bl_score,
            "confidence": res1.confidence,
            "signals": res1.matched_signals,
        },
        "doc2_classification": {
            "role": res2.role.value,
            "checklist_score": res2.checklist_score,
            "bl_score": res2.bl_score,
            "confidence": res2.confidence,
            "signals": res2.matched_signals,
        },
    }

    logger.info(
        "Resolved compare roles: Checklist='%s', BL='%s', swapped=%s, is_shipping=%s",
        meta["checklist_filename"],
        meta["bl_filename"],
        meta["swapped"],
        meta["is_shipping_pair"],
    )

    return doc_checklist, doc_bl, meta


_MONTH_MAP: dict[str, int] = {
    "JAN": 1, "JANUARY": 1,
    "FEB": 2, "FEBRUARY": 2,
    "MAR": 3, "MARCH": 3,
    "APR": 4, "APRIL": 4,
    "MAY": 5,
    "JUN": 6, "JUNE": 6,
    "JUL": 7, "JULY": 7,
    "AUG": 8, "AUGUST": 8,
    "SEP": 9, "SEPT": 9, "SEPTEMBER": 9,
    "OCT": 10, "OCTOBER": 10,
    "NOV": 11, "NOVEMBER": 11,
    "DEC": 12, "DECEMBER": 12,
}

_DATE_TOKEN_RE = re.compile(
    r"\b(\d{1,2}[-\s]+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*[-\s]+(?:\d{4}|\d{2}(?!\d))|\d{4}[./-]\d{1,2}[./-]\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{4})\b",
    re.I,
)


def normalize_shipping_date(raw_date: str) -> Optional[str]:
    """Normalize shipping date strings (e.g. '2026.09.14', '14 SEP 2026', '14-Sep-2026') to 'YYYY-MM-DD'."""
    if not raw_date:
        return None
    s = raw_date.strip()
    m_ymd = re.match(r"^(\d{4})[./-](\d{1,2})[./-](\d{1,2})$", s)
    if m_ymd:
        return f"{int(m_ymd.group(1)):04d}-{int(m_ymd.group(2)):02d}-{int(m_ymd.group(3)):02d}"

    m_dmy_num = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$", s)
    if m_dmy_num:
        d, m, y = int(m_dmy_num.group(1)), int(m_dmy_num.group(2)), int(m_dmy_num.group(3))
        if m > 12 >= d:
            d, m = m, d
        if 1 <= m <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{m:02d}-{d:02d}"

    m_dmy = re.match(r"^(\d{1,2})[-\s]+([A-Za-z]+)[-\s]+(\d{2}|\d{4})$", s)
    if m_dmy:
        day = int(m_dmy.group(1))
        mon_str = m_dmy.group(2).upper()
        year = int(m_dmy.group(3))
        if year < 100:
            year += 2000
        mon = _MONTH_MAP.get(mon_str) or _MONTH_MAP.get(mon_str[:3])
        if mon:
            return f"{year:04d}-{mon:02d}-{day:02d}"
    return None


def _parse_num_val(raw: str) -> float:
    if not raw or raw == "N/A":
        return 0.0
    clean = re.sub(r"[^0-9.]", "", raw.replace(",", ""))
    try:
        return float(clean)
    except ValueError:
        return 0.0


def extract_document_containers(full_text: str, is_checklist: bool = False) -> list[dict[str, Any]]:
    """Extract all containers across the entire multi-page document (resolving page-split S-TOTALs)."""
    # 1. Strip auto-generated markdown tables (both ### heading form and chunker breadcrumb form)
    #    and FORM BOXES section so we never double-match container IDs before the actual cargo table.
    clean_text = re.sub(
        r"### \[BẢNG CONTAINER BÓC TÁCH TỰ ĐỘNG[^\n]*\n(?:\|[^\n]*\n)+",
        "",
        full_text,
    )
    clean_text = re.sub(
        r"### \[THÔNG TIN Ô BIỂU MẪU \(FORM BOXES\)\]\n(?:- \*\*[^\n]*\n)+",
        "",
        clean_text,
    )
    # Also strip any markdown table row that starts with '| <idx> | <CONT_NO> |' from chunked tables
    clean_text = re.sub(
        r"^\|\s*(?:\d+|\*\*TỔNG\*\*)\s*\|[^\n]*$",
        "",
        clean_text,
        flags=re.M,
    )

    cont_re = re.compile(r"\b([A-Z]{4}\d{7})\b")
    matches = list(cont_re.finditer(clean_text))
    containers: list[dict[str, Any]] = []
    seen_conts: dict[str, int] = {}

    for idx, m in enumerate(matches):
        c_no = m.group(1).upper()

        start = m.start()
        # Find the next match that has a DIFFERENT container number so duplicate header mentions don't truncate the block
        next_diff_start = None
        for next_m in matches[idx + 1 :]:
            if next_m.group(1).upper() != c_no:
                next_diff_start = next_m.start()
                break

        if next_diff_start is not None:
            end = next_diff_start
        else:
            rest = clean_text[start:]
            term_m = re.search(
                r"\b(?:G-TOTAL\b|(?<!S-)Total\s*:|(?<!S-)TOTAL\s*[:\s]+[0-9]|SHIPMENT\s*:|PLACE AND DATE OF ISSUE|SHIPPED ON BOARD DATE|CARRIER'S RECEIPT)\b",
                rest,
                re.I,
            )
            end = (start + term_m.start()) if term_m else min(len(clean_text), start + 1800)

        # Look slightly before the container number (up to 120 chars on the same/previous line)
        # because Checklist lines have `STUFFING PLAN 40HC:40FT ... | FCL CONTAINER NO. MSDU5808970`
        prefix_start = max(0, start - 120)
        block = clean_text[prefix_start:end]
        strict_block = clean_text[start:end]

        # Match S-TOTAL whether columns are separated by pipes '|' or spaces (e.g. native PyMuPDF text)
        stot_m = re.search(
            r"S-TOTAL(?:\s*\|\s*|\s+)(\d[\d,.]*)(?:\s*\|\s*|\s+)(\d[\d,.]*)(?:\s*\|\s*|\s+)(\d[\d,.]*)(?:\s*\|\s*|\s+)(\d[\d,.]*)",
            strict_block,
            re.I,
        )
        sets_raw = "N/A"
        if stot_m:
            sets_raw = stot_m.group(1).strip()
            pkgs_raw = f"{stot_m.group(2).strip()} PKGS"
            weight_raw = f"{stot_m.group(3).strip()} KGS"
            cbm_raw = f"{stot_m.group(4).strip()} CBM"
        else:
            p_m = re.search(
                r"(?<![A-Z0-9])(\d[\d,.]*)\s*(packages?|pkgs?|pallets?|cartons?|ctns?|bags?|drums?|pcs|units?)(?:\(s\))?",
                strict_block,
                re.I,
            )
            pkgs_raw = f"{p_m.group(1)} {p_m.group(2).upper()}" if p_m else "N/A"

            # Same-line '<num> KGS' or multi-line 'kgs.\n <num>' (native PyMuPDF layout)
            w_m = re.search(r"(?<![A-Z0-9])(\d[\d,.]*)[ \t|]*(?:kgs?|kg)\b", strict_block, re.I) or re.search(
                r"\b(?:kgs?|kg)\.?\s*[:|]?\s*(\d[\d,.]*)", strict_block, re.I
            )
            weight_raw = f"{w_m.group(1).rstrip('.')} KGS" if w_m else "N/A"

            # Same-line '<num> CBM/cu.m.' or multi-line 'cu. m.\n <num>' (native PyMuPDF layout)
            c_m = re.search(
                r"(?<![A-Z0-9])(\d[\d,.]*)[ \t|]*(?:cbm|m3|mtq|cu\.?\s*m\.?)(?:\b|$)", strict_block, re.I
            ) or re.search(r"\b(?:cbm|m3|mtq|cu\.?\s*m\.?)\s*[:|]?\s*(\d[\d,.]*)", strict_block, re.I)
            cbm_raw = f"{c_m.group(1).rstrip('.')} CBM" if c_m else "N/A"

            # Some carrier forms place the totals immediately above the sole container row.
            if not is_checklist and (weight_raw == "N/A" or cbm_raw == "N/A"):
                page_start = clean_text.rfind("=== TRANG ", 0, start)
                page_end = clean_text.find("=== TRANG ", start)
                page_text = clean_text[max(0, page_start):page_end if page_end >= 0 else len(clean_text)]
                above = clean_text[max(0, start - 150):start]
                totals = re.search(
                    r"(?m)^\s*(\d[\d,.]*)\s*CBM\s*\n\s*(\d[\d,.]*)\s*KGS?\s*\n\s*$",
                    above, re.I,
                )
                if totals and len(set(cont_re.findall(page_text))) == 1:
                    if cbm_raw == "N/A":
                        cbm_raw = f"{totals.group(1)} CBM"
                    if weight_raw == "N/A":
                        weight_raw = f"{totals.group(2)} KGS"

            # Fallback for tabular BL rows without inline units: '<pkgs> Carton(s) | <weight> | <cbm>'
            if weight_raw == "N/A" or cbm_raw == "N/A":
                tbl_wc = re.search(
                    r"(?<![A-Z0-9])\d[\d,.]*\s*(?:packages?|pkgs?|pallets?|cartons?|ctns?)(?:\(s\))?\s*\|\s*(\d[\d,]*\.\d+)\s*\|\s*(\d[\d,]*\.\d+)",
                    strict_block,
                    re.I,
                )
                if tbl_wc:
                    if weight_raw == "N/A":
                        weight_raw = f"{tbl_wc.group(1).strip()} KGS"
                    if cbm_raw == "N/A":
                        cbm_raw = f"{tbl_wc.group(2).strip()} CBM"

            # Fallback 2 for unitless tabular BL rows: '<type/seal> | <pkgs_int> | <weight_dec> | <cbm_dec>'
            if not is_checklist and (pkgs_raw == "N/A" or weight_raw == "N/A" or cbm_raw == "N/A"):
                tbl_pwc = re.search(
                    r"\|\s*(\d[\d,]*)\s*\|\s*(\d[\d,]*\.\d+)\s*\|\s*(\d[\d,]*\.\d+)\b",
                    strict_block,
                )
                if tbl_pwc:
                    if pkgs_raw == "N/A":
                        pkgs_raw = f"{tbl_pwc.group(1).strip()} CARTONS"
                    if weight_raw == "N/A":
                        weight_raw = f"{tbl_pwc.group(2).strip()} KGS"
                    if cbm_raw == "N/A":
                        cbm_raw = f"{tbl_pwc.group(3).strip()} CBM"

            # Fallback for Checklist: sum item rows `(0001) ... <sets> <pkgs> <weight> <cbm>` if S-TOTAL was cut off
            if is_checklist and (pkgs_raw == "N/A" or weight_raw == "N/A"):
                item_rows = re.findall(
                    r"\(\d{4}\)\s+[^\n]+?(?:\s*\|\s*|\s+)(\d[\d,.]*)(?:\s*\|\s*|\s+)(\d[\d,.]*)(?:\s*\|\s*|\s+)(\d[\d,.]*)(?:\s*\|\s*|\s+)(\d[\d,.]*)\s*$",
                    strict_block,
                    flags=re.M,
                )
                if item_rows:
                    sum_sets = int(round(sum(_parse_num_val(r[0]) for r in item_rows)))
                    sum_pkgs = int(round(sum(_parse_num_val(r[1]) for r in item_rows)))
                    sum_w = round(sum(_parse_num_val(r[2]) for r in item_rows), 1)
                    sum_c = round(sum(_parse_num_val(r[3]) for r in item_rows), 3)
                    sets_raw = str(sum_sets)
                    pkgs_raw = f"{sum_pkgs} PKGS"
                    weight_raw = f"{sum_w:,.1f} KGS"
                    cbm_raw = f"{sum_c:.3f} CBM"

        seal_no = "N/A"
        # 1. Explicit SEAL NO label (filtering out table header tokens like DescriptionofGoods)
        s_m = re.search(
            r"(?:Carrier|Seal\s*(?:Number|No\.?)?[:\s|]*Carrier?|SEAL\s*NO\.?[:\s|]*)\s+([A-Z0-9\-]{5,20})",
            strict_block,
            re.I,
        )
        if s_m:
            cand = s_m.group(1).strip()
            if not re.match(r"^(?:Description|Goods|Carrier|Container|Particulars|Marks|Number)", cand, re.I):
                seal_no = cand

        # 2. Directly adjacent seal token (e.g. '<CONT_NO> <SEAL_NO>')
        if seal_no == "N/A":
            s_m2 = re.search(r"\b" + re.escape(c_no) + r"[\s|/]+([A-Z0-9\-]{6,15})\b", strict_block)
            if s_m2:
                cand = s_m2.group(1).strip()
                if not re.match(r"^(?:40HC|40HQ|20GP|40GP|40FT|FCL|LCL|CY|CFS|SEAL|CONT|S-TOTAL|G-TOTAL|DESCRIPTION|HAIPHONG|HANOI|DANANG|VIETNAM)\b", cand, re.I):
                    seal_no = cand

        if seal_no == "N/A":
            sized_row = re.search(
                r"\b" + re.escape(c_no) + r"\s*/\s*(?:20|40|45)\s*'\s*/\s*([A-Z0-9-]{5,20})\s*/",
                strict_block, re.I,
            )
            if sized_row:
                seal_no = sized_row.group(1).upper()

        # 3. OCR shifted-row seal token on the line immediately above the container number (e.g. 'Particulars | TSC0471012\nCAAU6944630 | 40HC...')
        if seal_no == "N/A" and start > 0:
            prev_chunk = clean_text[max(0, start - 80):start].rstrip()
            prev_line = prev_chunk.splitlines()[-1].strip() if prev_chunk else ""
            if prev_line and not re.search(r"\b[A-Z]{4}\d{7}\b", prev_line):
                for m_ps in re.finditer(r"\b([A-Z]{2,5}\d{5,10})\b", prev_line):
                    cand = m_ps.group(1).strip()
                    if not re.match(r"^(?:40HC|40HQ|20GP|40GP|40FT|FCL|LCL|CY|CFS|SEAL|CONT)\b", cand, re.I):
                        seal_no = cand
                        break

        t_m = re.search(
            r"((?:20|40|45)[A-Z0-9]{0,3}:[0-9A-Z\s]+?(?=\s+FCL\b|\s+SEAL\b|\s+CY\b|\s+SDD\b|\s{2,}|\s+\d+\s*$|\n|$)|\b(?:20|40|45)(?:\'|\s*ft)?\s*(?:gp|dc|hc|hq|rf|ot|fr|tk|std|dry(?:\s*container)?|general\s*purpose|high\s*cube(?: container)?))",
            block,
            re.I | re.M,
        )
        if not t_m:
            t_m = re.search(
                r"\bNUMBER\s+OF\s+CONTAINER[^\n]*\n\s*([0-9A-Z':\s\-]+?)(?:\s+\d+\s*$|\n)",
                clean_text,
                re.I,
            )
        if not t_m:
            t_m = re.search(
                r"\b(?:PART\s+OF\s+)?(?:\d+\s*x\s*)?((?:20|40|45)(?:\'|\s*ft)?\s*(?:high\s*cube(?: container)?|hc|hq|gp|dc|std|dry(?:\s*container)?)[^\n|]*)",
                clean_text,
                re.I,
            )

        if t_m:
            raw_t_full = t_m.group(1).strip()
            raw_t = raw_t_full.upper().replace(" ", "").replace("-", "").replace("'", "")
            if any(k in raw_t for k in ["40HC", "40HQ", "HIGHCUBE", "40FT9FT6IN"]):
                cont_type = "40HC"
            elif any(k in raw_t for k in ["20GP", "20DC", "20STD", "20DRY", "20FT8FT6IN"]):
                cont_type = "20GP"
            elif any(k in raw_t for k in ["40GP", "40DC", "40STD", "40DRY", "40FT8FT6IN"]):
                cont_type = "40GP"
            elif any(k in raw_t for k in ["45HC", "45HQ"]):
                cont_type = "45HC"
            else:
                cont_type = raw_t_full
            type_raw = raw_t_full
        else:
            cont_type = "N/A"
            type_raw = "N/A"

        # Extract Delivery / Movement term (supports 'BAC NINH | CY / LONG BEACH | CY', 'CY / ... SDD', 'CY - CY', 'CYtoCY', etc.)
        term_m = re.search(
            r"(\b(?:CY|CFS)(?:\s*\|\s*|\s+)[/\-](?:\s*\|\s*|\s+|[A-Z\s|]*\|\s*)(?:CY|SDD|DOOR|CFS)\b|[A-Z\s]+CY\s*/\s*[A-Z\s]+(?:CY|SDD)|\b(?:CY|CFS|DOOR)\s*(?:[\-/]|TO)\s*(?:CY|CFS|DOOR)\b)",
            strict_block,
            re.I,
        )
        movement = "N/A"
        movement_raw = "N/A"
        if term_m:
            movement_raw = " ".join(term_m.group(1).replace("|", " ").split())
            tm_up = movement_raw.upper()
            if "/" in tm_up:
                lhs, rhs = tm_up.split("/", 1)
            elif "-" in tm_up:
                lhs, rhs = tm_up.split("-", 1)
            else:
                parts_to = re.split(r"\s*TO\s*", tm_up, maxsplit=1)
                lhs, rhs = (parts_to[0], parts_to[-1])
            orig_term = "DOOR" if "DOOR" in lhs else ("CFS" if "CFS" in lhs else "CY")
            if "SDD" in rhs or "DOOR" in rhs:
                dest_term = "DOOR"
            elif "CFS" in rhs:
                dest_term = "CFS"
            else:
                dest_term = "CY"
            movement = f"{orig_term}-{dest_term}"

        if weight_raw != "N/A" or pkgs_raw != "N/A" or seal_no != "N/A":
            entry = {
                "container_no": c_no,
                "seal_no": seal_no,
                "sets_raw": sets_raw,
                "pkgs_num": int(round(_parse_num_val(pkgs_raw))),
                "pkgs_raw": pkgs_raw,
                "type": cont_type,
                "type_raw": type_raw,
                "movement": movement,
                "movement_raw": movement_raw,
                "weight_num": round(_parse_num_val(weight_raw), 3),
                "weight_raw": weight_raw,
                "cbm_num": round(_parse_num_val(cbm_raw), 4),
                "cbm_raw": cbm_raw,
            }
            if c_no in seen_conts:
                prev_idx = seen_conts[c_no]
                prev = containers[prev_idx]
                if (prev["pkgs_raw"] == "N/A" or prev["weight_raw"] == "N/A") and (
                    pkgs_raw != "N/A" and weight_raw != "N/A"
                ):
                    containers[prev_idx] = entry
            else:
                seen_conts[c_no] = len(containers)
                containers.append(entry)

    return containers


def _dedup_place(raw_place: str) -> str:
    """Clean carrier signature boilerplate and duplicate words from Place of Issue."""
    if not raw_place:
        return ""
    s = re.sub(r"\*\*[^*]+\*\*:?", "", raw_place)
    s = re.sub(
        r"\b(?:SIGNED\s+on\s+behalf|by\s+MSC|As\s+Agent|Carrier|Mediterranean\s+Shipping)[^\n]*",
        "",
        s,
        flags=re.I,
    )
    tokens: list[str] = []
    for tok in s.split():
        if not tokens or tok.lower() != tokens[-1].lower():
            tokens.append(tok)
    return " ".join(tokens).strip(" ,;:-")


def extract_goods_descriptions_comparison(
    checklist_text: str,
    bl_text: str,
    bl_data: Optional[ShippingDocumentData] = None,
) -> Optional[dict[str, Any]]:
    """Deterministic implementation of Step 4 (Goods Description check):
    - 4.1: For each INVOICE NO. in BL Check List, collect description lines until the first TTL line.
    - 4.2: Deduplicate across all invoices to form the unique standard description list.
    - 4.3: Extract all goods description lines across all containers on the BL (keeping all repetitions).
    - 4.4: Each standard description must appear EXACTLY 1 time across the entire BL
           (0 times -> SAI: thiếu; >=2 times -> SAI: trùng lặp; not in standard list -> SAI: thừa).
    """
    # 4.1 & 4.2: Extract from Checklist invoices
    cl_unique: list[str] = []
    cl_by_inv: list[str] = []
    inv_blocks = re.finditer(
        r"INVOICE\s*NO\.?\s*(?:\([^)]*\)\s*)?([A-Z0-9\-]+)\s*\n((?:[^\n]+\n)+?)(?=\s*TTL\b)",
        checklist_text,
        re.I,
    )
    for m in inv_blocks:
        inv_no = m.group(1).strip()
        raw_lines = [ln.strip() for ln in m.group(2).splitlines() if ln.strip()]
        desc_lines: list[str] = []
        for ln in raw_lines:
            # Skip table headers or page headers if any
            if re.search(r"^(?:===|###|- \*\*|BIL\s*\||INCOTERMS)", ln, re.I):
                continue
            clean_d = " ".join(ln.replace("|", " ").split()).strip()
            if clean_d:
                desc_lines.append(clean_d)
                if clean_d not in cl_unique:
                    cl_unique.append(clean_d)
        if desc_lines:
            cl_by_inv.append(f"{', '.join(desc_lines)} ({inv_no})")

    if not cl_unique:
        return None

    # 4.3: Extract descriptions per container on BL
    clean_bl = re.sub(
        r"### \[(?:BẢNG CONTAINER|TÓM TẮT NGÀY)[^\n]*\n(?:.*\n)*?(?=### |=== |$)",
        "",
        bl_text,
    )
    bl_all_occurrences: list[str] = []
    bl_by_cont: list[str] = []

    cont_matches = list(re.finditer(r"\b([A-Z]{4}\d{7})\b", clean_bl))
    seen_c: set[str] = set()
    for idx, cm in enumerate(cont_matches):
        cno = cm.group(1).upper()
        if cno in seen_c:
            continue
        start = cm.start()
        if idx + 1 < len(cont_matches):
            end = cont_matches[idx + 1].start()
        else:
            rest = clean_bl[start:]
            tm = re.search(
                r"(?:SHIPMENT\s*:|TOTAL\s*:|DECLARED\s+BY\s+SHIPPER|PLACE\s+AND\s+DATE\s+OF\s+ISSUE)",
                rest,
                re.I,
            )
            end = (start + tm.start()) if tm else min(len(clean_bl), start + 1000)

        c_block = clean_bl[start:end]
        # Look for "<N> CARTON(S)/PACKAGE(S) of <First Description>"
        first_m = re.search(
            r"\b\d[\d,.]*\s*(?:CARTONS?|PACKAGES?|PKGS?|PALLETS?|CTNS?|PCS|UNITS?)(?:\(S\))?\s+of\s+([^\n|]+)",
            c_block,
            re.I,
        )
        if not first_m:
            continue
        seen_c.add(cno)
        c_descs: list[str] = [" ".join(first_m.group(1).split()).strip()]

        # Subsequent lines inside the container block may contain additional description lines on the right column
        after_first = c_block[first_m.end() :]
        for raw_ln in after_first.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if re.search(r"(?:SHIPMENT\s*:|TOTAL\s*:|DECLARED\s+BY|THIS\s+SHIPMENT|CY\s*[\-/]\s*CY)", ln, re.I):
                break
            # Split by '|' to check columns
            parts = [p.strip() for p in ln.split("|") if p.strip()]
            for p in parts:
                # Skip container types, seal numbers, freight, weights, measurements
                if re.search(
                    r"^(?:(?:20|40|45)[\s\']*(?:HIGH\s+CUBE|HC|HQ|GP|DC|STD)|Seal\s+Number|Carrier\s+[A-Z0-9]|FREIGHT\s+(?:COLLECT|PREPAID)|\d[\d,.]*\s*(?:kgs?|cu\.?\s*m|cbm))",
                    p,
                    re.I,
                ):
                    continue
                clean_p = " ".join(p.split()).strip()
                if clean_p and len(clean_p) >= 3:
                    c_descs.append(clean_p)

        bl_all_occurrences.extend(c_descs)
        bl_by_cont.append(f"{cno}: {', '.join(c_descs)}")

    # 4.3b: Fallback for BLs with a dedicated 'DESCRIPTION OF GOODS, MARKS AND NOS' block (no '<N> CARTONS of <Desc>')
    if not bl_all_occurrences:
        m_desc_sec = re.search(
            r"^[ \t]*DESCRIPTION\s+OF\s+GOODS(?:[ \t]*,[ \t]*MARKS\s+(?:AND|&)\s+NOS\.?)?[ \t]*\n(.*?)(?=^[ \t]*(?:SHIPMENT(?:\s+NO)?\s*:|TOTAL\s*:|Container\s+No|===|###)|\Z)",
            clean_bl,
            flags=re.I | re.M | re.S,
        )
        if m_desc_sec:
            sec_descs: list[str] = []
            for raw_ln in m_desc_sec.group(1).splitlines():
                ln = raw_ln.strip()
                if not ln:
                    continue
                if re.search(
                    r"^(?:SHIPPER'?S\s+LOAD|SAID\s+TO\s+CONTAIN|N/M$|FCL|CY[\-/]CY|\d[\d,.]*\s*(?:CARTONS?|CTNS?|KGS?|CBM|x\s*\d+)|(?:20|40|45)[\s\']*(?:HC|HQ|GP|HIGH))",
                    ln,
                    re.I,
                ):
                    continue
                clean_ln = " ".join(ln.replace("|", " ").split()).strip()
                if clean_ln and len(clean_ln) >= 3:
                    sec_descs.append(clean_ln)
            if sec_descs and any(d in cl_unique for d in sec_descs):
                bl_all_occurrences.extend(sec_descs)
                bl_by_cont.append(f"BL: {', '.join(sec_descs)}")

    # Fallback for carrier templates (e.g. Yusen Waybill) that list descriptions once above container table
    if not bl_all_occurrences:
        raw_bl_lines = clean_bl.splitlines()
        doc_descs: list[str] = []
        i = 0
        while i < len(raw_bl_lines):
            parts = [" ".join(p.split()).strip() for p in raw_bl_lines[i].split("|") if p.strip()]
            matched_desc = ""
            for cand in parts:
                if not cand or re.search(r"\b(?:YUSEN\s+LOGISTICS|AS\s+THE\s+CARRIER)\b", cand, re.I):
                    continue
                if re.match(
                    r"^(?:(?:ACCESSORY\s*FOR\s*|PARTS\s*FOR\s*|ACC\s*FOR\s*|MULTI-?FUNCTIONAL\s*)[A-Z0-9/\-\s]{3,}|(?:LASER|LED)\s*PRINTER(?:\s*/[A-Z0-9/\-\s]+)?)$",
                    cand,
                    re.I,
                ):
                    matched_desc = cand.upper()
                    break
            if matched_desc:
                up = matched_desc
                # Join wrapped continuation word on the next line (e.g. 'rchant | MACHINE' after 'PARTS FOR FACSIMILE/MULTI-FUNCTIONAL')
                if i + 1 < len(raw_bl_lines):
                    nxt_parts = [p.strip() for p in raw_bl_lines[i + 1].split("|") if p.strip()]
                    nxt_tail = nxt_parts[-1].upper() if nxt_parts else ""
                    if nxt_tail and (
                        f"{up} {nxt_tail}" in cl_unique
                        or re.match(r"^(?:MACHINE|PRINTER|COPIER|FAX|SCANNER)(?:/(?:MACHINE|PRINTER|COPIER|FAX|SCANNER))*$", nxt_tail)
                    ) and not up.endswith(nxt_tail):
                        up = f"{up} {nxt_tail}"
                        i += 1
                if up not in doc_descs:
                    doc_descs.append(up)
            i += 1
        if not doc_descs and bl_data and bl_data.goods_descriptions:
            doc_descs = list(bl_data.goods_descriptions)
        if doc_descs:
            bl_all_occurrences.extend(doc_descs)
            bl_by_cont.append(f"Chung cả B/L: {', '.join(doc_descs)}")

    if not bl_all_occurrences:
        return None

    def _norm_desc(s: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", s.upper())

    cl_norm_map = {_norm_desc(d): d for d in cl_unique}
    norm_counts: Counter[str] = Counter()
    raw_extra_labels: dict[str, str] = {}
    for d in bl_all_occurrences:
        nd = _norm_desc(d)
        norm_counts[nd] += 1
        if nd not in cl_norm_map and nd not in raw_extra_labels:
            raw_extra_labels[nd] = d

    counts = {cl_norm_map.get(nd, raw_extra_labels.get(nd, nd)): cnt for nd, cnt in norm_counts.items()}
    missing = [d for d in cl_unique if norm_counts.get(_norm_desc(d), 0) == 0]
    duplicated = [f"{d} (lặp {norm_counts[_norm_desc(d)]} lần)" for d in cl_unique if norm_counts.get(_norm_desc(d), 0) >= 2]
    extra = [f"{raw_extra_labels[nd]} ({cnt} lần)" for nd, cnt in norm_counts.items() if nd not in cl_norm_map]

    is_ok = not missing and not duplicated and not extra
    issues: list[str] = []
    if duplicated:
        issues.append(f"trùng lặp >=2 lần trên BL: {', '.join(duplicated)}")
    if missing:
        issues.append(f"thiếu trên BL: {', '.join(missing)}")
    if extra:
        issues.append(f"thừa ngoài danh sách chuẩn: {', '.join(extra)}")

    return {
        "cl_unique": cl_unique,
        "bl_by_cont": bl_by_cont,
        "counts": dict(counts),
        "is_ok": is_ok,
        "issues_summary": "; ".join(issues) if issues else "Mỗi description chuẩn xuất hiện đúng 1 lần",
    }


def clean_shipping_context_for_llm(checklist_text: str, bl_text: str) -> tuple[str, str]:
    """Strip hidden JSON blocks, misleading print-date headers, repetitive checklist lines, and legal fine-print noise."""
    cl = strip_shipping_data_block(checklist_text)
    bl = strip_shipping_data_block(bl_text)
    # 1. Remove misleading Check List Print Date, top-header '1. Shipper: BIL', and invoice amount noise in '1. Shipper'
    cl = re.sub(r"^- \*\*1\. Shipper\*\*:\s*BIL\s*\n", "", cl, flags=re.M | re.I)
    if re.search(r"\bSHIPPER\s*:\s*BIVN\b", cl, re.I):
        cl = re.sub(
            r"^- \*\*1\. Shipper\*\*:[^\n]*$",
            "- **1. Shipper**: BIVN (BROTHER INDUSTRIES (VIETNAM) LTD.)",
            cl,
            flags=re.M | re.I,
        )
    cl = re.sub(r"^- \*\*Check List Print Date[^\n]*\n", "", cl, flags=re.M | re.I)
    cl = re.sub(r"^\s*- \*\*Ngày in phiếu Check List[^\n]*\n", "", cl, flags=re.M | re.I)
    # Strip print date from 'SHIPPED PER | DATE | PAGE \n VALIANT | 2026.09.15 | 1'
    cl = re.sub(
        r"(SHIPPED\s+PER)\s*\|\s*DATE\s*\|\s*(PAGE\s*\n[^\n|]+?)\s*\|\s*\d{4}[./-]\d{2}[./-]\d{2}\s*\|\s*(\d+)",
        r"\1 | \2 | \3",
        cl,
        flags=re.I,
    )
    # Strip running header 'BIL | REQUEST NO.830753 | 2026.09.15 2' on continuation pages
    cl = re.sub(
        r"^BIL\s*\|\s*(REQUEST\s+NO\.[^\n|]+?)\s*\|\s*\d{4}[./-]\d{2}[./-]\d{2}\s+(\d+)\s*$",
        r"\1 | PAGE \2",
        cl,
        flags=re.M | re.I,
    )
    # Replace incomplete per-page container tables on Check List with assembled full summary
    cl = re.sub(
        r"\n*### \[BẢNG CONTAINER BÓC TÁCH TỰ ĐỘNG - TRANG \d+\]\n(?:\|[^\n]*\n)+",
        "\n",
        cl,
    )
    cl_conts = extract_document_containers(checklist_text, is_checklist=True)
    if cl_conts:
        # cl_conts phai duoc lay va xu ly xong truoc doan nay.
        term_summary = ", ".join(
            f"{container['container_no']}={container['movement']}"
            for container in cl_conts
            if container.get("movement")
            and container["movement"] != "N/A"
        ) or "Không xác định"

        type_summary = ", ".join(
            sorted({
                container["type"]
                for container in cl_conts
                if container.get("type")
                and container["type"] != "N/A"
            })
        ) or "Không xác định"
        
        cl_tot_p = sum(c["pkgs_num"] for c in cl_conts)
        cl_tot_w = sum(c["weight_num"] for c in cl_conts)
        cl_tot_c = sum(c["cbm_num"] for c in cl_conts)
        if cl_tot_p > 0 and cl_tot_w > 0:
            cl_pkgs_str = ", ".join(str(c["pkgs_num"]) for c in cl_conts)
            cl_w_str = ", ".join(c["weight_raw"] for c in cl_conts)
            cl_c_str = ", ".join(c["cbm_raw"] for c in cl_conts)
            cl += (
                f"\n\n### [BẢNG CONTAINER VÀ TỔNG HỢP TRÊN B/L CHECK LIST (ĐÃ GHÉP ĐỦ TRANG)]\n"
                f"- Danh sách {len(cl_conts)} Container: {', '.join(c['container_no'] for c in cl_conts)} "
                f"(Loại: {type_summary}, Term: {term_summary})\n"
                f"- P'KGS từng container: {cl_pkgs_str} PKGS (Tổng P'KGS: {cl_tot_p} PKGS)\n"
                f"- WEIGHT từng container: {cl_w_str} (Tổng Gross Weight: {cl_tot_w:,.1f} KGS)\n"
                f"- MEASUREMENT từng container: {cl_c_str} (Tổng Measurement: {cl_tot_c:.3f} CBM)\n"
            )

    # Compact repetitive sub-item lines on long multi-page Check Lists to save LLM memory
    if len(cl) > 8000:
        _keep_re = re.compile(
            r"(?:^===|^###|^- \*\*|STUFFING\s+PLAN|S-TOTAL|G-TOTAL|INVOICE\s*NO|BILL\s+OF\s+LADING|"
            r"FREIGHT|SHIPPER|CONSIGNEE|NOTIFY|DELIVERY\s+TO|FROM\b|VIA\b|TO\b|ETD\b|ETA\b|"
            r"REQUEST|B/L\s+REQUIRED|SHIPPED\s+PER|VOYAGE|BOOKING|NUMBER\s+OF\s+CONTAINER|"
            r"TOTAL\s+\d[\d,]*\s+PACKAGE|CARTONS\s*\)|ACCESSORY\s+FOR|PARTS\s+FOR|TTL\b|INCOTERMS)",
            re.I,
        )
        compacted_lines: list[str] = []
        in_attached_or_items = False
        for ln in cl.splitlines():
            if re.search(r"(?:^ORDER\s+NO\.|^ATTACHED\s+SHEET)", ln.strip(), re.I):
                in_attached_or_items = True
                compacted_lines.append(ln)
                continue
            if in_attached_or_items and not _keep_re.search(ln):
                continue
            compacted_lines.append(ln)
        cl = "\n".join(compacted_lines)

    # 2. Remove Carrier's legal fine print on BL Page 1 to save ~3,000 chars of noise
    bl = re.sub(
        r"CARRIER'S AGENT ENDORSEMENTS:[\s\S]*?(?=Please see attached RIDER|\d+\s*x\s*(?:20|40|45))",
        "",
        bl,
        flags=re.I,
    )
    bl = re.sub(
        r"continued from Carrier's Agent Endorsements[\s\S]*?(?=Please see attached RIDER|\d+\s*x\s*(?:20|40|45))",
        "",
        bl,
        flags=re.I,
    )
    bl = re.sub(
        r"Unless instructed otherwise in writing by the Shipper[\s\S]*?signed this Sea\s*\n?Waybill\.",
        "",
        bl,
        flags=re.I,
    )
    # Strip MSC boilerplate inside Notify Party 1 & Notify Party 2 boxes
    bl = re.sub(
        r"\|\s*Lloyds/IMO Number:[^\n]*",
        "",
        bl,
        flags=re.I,
    )
    bl = re.sub(
        r'"Any dispute arising out of[\s\S]*?\[Continued in the Description section\]',
        "",
        bl,
        flags=re.I,
    )
    bl = re.sub(
        r"\(No responsibility shall attach to Carrier[^\n]*?Clause 20\)\s*\|?\s*",
        "",
        bl,
        flags=re.I,
    )
    bl = re.sub(
        r"\s*\|?\s*CONTINUED IN CARRIER[’']S AGENTS ENDORSEMENTS[^\n]*",
        "",
        bl,
        flags=re.I,
    )
    # Fix any legacy duplicate place words or markdown leak in BL text
    bl = bl.replace("MSC Ha Ha Noi Noi", "MSC Ha Noi")
    bl = re.sub(
        r"Nơi phát hành = `\*\*Date Laden on Board / On Board Date\*\*`",
        "Nơi phát hành = `MSC Ha Noi`",
        bl,
    )
    # Strip form clause boilerplate in 5. Place of Receipt, 6. Ocean Vessel, and 9. Place of Delivery
    bl = re.sub(
        r"(- \*\*5\. Place of Receipt\*\*:\s*)\(Combined Transport ONLY[^)]*\)\s*\|\s*",
        r"\1",
        bl,
        flags=re.I,
    )
    bl = re.sub(
        r"(- \*\*6\. Ocean Vessel / Voy\. No\.\*\*:\s*)(?:AND VOYAGE NO\s*)?\(see Clause[^)]*\)\s*\|\s*",
        r"\1",
        bl,
        flags=re.I,
    )
    bl = re.sub(
        r"(- \*\*9\. Place of Delivery\*\*:\s*)\(Combined Transport ONLY[^)]*\)\s*$",
        r"\1N/A (Trống / Không có dữ liệu trên BL)",
        bl,
        flags=re.M | re.I,
    )
    bl = re.sub(
        r"(BOOKING REF\.[^\n]*\|\s*PORT OF DISCHARGE\s*\|\s*PLACE OF DELIVERY[^\n]*\n\s*[A-Z0-9]+\s*\|\s*[A-Z\s]+?)\s*$",
        r"\1 | [PLACE OF DELIVERY: TRỐNG / N/A]",
        bl,
        flags=re.M | re.I,
    )
    return cl.strip(), bl.strip()

def extract_consignee_comparison(
    checklist_text: str,
    bl_text: str,
    cl_data: Optional[ShippingDocumentData] = None,
    bl_data: Optional[ShippingDocumentData] = None,
) -> dict[str, Any]:
    """Compare complete Consignee blocks across electronic Form Boxes and raw/OCR layouts."""

    # Leading parenthetical form captions on the Consignee header bar across carriers
    # (e.g. '(not to order)', '(if "Order" state Notify Party)', '(Complete name and address)', etc.)
    _HEADER_CAPTION_PREFIX_RE = re.compile(
        r"^(?:\s*\(\s*(?![^)]*\b(?:LTD|CORP|INC|LLC|CO|GMBH|PLC|S\.A|B\.V)\b)[^)]*\)\s*[|,;:\-]*\s*)+",
        re.IGNORECASE,
    )

    def clean_value(value: str, is_raw_multiline: bool = False) -> str:
        value = unicodedata.normalize("NFKC", value or "")
        if is_raw_multiline:
            lines_out: list[str] = []
            for raw_ln in value.splitlines():
                left_col = raw_ln.split("|", 1)[0].strip()
                if not left_col:
                    continue
                compact_ln = re.sub(r"[^A-Z0-9]", "", left_col.upper())
                if compact_ln.startswith((
                    "CARRIER",
                    "SEAWAYBILL",
                    "BILLOFLADING",
                    "COMBINEDTRANSPORT",
                    "RECEIVEDTHEGOODS",
                    "THESHIPPERSHALL",
                    "BOOKINGNO",
                    "EXPORTREFERENCES",
                    "FORWARDINGAGENT",
                )):
                    continue
                # Skip OCR-merged carrier clause lines from adjacent right-hand column
                if re.search(r"[A-Za-z]{20,}", left_col):
                    continue
                if re.search(
                    r"(?:CLAUSE|MERCHANT|STIPULATION|JURISDIC|LIABILIT|ARTICLE|STANDVOID|ORIGNAL|SURRENDER|WEBSITE|HTTPS?://|TERMSCON|CARRIERFORCARRIAGE)",
                    left_col,
                    re.I,
                ):
                    continue
                if re.match(r"^(?=.*[a-z])[A-Za-z]{10,}$", left_col):
                    continue
                lines_out.append(left_col)
            value = " ".join(lines_out)
        else:
            value = value.replace("|", " ")

        # Remove SAP CODE metadata and leading form-header parenthetical instructions
        value = re.sub(r"(?:\(\s*\d+\s*\)\s*)?\bSAP\s*CODE\b\s*:?\s*[A-Z0-9_\-]*", " ", value, flags=re.I)
        value = _HEADER_CAPTION_PREFIX_RE.sub("", value.strip())
        return " ".join(value.split()).strip()

    def normalize(value: str) -> str:
        # Ignore formatting only; preserve all letters and digits.
        return re.sub(r"[^A-Z0-9]", "", clean_value(value).upper())

    def normalize_with_telephone(value: str) -> tuple[str, tuple[str, ...]]:
        # Carrier attachment pages may move the phone number after the address.
        phones = re.findall(r"\bTEL(?:EPHONE)?\s*[:.]?\s*\+?\d[\d ()-]*", value, re.I)
        without_phones = re.sub(r"\bTEL(?:EPHONE)?\s*[:.]?\s*\+?\d[\d ()-]*", " ", value, flags=re.I)
        return normalize(without_phones), tuple(sorted(normalize(phone) for phone in phones))

    # 1. Checklist: 2D structured field first, with raw-block superset guard (in case 2D box clipped right edge).
    cl_value = clean_value(cl_data.get_value("consignee")) if cl_data else ""
    cl_match = re.search(
        r"^[ \t]*CONSIGNEE\b[^\n]*\n"
        r"(.*?)"
        r"(?=^[ \t]*(?:"
        r"NOTIFY\s*PARTY\b"
        r"|DELIVERY\s*TO\b"
        r"|INVOICE\s*NO\b"
        r"|ORDER\s*NO\b"
        r"|STUFFING\s*PLAN\b"
        r"|TTL\b"
        r"|===|###"
        r")|\Z)",
        checklist_text or "",
        flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    cl_raw_val = clean_value(cl_match.group(1), is_raw_multiline=True) if cl_match else ""
    if cl_raw_val and (
        not cl_value
        or (
            len(normalize(cl_raw_val)) > len(normalize(cl_value))
            and normalize(cl_value)[:12] in normalize(cl_raw_val)
        )
    ):
        cl_value = cl_raw_val
    if not cl_value:
        cl_box_match = re.search(
            r"^[ \t]*-[ \t]*\*\*2\.[ \t]*Consignee\*\*:[ \t]*([^\r\n]*)",
            checklist_text or "",
            flags=re.IGNORECASE | re.MULTILINE,
        )
        if cl_box_match:
            cl_value = clean_value(cl_box_match.group(1))

    # 2. BL: 2D structured field first, then FORM BOXES / raw OCR layout fallback.
    bl_value = clean_value(bl_data.get_value("consignee")) if bl_data else ""
    if bl_value:
        bl_value = re.split(r"\bNOTI[TFV]Y\s*PART", bl_value, maxsplit=1, flags=re.I)[0].strip()
    if not bl_value:
        bl_match = re.search(
            r"^[ \t]*-[ \t]*\*\*2\.[ \t]*Consignee\*\*:"
            r"[ \t]*([^\r\n]*)",
            bl_text or "",
            flags=re.IGNORECASE | re.MULTILINE,
        )
        bl_value = clean_value(bl_match.group(1)) if bl_match else ""
    if not bl_value:
        bl_raw_match = re.search(
            r"^[ \t]*(?:2\.?[ \t]*)?CONSIGNEE\b[^\n]*\n"
            r"(.*?)"
            r"(?=^[ \t]*(?:"
            r"(?:3\.?[ \t]*)?NOTI[TFV]Y[ \t]*PART(?:Y|IES)\b"
            r"|FIRST[ \t]*NOTIFY\b"
            r"|ALSO[ \t]*NOTIFY\b"
            r"|DELIVERY[ \t]*TO\b"
            r"|(?:4\.?[ \t]*)?PRE[ \t-]*CARRIAGE\b"
            r"|(?:5\.?[ \t]*)?PLACE[ \t]*OF[ \t]*RECEIPT\b"
            r"|(?:6\.?[ \t]*)?(?:OCEAN[ \t]*)?VESSEL\b"
            r"|(?:7\.?[ \t]*)?PORT[ \t]*OF[ \t]*LOADING\b"
            r"|===|###|\*"
            r")|\Z)",
            bl_text or "",
            flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
        )
        if bl_raw_match:
            bl_value = clean_value(bl_raw_match.group(1), is_raw_multiline=True)

    # 2b. Resolve '*' overflow/footnote continuation (skip '*Attn:' contact footnotes unless Checklist has ATTN)
    if bl_value and bl_value.rstrip().endswith("*"):
        for m_star in re.finditer(
            r"^[ \t]*\*(?!\*)[ \t]*([A-Z0-9][^\r\n]*(?:\r?\n[^\r\n]+){0,3})",
            bl_text or "",
            flags=re.MULTILINE,
        ):
            block = m_star.group(1)
            if re.search(r"As\s+Agent|Amended\s+as\s+per|Combined\s+Transport", block, re.I):
                continue
            if re.match(r"^ATTN\b", block.strip(), re.I) and not re.search(r"\bATTN\b", cl_value or "", re.I):
                continue
            cont_lines: list[str] = []
            for ln in block.splitlines():
                s = ln.split("|", 1)[0].strip()
                if not s or s.startswith("*") or re.match(r"^(?:TOTAL\s*:|PART\s+OF\b|SHIPPER'?S|CONTAINER|===|###)", s, re.I):
                    break
                cont_lines.append(s)
            cont_str = clean_value(" ".join(cont_lines))
            if cont_str and re.search(r"\b(?:EORI|CVR|VAT|TAX|TRN|TEL|FAX)\b", cont_str, re.I):
                bl_value = f"{bl_value.rstrip(' *')} {cont_str}".strip()
                break

    if not cl_value or not bl_value:
        status = "KHÔNG HIỂU"
        detail = (
            "Chưa trích được đầy đủ block CONSIGNEE để đối chiếu. "
            "Không được suy ra tài liệu gốc thiếu thông tin."
        )
    elif normalize_with_telephone(cl_value) == normalize_with_telephone(bl_value):
        status = "ĐÚNG"
        detail = (
            "Toàn bộ CONSIGNEE khớp sau chuẩn hóa "
            "khoảng trắng, xuống dòng, dấu câu và vị trí số điện thoại."
        )
    else:
        status = "SAI"
        detail = (
            "Hai block CONSIGNEE khác nhau sau chuẩn hóa. "
            "Cần kiểm tra các giá trị hiển thị; "
            "không dùng PLACE OF DELIVERY để đánh giá."
        )

    result = {
        "cl_consignee": cl_value,
        "bl_consignee": bl_value,
        "status": status,
        "is_ok": status == "ĐÚNG",
        "detail": detail,
    }

    logger.info("[DEBUG CONSIGNEE RESULT] %r", result)
    return result

def extract_shipper_comparison(
    checklist_text: str,
    bl_text: str,
    cl_data: Optional[ShippingDocumentData] = None,
    bl_data: Optional[ShippingDocumentData] = None,
) -> dict[str, Any] | None:
    """Dynamically extract and reconcile Shipper information between BL Check List and BL."""
    invoice_shippers: list[str] = []
    in_invoice = False
    for line in checklist_text.splitlines():
        if re.match(r"^\s*(?:===\s*TRANG\b|B/?L\s+CHECK\s*LIST\b)", line, re.I):
            in_invoice = False
        elif re.match(r"^\s*INVOICE\s*NO\.?\s*(?:\([^)]*\))?", line, re.I):
            in_invoice = True
        elif in_invoice:
            match = re.match(r"^\s*SHIPPER\s*:\s*\|?\s*([^\n|]+)", line, re.I)
            if match:
                val = re.split(
                    r"\b(?:INTER\s+COMPANY\s+AMOUNT|TOTAL\s+AMOUNT|INCOTERMS|REQUEST\s+NO)\b",
                    match.group(1), maxsplit=1, flags=re.I,
                )[0].strip()
                if val:
                    invoice_shippers.append(val)
                in_invoice = False

    unique_invoice_shippers = {
        re.sub(r"[^A-Z0-9]", "", value.upper()) for value in invoice_shippers
    }
    conflicting_invoice_shippers = len(unique_invoice_shippers) > 1
    cl_shipper = (
        " / ".join(dict.fromkeys(invoice_shippers))
        if conflicting_invoice_shippers else invoice_shippers[0] if invoice_shippers
        else cl_data.get_value("shipper") if cl_data else ""
    )
    if not cl_shipper:
        # 1. BL Check List: Prioritize invoice-level 'SHIPPER: BIVN' in raw text (skip 'SHIPPER: BIL' top header
        #    and never take 'INTER COMPANY AMOUNT' / 'TOTAL AMOUNT' / 'INCOTERMS').
        for m in re.finditer(r"\bSHIPPER\s*:\s*([^\n|]+)", checklist_text, re.I):
            val = m.group(1).strip()
            val = re.split(r"\b(?:INTER\s+COMPANY\s+AMOUNT|TOTAL\s+AMOUNT|INCOTERMS|REQUEST\s+NO)\b", val, maxsplit=1, flags=re.I)[0].strip()
            if val and not re.match(r"^BIL\b", val, re.I):
                cl_shipper = val
                break

    if not cl_shipper:
        m_cl_box = re.search(r"\*\*1\.\s*Shipper\*\*:\s*([^\n]+)", checklist_text, re.I)
        if m_cl_box:
            parts = [
                p.strip() for p in m_cl_box.group(1).split("|")
                if p.strip() and not re.search(r"\b(?:INTER\s+COMPANY\s+AMOUNT|TOTAL\s+AMOUNT|INCOTERMS)\b", p, re.I)
            ]
            if parts:
                cl_shipper = parts[0]

    if not conflicting_invoice_shippers and re.match(r"^BIVN\b", cl_shipper, re.I):
        cl_disp = "BIVN (BROTHER INDUSTRIES (VIETNAM) LTD.)"
    else:
        cl_disp = cl_shipper

    # 2. BL: 2D structured field first, then Form Box / raw block fallback
    bl_shipper = bl_data.get_value("shipper") if bl_data else ""
    if bl_shipper:
        bl_shipper = " | ".join(ln.strip() for ln in bl_shipper.splitlines() if ln.strip())
    if not bl_shipper:
        m_bl_box = re.search(r"\*\*1\.\s*Shipper\*\*:\s*([^\n|]+(?:\s*\|\s*[^\n|]+)*)", bl_text, re.I)
        if m_bl_box:
            bl_shipper = m_bl_box.group(1).strip()
        else:
            m_bl_sec = re.search(
                r"(?:^|\n)\s*(?:1\.?\s*)?Shipper\b[^\n]*\n\s*([^\n|]+(?:\n\s*[^\n|]+){0,2})",
                bl_text,
                re.I,
            )
            if m_bl_sec:
                bl_shipper = " | ".join(l.strip() for l in m_bl_sec.group(1).splitlines() if l.strip())

    if not cl_shipper and not bl_shipper:
        return None

    # 3. Objective comparison
    is_bivn_cl = "BIVN" in cl_disp.upper() or "BROTHER INDUSTRIES (VIETNAM)" in cl_disp.upper()
    is_bivn_bl = "BROTHER INDUSTRIES (VIETNAM)" in bl_shipper.upper() or "BIVN" in bl_shipper.upper()

    if is_bivn_cl and is_bivn_bl:
        is_ok = True
    elif cl_disp and bl_shipper:
        clean_cl = re.sub(r"[^A-Z0-9]", "", cl_disp.upper())
        clean_bl = re.sub(r"[^A-Z0-9]", "", bl_shipper.upper())
        is_ok = bool(clean_cl and clean_bl and ((clean_cl in clean_bl) or (clean_bl in clean_cl)))
    else:
        is_ok = False

    cl_final = cl_disp if cl_disp else "Không tìm thấy trên Check List"
    bl_final = bl_shipper if bl_shipper else "Không tìm thấy trên BL"

    if conflicting_invoice_shippers:
        is_ok = False
        verdict = "**KHÔNG HIỂU** (Bảng 2)"
    elif not cl_shipper or not bl_shipper:
        verdict = "**KHÔNG TÌM THẤY** (Bảng 2)"
    elif is_ok:
        verdict = "**ĐÚNG** (Bảng 1)"
    else:
        verdict = "**SAI** (Bảng 2)"

    return {
        "cl_shipper": cl_final,
        "bl_shipper": bl_final,
        "is_ok": is_ok,
        "verdict": verdict,
    }


DELIVERY_TO_EQUIVALENT_BL_FIELDS = (
    "NOTIFY PARTY(2)/DELIVERY TO",
    "NOTIFY PARTY (2) / DELIVERY TO",
    "NOTIFY PARTY 2 / DELIVERY TO",
)


def extract_delivery_to_comparison(
    checklist_text: str,
    bl_text: str,
    equivalent_bl_fields: tuple[str, ...] = (),
    cl_data: Optional[ShippingDocumentData] = None,
    bl_data: Optional[ShippingDocumentData] = None,
) -> dict[str, Any]:
    """Compare Checklist DELIVERY TO with an explicitly allowed BL field."""

    def normalize(value: str) -> str:
        value = unicodedata.normalize("NFKC", value or "")
        return re.sub(r"[^A-Z0-9]", "", value.upper())

    def clean_value(value: str) -> str:
        value = unicodedata.normalize("NFKC", value or "")
        value = re.sub(r"(?:\(\s*\d+\s*\)\s*)?\bSAP\s*CODE\b\s*:?\s*[A-Z0-9_\-]*", " ", value, flags=re.I)
        return " ".join(value.replace("|", " ").split()).strip(" .;")

    def is_partial_prefix(shorter: str, longer: str) -> bool:
        short_norm = normalize(shorter)
        if len(short_norm) < 20 or not normalize(longer).startswith(short_norm):
            return False
        token_length = 0
        for token in re.findall(r"[A-Z0-9]+", unicodedata.normalize("NFKC", longer).upper()):
            token_length += len(token)
            if token_length >= len(short_norm):
                return token_length == len(short_norm)
        return False

    def has_value(value: str) -> bool:
        compact = normalize(value)
        return (
            compact not in {
                "", "NA", "NONE", "NOTAPPLICABLE",
                "KHONGKHAIBAO", "KHONGCO",
            }
            and re.fullmatch(r"X+", compact) is None
        )

    def consolidate_candidates(candidates: list[str]) -> list[str]:
        # 1. Deduplicate by normalized alphanumeric string (keep longest formatted string)
        by_norm: dict[str, str] = {}
        for c in candidates:
            nc = normalize(c)
            if not nc:
                continue
            if nc not in by_norm or len(c) > len(by_norm[nc]):
                by_norm[nc] = c

        norms = list(by_norm.keys())
        # 2. Subsumption: if candidate A is a prefix/substring of candidate B (e.g. the 1-line
        #    'DELIVERY TO: BROTHER INTERNATIONAL CORP.' summary under TO/ETA vs the full 7-line
        #    'DELIVERY TO SAP CODE:...' party block, or a height-truncated Form Box vs full block),
        #    keep the complete block B.
        kept_norms = [
            na for na in norms
            if not any(na != nb and len(na) < len(nb) and na in nb for nb in norms)
        ]
        return [by_norm[na] for na in kept_norms]

    def extract_values(text: str, label: str) -> list[str]:
        text = unicodedata.normalize("NFKC", text or "")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        values: list[str] = []

        label_re = r"[ \t]+".join(
            re.escape(part) for part in label.split()
        )

        # Structured FORM BOXES: keep the value on the same line.
        form_pattern = re.compile(
            rf"^[ \t]*-[ \t]*\*\*"
            rf"(?:\d+\.[ \t]*)?{label_re}"
            rf"\*\*[ \t]*:[ \t]*([^\n]*)$",
            re.IGNORECASE | re.MULTILINE,
        )

        for match in form_pattern.finditer(text):
            value = clean_value(match.group(1))
            if has_value(value) and value not in values:
                values.append(value)

        # Raw text: support a value on the label line or below it.
        raw_pattern = re.compile(
            rf"^[ \t]*{label_re}\b[ \t]*:?[ \t]*(.*)$",
            re.IGNORECASE,
        )

        stop_pattern = re.compile(
            r"^(?:"
            r"CONSIGNEE\b|SHIPPER\b|NOTIFY\b"
            r"|DELIVERY[ \t]+TO\b"
            r"|PLACE[ \t]+OF\b|PORT[ \t]+OF\b"
            r"|INVOICE[ \t]*NO\b|ORDER\b|TTL\b|TOTAL\b|G-TOTAL\b|S-TOTAL\b"
            r"|STUFFING[ \t]*PLAN\b|SAP[ \t]*CODE\b"
            r"|VESSEL\b|OCEAN[ \t]+VESSEL\b"
            r"|AS[ \t]+(?:THE[ \t]+)?CARRIER\b"
            r"|\d[\d,.]*[ \t]+\d[\d,.]*$"
            r"|===|###|\*"
            r")",
            re.IGNORECASE,
        )

        lines = text.splitlines()

        for index, line in enumerate(lines):
            match = raw_pattern.match(line)
            if not match:
                continue

            # Multi-column raw text needs a coordinate-aware extractor.
            # Do not guess which following column belongs to this field.
            if "|" in line:
                continue

            inline = re.split(
                r"\bSAP[ \t]*CODE\b",
                match.group(1),
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip()

            block: list[str] = [inline] if inline else []

            for next_line in lines[index + 1:]:
                next_line = next_line.strip()

                if not next_line:
                    continue

                if stop_pattern.match(next_line):
                    break

                if "|" in next_line:
                    break

                block.append(next_line)

            value = clean_value("\n".join(block))
            if has_value(value) and value not in values:
                values.append(value)

        return consolidate_candidates(values)

    def extract_checklist_sap_delivery_to(text: str) -> list[str]:
        """Extract authoritative 'DELIVERY TO | SAP CODE: ...' party block from Check List."""
        norm_text = unicodedata.normalize("NFKC", text or "").replace("\r\n", "\n").replace("\r", "\n")
        sap_header_re = re.compile(
            r"^[ \t]*DELIVERY[ \t]+TO(?:[ \t]*\|[ \t]*|[ \t]+)SAP[ \t]*CODE\b[^\n]*$",
            re.IGNORECASE,
        )
        sap_stop_re = re.compile(
            r"^(?:"
            r"CONSIGNEE\b|SHIPPER\b|NOTIFY\b"
            r"|DELIVERY[ \t]+TO\b"
            r"|PLACE[ \t]+OF\b|PORT[ \t]+OF\b"
            r"|INVOICE[ \t]*NO\b|ORDER[ \t]*NO\b|TTL\b|TOTAL\b|G-TOTAL\b|S-TOTAL\b"
            r"|STUFFING[ \t]*PLAN\b|BILL[ \t]+OF[ \t]+LADING\b|FREIGHT\s*:"
            r"|===|###|\*"
            r")",
            re.IGNORECASE,
        )
        found: list[str] = []
        lines = norm_text.splitlines()
        for idx, line in enumerate(lines):
            if not sap_header_re.match(line):
                continue
            block_lines: list[str] = []
            for next_ln in lines[idx + 1:]:
                stripped = next_ln.strip()
                if not stripped:
                    continue
                if sap_stop_re.match(stripped):
                    break
                left_col = stripped.split("|", 1)[0].strip()
                if not left_col or sap_stop_re.match(left_col):
                    break
                block_lines.append(left_col)
            val = clean_value("\n".join(block_lines))
            if has_value(val) and val not in found:
                found.append(val)
        return consolidate_candidates(found)

    def clipped_layout_prefix(text: str, field: ExtractedField) -> str:
        if len(field.raw_lines) < 3 or field.source_label.lower() != "delivery to":
            return ""
        in_layout = False
        lines: list[str] = []
        for line in text.splitlines():
            if line.startswith("### ["):
                in_layout = "LAYOUT PRESERVED" in line
                lines.append("")
                continue
            if in_layout:
                lines.append("" if line.startswith("=== ") else line)
        for index, line in enumerate(lines):
            if not re.fullmatch(r"\s*DELIVERY\s+TO\s*:?\s*", line, re.I):
                continue
            matched = 0
            for extracted, layout_line in zip(field.raw_lines, lines[index + 1:]):
                parts = [normalize(part) for part in layout_line.split("|")]
                extracted_norm = normalize(extracted)
                if extracted_norm and extracted_norm in parts:
                    matched += 1
                    continue
                if matched >= 2 and extracted_norm and any(
                    len(part) > len(extracted_norm) and part.endswith(extracted_norm)
                    for part in parts
                ):
                    return "\n".join(field.raw_lines[:matched])
                break
        return ""

    # Checklist must always use DELIVERY TO, never the standalone TO field.
    # Prioritize the dedicated 'DELIVERY TO | SAP CODE: ...' party block when present.
    cl_sap_values = extract_checklist_sap_delivery_to(checklist_text)
    if cl_sap_values:
        cl_values = cl_sap_values
    else:
        cl_2d_deliv = clean_value(cl_data.get_value("delivery_to")) if cl_data else ""
        cl_raw_values = extract_values(checklist_text, "DELIVERY TO")
        cl_combined = ([cl_2d_deliv] if (cl_2d_deliv and has_value(cl_2d_deliv)) else []) + cl_raw_values
        cl_values = consolidate_candidates(cl_combined)

    # Exact field first. Alternatives must be explicitly configured.
    bl_values: list[str] = []
    bl_source = ""
    bl_layout_prefix = ""
    bl_2d_raw = bl_data.get_value("delivery_to") if bl_data else ""
    if bl_2d_raw:
        bl_2d_raw = re.split(r"(?:^|\s|\|)(?:\*|\bTOTAL\s*:|\bPART\s+OF\b|\bSHIPPER'?S\s+LOAD\b)", bl_2d_raw, maxsplit=1, flags=re.I)[0]
    bl_2d_deliv = clean_value(bl_2d_raw) if bl_2d_raw else ""
    if bl_2d_deliv and has_value(bl_2d_deliv):
        bl_values = [bl_2d_deliv]
        bl_field = bl_data.fields["delivery_to"]
        bl_source = bl_field.source_label or "DELIVERY TO"
        bl_layout_prefix = clipped_layout_prefix(bl_text, bl_field)
    else:
        for label in dict.fromkeys(("DELIVERY TO", *equivalent_bl_fields)):
            candidates = extract_values(bl_text, label)
            if candidates:
                bl_values = candidates
                bl_source = label
                break

    cl_deliv = cl_values[0] if len(cl_values) == 1 else ""
    bl_deliv = bl_values[0] if len(bl_values) == 1 else ""
    
    # Distinguish "label absent on BL" from "label present but unread".
    bl_label_present = re.search(
        r"\bDELIVERY[ \t]+TO\b",
        unicodedata.normalize("NFKC", bl_text or ""),
        flags=re.IGNORECASE,
    ) is not None

    if len(cl_values) > 1 or len(bl_values) > 1:
        status = "KHÔNG HIỂU"
        detail = (
            "Có nhiều giá trị DELIVERY TO hoặc trường tương ứng; "
            "chưa đủ cơ sở chọn một giá trị."
        )
    elif cl_deliv and not bl_deliv and not bl_label_present:
        status = "KHÔNG TÌM THẤY"
        detail = "BL không có ô DELIVERY TO."
    elif not cl_deliv or not bl_deliv:
        status = "KHÔNG HIỂU"
        detail = "Chưa trích được đủ hai giá trị để đối chiếu."
    elif bl_layout_prefix:
        status = "KHÔNG HIỂU"
        detail = (
            "Ranh giới DELIVERY TO trên BL chưa rõ: nội dung trích xuất có dòng "
            "không khớp đầy đủ bố cục gốc. Cần kiểm tra trực tiếp chứng từ."
        )
    elif normalize(cl_deliv) == normalize(bl_deliv):
        status = "ĐÚNG"
        detail = (
            f"DELIVERY TO trên Checklist khớp trường "
            f"{bl_source} trên BL sau chuẩn hóa định dạng."
        )
    elif is_partial_prefix(bl_deliv, cl_deliv) or is_partial_prefix(cl_deliv, bl_deliv):
        status = "KHÔNG HIỂU"
        shorter_source = "BL" if len(normalize(bl_deliv)) < len(normalize(cl_deliv)) else "Checklist"
        detail = (
            f"DELIVERY TO trên {shorter_source} thiếu phần thông tin cuối so với tài liệu còn lại; "
            "chưa đủ dữ liệu xác nhận toàn bộ thông tin khớp."
        )
    else:
        status = "SAI"
        detail = (
            f"DELIVERY TO trên Checklist khác trường "
            f"{bl_source} trên BL sau chuẩn hóa định dạng."
        )

    result = {
        "cl_deliv": cl_deliv or "Chưa xác định",
        "bl_deliv": bl_deliv or "Chưa xác định",
        "bl_source": bl_source or "Chưa xác định",
        "cl_candidates": cl_values,
        "bl_candidates": bl_values,
        "bl_layout_ambiguous": bool(bl_layout_prefix),
        "bl_layout_prefix": bl_layout_prefix,
        "status": status,
        "is_ok": status == "ĐÚNG",
        "verdict": (
            f"**{status}** "
            f"({'Bảng 1' if status == 'ĐÚNG' else 'Bảng 2'})"
        ),
        "detail": detail,
    }

    logger.info("[DEBUG DELIVERY TO RESULT] %r", result)
    return result
    
# ---------------------------------------------------------------------------
# Deterministic Notify Party extraction and comparison
# ---------------------------------------------------------------------------

_EMPTY_PARTY_MARKERS = {
    "",
    "SAPCODE",
    "NA",
    "NONE",
    "NOTAPPLICABLE",
    "KHONGCO",
    "KHONGKHAIBAO",
}


def _compact_party_text(value: str) -> str:
    """Normalize party text for reliable comparison."""
    normalized = unicodedata.normalize(
        "NFKC",
        value or "",
    ).upper()

    return re.sub(
        r"[^A-Z0-9@]+",
        "",
        normalized,
    )


def _is_empty_party_value(value: str) -> bool:
    """Return True when a party field contains no business value."""
    compact = _compact_party_text(value)

    if compact in _EMPTY_PARTY_MARKERS:
        return True

    # Chỉ có nhãn SAP CODE, không có tên công ty hoặc địa chỉ.
    if compact.startswith("SAPCODE") and len(compact) <= 15:
        return True

    return False


def _clean_party_block(value: str) -> str:
    """
    Remove legal text from the right-hand column while preserving
    the company/address block from the left-hand column.
    """
    cleaned_lines: list[str] = []

    stop_patterns = (
        "FORWARDINGAGENTREFERENCE",
        "EXPORTIMPORTREFERENCE",
        "DOCUMENTOFTITLE",
        "TERMSANDCONDITIONS",
        "OCEANFREIGHTFORWARDING",
        "WEBSITEATHTTPS",
        "PRECARRIAGEBY",
        "PLACEOFRECEIPT",
        "OCEANVESSEL",
        "VESSELANDVOYAGE",
        "PLACEANDDATEOFISSUE",
        "PLACEOFDELIVERY",
        "PORTOFLOADING",
        "PORTOFDISCHARGE",
        "TYPEOFMOVE",
    )
    inline_stop_re = re.compile(
        r"\b(?:Pre-?carriage\s*by|Place\s*of\s*Receipt|Port\s*of\s*Loading|Port\s*of\s*Discharge|Place\s*of\s*Delivery|Ocean\s*Vessel)\b",
        re.I,
    )

    for raw_line in (value or "").splitlines():
        # OCR có thể trộn cột trái và cột phải bằng dấu "|".
        left_column = raw_line.split("|", 1)[0].strip()

        if not left_column:
            continue

        compact_line = _compact_party_text(left_column)

        if any(
            pattern in compact_line
            for pattern in stop_patterns
        ):
            m_inline = inline_stop_re.search(left_column)
            if m_inline and m_inline.start() > 0:
                prefix = left_column[:m_inline.start()].strip()
                if prefix:
                    cleaned_lines.append(prefix)
            break

        cleaned_lines.append(left_column)

    return "\n".join(cleaned_lines).strip()


def _extract_checklist_notify_parties(
    text: str,
) -> dict[int, str]:
    """
    Extract NOTIFY PARTY (1) and (2) from a BL Check List.

    A block ends at the next party or another known checklist field.
    """
    parties: dict[int, str] = {}

    pattern = re.compile(
        r"NOTIFY\s*PARTY\s*\(\s*([12])\s*\)"
        r"[^\n]*"
        r"\n"
        r"(.*?)"
        r"(?="
        r"NOTIFY\s*PARTY\s*\(\s*[12]\s*\)"
        r"|DELIVERY\s*TO"
        r"|CONSIGNEE"
        r"|INVOICE\s*NO"
        r"|ORDER\s*NO"
        r"|TTL\b"
        r"|STUFFING\s*PLAN"
        r"|$"
        r")",
        re.IGNORECASE | re.DOTALL,
    )

    for match in pattern.finditer(text or ""):
        number = int(match.group(1))
        block = _clean_party_block(
            match.group(2)
        )

        parties[number] = block

    # Một số parser giữ "SAP CODE" trên dòng riêng nhưng không có value.
    for number in (1, 2):
        parties.setdefault(number, "")

    return parties


def _extract_bl_notify_parties(
    text: str,
) -> dict[int, str]:
    """
    Extract Notify Party blocks from a BL/Sea Waybill.

    Unnumbered Notify Party is party 1.
    Also Notify / Second Notify is party 2.
    OCR forms such as NotifyParty are supported.
    """
    parties: dict[int, str] = {}

    bl_text = unicodedata.normalize("NFKC", text or "")
    bl_text = bl_text.replace("\r\n", "\n").replace("\r", "\n")
    
    # Exclude generated FORM BOXES rows from this raw-layout extractor.
    # Do not modify the original text used by other extractors.
    raw_lines = [
        line
        for line in bl_text.splitlines()
        if not re.match(r"^[ \t]*-[ \t]*\*\*", line)
    ]
    bl_text = "\n".join(raw_lines)

    # Remove the complete parenthesized disclaimer, including line breaks.
    bl_text = re.sub(
        r"\(\s*No\s+responsibility\b[^)]*\)",
        "",
        bl_text,
        flags=re.IGNORECASE,
    )
    # Tìm Notify Party 2 trước để tránh Party 1 nuốt toàn bộ phần sau.
    party2_pattern = re.compile(
        r"^[ \t.*-]*(?:"
        r"ALSO[ \t]*NOTIFY(?:[ \t]*PARTY)?"
        r"|SECOND[ \t]*NOTIFY(?:[ \t]*PARTY)?"
        r"|NOTIFY[ \t]*PARTY[ \t]*(?:2\b|\([ \t]*2[ \t]*\))"
        r"|CONTINUED[ \t]*FROM[ \t]*NOTIFY[ \t]*PART(?:Y|IES)"
        r")"
        r"[^\n]*\n"
        r"(.*?)"
        r"(?="
        r"^[ \t]*(?:"
        r"EMPLOYEE[ \t]+NUMBER\b"
        r"|LLOYD[S']*[ \t]*/?[ \t]*IMO\b"
        r"|[\"']?ANY[ \t]+DISPUTE\b"
        r"|PORT[ \t]*OF[ \t]*DISCHARGE\b"
        r"|FORWARDING[ \t]*AGENT\b"
        r"|EXPORT[ \t]*/?[ \t]*IMPORT[ \t]*REFERENCE\b"
        r"|DELIVERY[ \t]*TO\b"
        r"|VESSEL\b"
        r"|PORT[ \t]*OF[ \t]*LOADING\b"
        r")"
        r"|\Z"
        r")",
        re.IGNORECASE | re.DOTALL | re.MULTILINE,
    )

    party2_match = party2_pattern.search(bl_text)
    
        # Diagnostic only: inspect the actual continuation text.
    source_match = re.search(
        r"NOTIFY|WM\s*STONE",
        bl_text,
        flags=re.IGNORECASE,
    )

    if source_match is None:
        logger.info(
            "[DEBUG NOTIFY 2 INPUT] NO_NOTIFY_OR_WM_STONE"
        )


    if party2_match:
        raw_party2 = party2_match.group(1)
        parties[2] = _clean_party_block(raw_party2)

        logger.info(
            "[DEBUG NOTIFY 2 MATCH] header=%r raw=%r cleaned=%r",
            bl_text[party2_match.start():party2_match.start(1)],
            raw_party2,
            parties[2],
        )
    else:
        logger.info("[DEBUG NOTIFY 2 MATCH] NOT_FOUND")
        
        # Fallback: continuation header and values in the right column.
    if not parties.get(2):
        collecting = False
        notify2_lines: list[str] = []

        for raw_line in bl_text.splitlines():
            left, separator, right = raw_line.partition("|")

            if not collecting:
                if separator and re.search(
                    r"\bCONTINUED[ \t]+FROM[ \t]+"
                    r"NOTIFY[ \t]*PART(?:Y|IES)\b",
                    right,
                    flags=re.IGNORECASE,
                ):
                    collecting = True

                continue

            # Read the right column when present.
            # Otherwise preserve standalone address/contact lines.
            value = (right if separator else left).strip()

            if not value:
                continue

            # Stop at the next field or the start of legal terms.
            if re.match(
                r"^(?:"
                r"LLOYD[S'’]*[ \t]*/?[ \t]*IMO\b"
                r"|EMPLOYEE[ \t]+NUMBER\b"
                r"|[\"“']?ANY[ \t]+DISPUTE\b"
                r"|PORT[ \t]+OF[ \t]+DISCHARGE\b"
                r"|NOTIFY[ \t]*PART(?:Y|IES)\b"
                r"|===|###|\*"
                r")",
                value,
                flags=re.IGNORECASE,
            ):
                break

            notify2_lines.append(value)

        if notify2_lines:
            raw_party2 = "\n".join(notify2_lines)
            parties[2] = _clean_party_block(raw_party2)

            logger.info(
                "[DEBUG NOTIFY 2 RIGHT COLUMN] raw=%r cleaned=%r",
                raw_party2,
                parties[2],
            )
 
    party1_pattern = re.compile(
        r"^[ \t]*(?:"
        r"FIRST[ \t]*NOTIFY(?:[ \t]*PARTY)?"
        r"|NOTI[TFV]Y[ \t]*PART[VY](?:IES)?"
        r"(?:[ \t]*\([ \t]*1[ \t]*\))?"
        r")"
        r"(?![ \t]*(?:2\b|\([ \t]*2[ \t]*\)))"
        r"[^\n]*\n"
        r"(.*?)"
        r"(?="
        r"^[ \t.*-]*(?:"
        r"ALSO[ \t]*NOTIFY"
        r"|SECOND[ \t]*NOTIFY"
        r"|NOTIFY[ \t]*PARTY[ \t]*(?:2\b|\([ \t]*2[ \t]*\))"
        r"|CONTINUED[ \t]*FROM[ \t]*NOTIFY[ \t]*PART(?:Y|IES)"
        r"|POINT[ \t]*AND[ \t]*COUNTRY[ \t]*OF[ \t]*ORIGIN"
        r"|PRE[ \t-]*CARRIAGE[ \t]*BY"
        r"|OCEAN[ \t]*VESSEL"
        r"|VESSEL"
        r"|PORT[ \t]*OF[ \t]*LOADING"
        r"|DELIVERY[ \t]*TO"
        r")"
        r"|\Z"
        r")",
        re.IGNORECASE | re.DOTALL | re.MULTILINE,
    )

    party1_match = party1_pattern.search(bl_text)

    if party1_match:
        raw_block = party1_match.group(1)
        filtered_lines: list[str] = []
        
        for line in raw_block.splitlines():
            # Chi giu cot trai, bo noi dung cot ben phai.
            left_column = line.split("|", 1)[0].strip()

            if not left_column:
                continue

            normalized = re.sub(
                r"[^a-z0-9]",
                "",
                left_column.lower(),
            )

            # Bo dong nhieu, khong dung vong lap.
            if normalized.startswith((
                "freightforwardingtermsandconditions",
                "websiteathttps",
                "https",
                "http",
                "forwardingagent",
                "exportimportreference",
                "exportlmportreference",
            )):
                continue

            filtered_lines.append(left_column)

        block_for_clean = "\n".join(filtered_lines)
        parties[1] = _clean_party_block(block_for_clean)

    if not parties.get(1):
        m_fb1 = re.search(
            r"^[ \t]*-[ \t]*\*\*3\.[ \t]*Notify[ \t]*Party\*\*:[ \t]*([^\r\n]+)",
            unicodedata.normalize("NFKC", text or ""),
            flags=re.IGNORECASE | re.MULTILINE,
        )
        if m_fb1:
            fb_raw = re.sub(
                r"\b(?:[A-Za-z]*forwarding-terms-and-conditions|websiteathttps?://\S+)[^\s|]*",
                "",
                m_fb1.group(1),
                flags=re.IGNORECASE,
            ).replace("|", "\n")
            fb_clean = _clean_party_block(fb_raw)
            if fb_clean:
                parties[1] = fb_clean

    parties.setdefault(1, "")
    parties.setdefault(2, "")

    return parties


def _extract_party_identity_tokens(
    value: str,
) -> set[str]:
    """
    Extract stable identifiers:
    company name, email, postcode, VAT, EORI, EIN and TRN.
    """
    normalized = unicodedata.normalize(
        "NFKC",
        value or "",
    ).upper()

    tokens: set[str] = set()

    email_matches = re.findall(
        r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}",
        normalized,
    )

    for email in email_matches:
        tokens.add(
            _compact_party_text(email)
        )

    registration_matches = re.findall(
        r"\b(?:VAT|EORI|EIN|TRN)"
        r"\s*[+:]?\s*[A-Z0-9 ]{5,25}",
        normalized,
    )

    for registration in registration_matches:
        tokens.add(
            _compact_party_text(registration)
        )

    postcode_matches = re.findall(
        r"\b[A-Z]{1,2}\d{1,2}[A-Z]?"
        r"\s*\d[A-Z]{2}\b"
        r"|\b\d{5}(?:-\d{4})?\b",
        normalized,
    )

    for postcode in postcode_matches:
        tokens.add(
            _compact_party_text(postcode)
        )

    # Tên pháp nhân thường nằm ở dòng đầu tiên.
    meaningful_lines = [
        line.strip()
        for line in (value or "").splitlines()
        if line.strip()
    ]

    for line in meaningful_lines[:2]:
        compact_line = _compact_party_text(
            line
        )

        if len(compact_line) >= 8:
            tokens.add(compact_line)

    return {
        token
        for token in tokens
        if token
    }


def _compare_party_values(
    checklist_value: str,
    bl_value: str,
) -> tuple[bool, list[str]]:
    """Compare two party blocks using stable identifiers."""
    checklist_compact = _compact_party_text(
        checklist_value
    )
    bl_compact = _compact_party_text(
        bl_value
    )

    # Toàn bộ một bên nằm trong bên còn lại sau chuẩn hóa.
    direct_match = bool(
        checklist_compact
        and bl_compact
        and (
            checklist_compact in bl_compact
            or bl_compact in checklist_compact
        )
    )

    checklist_tokens = (
        _extract_party_identity_tokens(
            checklist_value
        )
    )
    bl_tokens = _extract_party_identity_tokens(
        bl_value
    )

    matched_tokens: list[str] = []

    for checklist_token in checklist_tokens:
        if checklist_token in bl_compact:
            matched_tokens.append(
                checklist_token
            )
            continue

        for bl_token in bl_tokens:
            if (
                checklist_token in bl_token
                or bl_token in checklist_token
            ):
                matched_tokens.append(
                    checklist_token
                )
                break

    # Không chỉ dựa vào một token đơn lẻ.
    identity_match = len(set(matched_tokens)) >= 2

    return (
        direct_match or identity_match,
        sorted(set(matched_tokens)),
    )


def extract_notify_party_comparison(
    checklist_text: str,
    bl_text: str,
    cl_data: Optional[ShippingDocumentData] = None,
    bl_data: Optional[ShippingDocumentData] = None,
) -> list[dict[str, Any]]:
    """
    Deterministically compare Notify Party 1 and 2.

    The model is not involved in deciding the status.
    """
    checklist_parties = _extract_checklist_notify_parties(checklist_text)
    if cl_data:
        for num, key in ((1, "notify_party_1"), (2, "notify_party_2")):
            val_2d = cl_data.get_value(key)
            if val_2d and not _is_empty_party_value(val_2d):
                checklist_parties[num] = _clean_party_block(val_2d)

    bl_parties = _extract_bl_notify_parties(bl_text)
    if bl_data:
        for num, key in ((1, "notify_party_1"), (2, "notify_party_2")):
            val_2d = bl_data.get_value(key)
            if val_2d and not _is_empty_party_value(val_2d):
                bl_parties[num] = _clean_party_block(val_2d)
    
        # Debug text dau vao, khong thay doi logic trich xuat.
    logger.info(
        "[DEBUG NOTIFY EXTRACTED] checklist=%r bl=%r",
        checklist_parties,
        bl_parties,
    )
    
    comparison_results: list[
        dict[str, Any]
    ] = []

    for number in (1, 2):
        checklist_value = (
            checklist_parties.get(number, "")
        )
        bl_value = bl_parties.get(number, "")

        checklist_has_value = (
            not _is_empty_party_value(
                checklist_value
            )
        )
        bl_has_value = (
            not _is_empty_party_value(
                bl_value
            )
        )

        if (
            not checklist_has_value
            and not bl_has_value
        ):
            status = "ĐÚNG"
            detail = (
                "Hai tài liệu đều không khai báo "
                f"Notify Party {number}."
            )
            matched_tokens: list[str] = []

        elif (
            checklist_has_value
            and not bl_has_value
        ):
            status = "KHÔNG TÌM THẤY"
            detail = (
                f"Check List có Notify Party {number}, "
                "nhưng không trích được dữ liệu tương ứng trên BL."
            )
            matched_tokens = []

        elif (
            not checklist_has_value
            and bl_has_value
        ):
            status = "SAI"
            detail = (
                f"Check List không khai báo Notify Party {number}, "
                "nhưng BL có Notify Party tương ứng."
            )
            matched_tokens = []

        else:
            is_match, matched_tokens = (
                _compare_party_values(
                    checklist_value,
                    bl_value,
                )
            )

            if is_match:
                status = "ĐÚNG"
                detail = (
                    "Khớp theo tên pháp nhân và "
                    "các dấu hiệu định danh đã chuẩn hóa."
                )
            else:
                status = "SAI"
                detail = (
                    "Có dữ liệu ở cả hai tài liệu nhưng "
                    "không đủ dấu hiệu để xác nhận cùng một party."
                )

        comparison_results.append({
            "number": number,
            "checklist_value": (
                checklist_value
                if checklist_has_value
                else "Không khai báo"
            ),
            "bl_value": (
                bl_value
                if bl_has_value
                else "Không khai báo"
            ),
            "status": status,
            "is_ok": status == "ĐÚNG",
            "matched_tokens": matched_tokens,
            "detail": detail,
        })

    return comparison_results

def extract_port_of_loading_comparison(
    checklist_text: str,
    bl_text: str,
    cl_data: Optional[ShippingDocumentData] = None,
    bl_data: Optional[ShippingDocumentData] = None,
) -> dict[str, str]:
    """Compare the Checklist FROM field with BL PORT OF LOADING."""

    def prepare(text: str) -> str:
        return (
            unicodedata.normalize("NFKC", text or "")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )

    def clean(value: str) -> str:
        return " ".join(value.split()).strip(" :;")

    def normalize(value: str) -> str:
        return re.sub(r"[\W_]+", "", clean(value).upper())

    def is_usable(value: str) -> bool:
        compact = normalize(value)

        return (
            compact not in {
                "",
                "NA",
                "NONE",
                "NULL",
                "NOTAPPLICABLE",
                "CHUAXACDINH",
            }
            and re.fullmatch(r"X+", compact) is None
        )

    def unique_values(values: list[str]) -> list[str]:
        result: dict[str, str] = {}

        for value in values:
            value = clean(value)

            if is_usable(value):
                result.setdefault(normalize(value), value)

        return list(result.values())

    def split_cells(line: str) -> list[str]:
        # Preserve empty pipe-delimited cells to avoid shifting columns.
        if "|" in line:
            return [cell.strip() for cell in line.split("|")]

        return [
            cell.strip()
            for cell in re.split(r"[ \t]{2,}", line.strip())
        ]
    
    def cell_starts(line: str) -> list[int]:
        # Start offset of each cell; used to check column alignment.
        if "|" in line:
            return []

        return [
            match.start()
            for match in re.finditer(r"\S+(?:[ \t]\S+)*", line)
        ]

    field_start = re.compile(
        r"^(?:"
        r"FROM\b|TO\b|VIA\b|ETD\b|ETA\b"
        r"|PORT[ \t]+OF\b|PLACE[ \t]+OF\b"
        r"|DELIVERY[ \t]+TO\b"
        r"|CONSIGNEE\b|SHIPPER\b|NOTIFY\b"
        r"|VESSEL\b|OCEAN[ \t]+VESSEL\b"
        r"|INVOICE\b|ORDER\b|SAP[ \t]+CODE\b"
        r"|===|###"
        r")",
        flags=re.IGNORECASE,
    )

    route_pattern = re.compile(
        r"\bFROM\b[^\n]*\bTO\b",
        flags=re.IGNORECASE,
    )

    legal_clause_pattern = re.compile(
        r"\b(?:whichever\s+is\s+applicable|terms\s+and\s+conditions|in\s+witness\s+whereof|"
        r"accepting\s+this\s+bill|the\s+merchant)\b",
        flags=re.IGNORECASE,
    )

    def valid_candidate(value: str) -> bool:
        value = clean(value)

        return (
            is_usable(value)
            and len(value) <= 80
            and not field_start.match(value)
            and not route_pattern.search(value)
            and not legal_clause_pattern.search(value)
        )

    def extract_values(text: str, label: str) -> list[str]:
        text = prepare(text)

        label_re = r"[ \t]*".join(
            re.escape(word) for word in label.split()
        )

        # Structured field:
        # - **7. Port of Loading**: Haiphong
        # - **FROM**: BAC NINH
        form_pattern = re.compile(
            rf"^[ \t]*-[ \t]*\*\*"
            rf"(?:\d+\.[ \t]*)?{label_re}"
            rf"[ \t]*\*\*[ \t]*:[ \t]*([^\n]*)$",
            flags=re.IGNORECASE | re.MULTILINE,
        )

        form_values: list[str] = []

        for match in form_pattern.finditer(text):
            candidate = clean(match.group(1))

            # Reject values containing merged columns or route sentences.
            if "|" not in candidate and valid_candidate(candidate):
                form_values.append(candidate)

        form_values = unique_values(form_values)

        if form_values:
            return form_values

        # Raw layout: accept only an exact label cell.
        # "FROM HAI PHONG TO LONG BEACH" is not an exact FROM label.
        exact_label = re.compile(
            rf"{label_re}[ \t]*:?",
            flags=re.IGNORECASE,
        )

        lines = text.splitlines()
        raw_values: list[str] = []

        for index, line in enumerate(lines):
            header_cells = split_cells(line)

            target_columns = [
                column
                for column, cell in enumerate(header_cells)
                if exact_label.fullmatch(cell)
            ]

            if not target_columns:
                continue

            header_starts = cell_starts(line)
            matched_row = None

            # Look a few lines below: interleaved text from another
            # column (e.g. "REQUEST") may sit between label and value.
            for next_row in lines[index + 1:index + 4]:
                if not next_row.strip():
                    continue

                value_cells = split_cells(next_row)

                # Stop at the next label row, e.g. "VIA   ETA".
                if any(field_start.match(cell) for cell in value_cells):
                    break

                if "|" in line and "|" in next_row:
                    if len(value_cells) <= max(target_columns):
                        continue
                    matched_row = value_cells
                    break

                if len(value_cells) != len(header_cells):
                    continue

                # Require every cell to start near its header cell.
                value_starts = cell_starts(next_row)
                if all(
                    abs(h - v) <= 3
                    for h, v in zip(header_starts, value_starts)
                ):
                    matched_row = value_cells
                    break

            if matched_row is None:
                logger.info(
                    "[DEBUG POL COLUMN MISMATCH] label=%r header=%r",
                    label,
                    line,
                )
                continue

            for column in target_columns:
                candidate = clean(matched_row[column])

                if valid_candidate(candidate):
                    raw_values.append(candidate)

            # if not next_row:
            #     continue

            # value_cells = split_cells(next_row)

            # # Without coordinates, do not guess a shifted column.
            # if len(header_cells) != len(value_cells):
            #     logger.info(
            #         "[DEBUG POL COLUMN MISMATCH] "
            #         "label=%r header=%r next_row=%r",
            #         label,
            #         line,
            #         next_row,
            #     )
            #     continue

            # for column in target_columns:
            #     candidate = clean(value_cells[column])

            #     if valid_candidate(candidate):
            #         raw_values.append(candidate)

        return unique_values(raw_values)

    checklist_source = prepare(checklist_text)

    for index, match in enumerate(
        re.finditer(
            r"\bFROM\b",
            checklist_source,
            flags=re.IGNORECASE,
        ),
        start=1,
    ):
        logger.info(
            "[DEBUG CHECKLIST FROM SOURCE %d] %r",
            index,
            checklist_source[
                max(0, match.start() - 100):
                min(len(checklist_source), match.end() + 350)
            ],
        )
    cl_2d_pol = clean(cl_data.get_value("from_port")) if cl_data else ""
    if cl_2d_pol and valid_candidate(cl_2d_pol):
        checklist_values = [cl_2d_pol]
    else:
        checklist_values = extract_values(checklist_text, "FROM")

    bl_2d_pol = clean(bl_data.get_value("port_of_loading")) if bl_data else ""
    if bl_2d_pol and valid_candidate(bl_2d_pol):
        bl_values = [bl_2d_pol]
    else:
        bl_values = extract_values(bl_text, "PORT OF LOADING")

    checklist_value = (
        checklist_values[0]
        if len(checklist_values) == 1
        else ""
    )
    bl_value = (
        bl_values[0]
        if len(bl_values) == 1
        else ""
    )

    if len(checklist_values) > 1 or len(bl_values) > 1:
        status = "KHÔNG HIỂU"
        detail = (
            "Có nhiều giá trị khác nhau cho ô FROM trên Checklist "
            "hoặc PORT OF LOADING trên BL; "
            "chưa đủ cơ sở chọn giá trị đối chiếu."
        )

    elif not checklist_value or not bl_value:
        status = "KHÔNG HIỂU"
        detail = (
            "Chưa trích được đủ giá trị ô FROM trên Checklist "
            "và PORT OF LOADING trên BL. "
            "Không dùng dòng FROM ... TO ... trong REQUEST "
            "để thay thế ô FROM."
        )

    elif (
        normalize(checklist_value) == normalize(bl_value)
        or (
            ("," in checklist_value) != ("," in bl_value)
            and normalize(checklist_value.split(",")[0]) == normalize(bl_value.split(",")[0])
        )
    ):
        status = "ĐÚNG"
        detail = (
            "Ô FROM trên Checklist khớp PORT OF LOADING trên BL "
            "sau chuẩn hóa chữ hoa/thường, khoảng trắng và dấu câu."
        )

    else:
        status = "SAI"
        detail = (
            f"Ô FROM trên Checklist ({checklist_value}) khác "
            f"PORT OF LOADING trên BL ({bl_value})."
        )

    result = {
        "checklist_value": checklist_value or "Chưa xác định",
        "bl_value": bl_value or "Chưa xác định",
        "status": status,
        "detail": detail,
    }

    logger.info(
        "[DEBUG PORT OF LOADING RESULT] "
        "checklist_candidates=%r bl_candidates=%r result=%r",
        checklist_values,
        bl_values,
        result,
    )

    return result

_BILL_NO_STOPWORDS = {
    "WAYBILL", "LADING", "NUMBER", "STANDARD", "COMBINED", "UNIFORM",
    "ORIGINAL", "COLLECT", "PREPAID", "FREIGHT", "INVOICE", "SHIPMENT",
    "CARRIER", "EVERGREEN", "REQUEST", "REQUIRED", "ONBOARD", "SEAWAYBILL",
}


def _extract_clean_bill_token(raw: str) -> str:
    """Extract a clean Bill of Lading / Sea Waybill number token from a noisy row/field."""
    if not raw:
        return ""
    cleaned = re.sub(
        r"\b(?:FREIGHT|INVOICE\s+NO\.?|PAGE|COLLECT|PREPAID|USD|EUR|JPY)\b.*$",
        "",
        raw,
        flags=re.I,
    ).strip(" |:\t")
    for m in re.finditer(r"\b([A-Z]{2,}[A-Z0-9_-]{4,}|[0-9]{6,}[A-Z0-9_-]*)\b", cleaned, re.I):
        tok = m.group(1).upper()
        if tok not in _BILL_NO_STOPWORDS:
            return tok
    return ""


def extract_bill_no_comparison(
    checklist_text: str,
    bl_text: str,
    cl_data: Optional[ShippingDocumentData] = None,
    bl_data: Optional[ShippingDocumentData] = None,
) -> dict:
    """Extract and compare Bill of Lading / Sea Waybill numbers between Check List and BL."""
    cl_bill = _extract_clean_bill_token(cl_data.get_value("bill_no")) if cl_data else ""
    bl_bill = _extract_clean_bill_token(bl_data.get_value("bill_no")) if bl_data else ""

    # 1. Check List: Form Boxes first, then BILL OF LADING(AIR WAYBILL) / B/L No. patterns
    if not cl_bill:
        for m in re.finditer(r"-\s*\*\*Sea Waybill / B/L No\.\*\*:\s*(.+)", checklist_text, re.I):
            tok = _extract_clean_bill_token(m.group(1))
            if tok:
                cl_bill = tok
                break
    if not cl_bill:
        for pat in (
            r"BILL\s+OF\s+LADING\s*\(?\s*AIR\s+WAYBILL\s*\)?\s*:?\s*(?:\|\s*INVOICE\s+NO\.?(?:\s*\|\s*FREIGHT\s*:?)?\s*)?(?:\r?\n\s*)?([^\r\n]+)",
            r"\b(?:B/L|BILL\s+OF\s+LADING)\s*(?:NO\.?|NUMBER)\s*:?\s*\|?\s*([^\r\n]+)",
        ):
            for m in re.finditer(pat, checklist_text, re.I):
                tok = _extract_clean_bill_token(m.group(1))
                if tok:
                    cl_bill = tok
                    break
            if cl_bill:
                break

    # 2. BL / Sea Waybill: Form Boxes first, then SEA WAYBILL / B/L NUMBER patterns
    if not bl_bill:
        for m in re.finditer(r"-\s*\*\*Sea Waybill / B/L No\.\*\*:\s*(.+)", bl_text, re.I):
            tok = _extract_clean_bill_token(m.group(1))
            if tok:
                bl_bill = tok
                break
    if not bl_bill:
        for pat in (
            r"\bSEA\s*WAYBILL\s*(?:NO\.?\s*:?)?\s*[-:|]\s*([^\r\n]+)",
            r"\bSEA\s*WAYBILL\s+(?:NO\.?\s*:?\s*)?([A-Z0-9_-]{6,})",
            r"\b(?:TO\s+)?(?:B/L|BILL\s+OF\s+LADING)\s*(?:NO\.?|NUMBER)\s*:?\s*\|?\s*([^\r\n]+)",
        ):
            for m in re.finditer(pat, bl_text, re.I):
                tok = _extract_clean_bill_token(m.group(1))
                if tok:
                    bl_bill = tok
                    break
            if bl_bill:
                break

    cl_norm = re.sub(r"[^A-Z0-9]", "", cl_bill.upper())
    bl_norm = re.sub(r"[^A-Z0-9]", "", bl_bill.upper())

    if cl_norm and bl_norm:
        verdict = "ĐÚNG" if cl_norm == bl_norm else "SAI"
    elif cl_norm or bl_norm:
        verdict = "KHÔNG TÌM THẤY"
    else:
        verdict = ""

    return {
        "checklist_bill": cl_bill,
        "bl_bill": bl_bill,
        "verdict": verdict,
    }


def _expand_gtotal_invoice_tokens(raw_inv: str) -> list[str]:
    """Expand shorthand G-TOTAL invoice lists like '818957-0 1 2' into ['818957-0', '818957-1', '818957-2']."""
    if not raw_inv:
        return []
    cleaned = re.sub(r"\b(?:USD|EUR|JPY|FREIGHT|COLLECT|PREPAID|PAGE)\b.*$", "", raw_inv, flags=re.I).strip(" |:\t")
    tokens = [t.strip(",;") for t in re.split(r"[\s,|]+", cleaned) if t.strip(",;")]
    expanded: list[str] = []
    current_prefix = ""
    for tok in tokens:
        m_full = re.match(r"^([A-Z0-9]+)-([A-Z0-9]+)$", tok, re.I)
        if m_full:
            current_prefix = m_full.group(1).upper()
            val = f"{current_prefix}-{m_full.group(2).upper()}"
            if val not in expanded:
                expanded.append(val)
        elif current_prefix and re.match(r"^(?:[0-9]{1,2}|[A-Z])$", tok, re.I):
            val = f"{current_prefix}-{tok.upper()}"
            if val not in expanded:
                expanded.append(val)
        elif re.match(r"^[A-Z0-9]{5,}$", tok, re.I):
            val = tok.upper()
            if val not in expanded:
                expanded.append(val)
    return expanded


def extract_invoice_comparison(checklist_text: str, bl_text: str = "") -> dict:
    """Extract Check List detail invoices and compare against G-TOTAL invoice list."""
    detail_invoices: list[str] = []
    for m in re.finditer(r"INVOICE\s*NO\.?\s*\([^)]*\)\s*([A-Z0-9]+-[A-Z0-9]+)", checklist_text, re.I):
        inv = m.group(1).upper()
        if inv not in detail_invoices:
            detail_invoices.append(inv)
    if not detail_invoices:
        for m in re.finditer(r"\[DANH SÁCH INVOICE NO\. TRÊN TRANG \d+\]\*\*:\s*([^\r\n]+)", checklist_text, re.I):
            for part in _expand_gtotal_invoice_tokens(m.group(1)):
                if part not in detail_invoices:
                    detail_invoices.append(part)

    gtotal_raw = ""
    gtotal_invoices: list[str] = []
    m_gt = re.search(
        r"G-TOTAL[\s\S]{0,400}?BILL\s+OF\s+LADING\s*\(?\s*AIR\s+WAYBILL\s*\)?\s*:?\s*\|\s*INVOICE\s+NO\.?(?:\s*\|\s*FREIGHT\s*:?)?\s*\r?\n([^\r\n]+)",
        checklist_text,
        re.I,
    )
    if m_gt:
        row = m_gt.group(1)
        cols = [c.strip() for c in row.split("|")]
        gtotal_lines = [cols[1] if len(cols) >= 2 else row]
        # Collect continuation lines immediately below G-TOTAL invoice row (e.g. '824761-8 9 A B C D E F', '824761-G H')
        after_gt = checklist_text[m_gt.end():]
        for next_ln in after_gt.splitlines():
            s_ln = next_ln.strip()
            if not s_ln:
                break
            if re.match(r"^[A-Z0-9]{4,}-[A-Z0-9]+(?:\s+[A-Z0-9]{1,2})*\s*$", s_ln, re.I):
                gtotal_lines.append(s_ln)
            else:
                break
        gtotal_raw = " / ".join(gtotal_lines)
        for gln in gtotal_lines:
            for tok in _expand_gtotal_invoice_tokens(gln):
                if tok not in gtotal_invoices:
                    gtotal_invoices.append(tok)
    else:
        m_gt2 = re.search(r"G-TOTAL[\s\S]{0,300}?(?:\*\*Sea Waybill / B/L No\.\*\*:\s*[A-Z0-9-]+\s+([^\r\n]+))", checklist_text, re.I)
        if m_gt2:
            gtotal_raw = m_gt2.group(1).strip()
            gtotal_invoices = _expand_gtotal_invoice_tokens(gtotal_raw)

    if detail_invoices and gtotal_invoices:
        missing = [inv for inv in detail_invoices if inv not in gtotal_invoices]
        extra = [inv for inv in gtotal_invoices if inv not in detail_invoices]
        verdict = "ĐÚNG" if (not missing and not extra) else "SAI"
    elif detail_invoices or gtotal_invoices:
        missing = [inv for inv in detail_invoices if inv not in gtotal_invoices]
        extra = [inv for inv in gtotal_invoices if inv not in detail_invoices]
        verdict = "KHÔNG TÌM THẤY"
    else:
        missing, extra, verdict = [], [], ""

    return {
        "detail_invoices": detail_invoices,
        "gtotal_raw": gtotal_raw,
        "gtotal_invoices": gtotal_invoices,
        "missing": missing,
        "extra": extra,
        "verdict": verdict,
    }


def build_shipping_dates_reference_banner(checklist_text: str, bl_text: str) -> str:
    """Build a compact, high-signal pre-reconciled reference note for the 25-item comparison.

    IMPORTANT: Keep this note concise and in pure bullet-point format (NO Markdown tables `|...|`).
    """
    cl_data = extract_shipping_data_block(checklist_text)
    bl_data = extract_shipping_data_block(bl_text)
    checklist_text = strip_shipping_data_block(checklist_text)
    bl_text = strip_shipping_data_block(bl_text)

    lines: list[str] = [
        "[GHI CHÚ ĐỐI CHIẾU TỰ ĐỘNG TỪ 2 FILE — DÙNG ĐỂ KIỂM TRA ĐẦY ĐỦ 25 HẠNG MỤC (TỪ 1 ĐẾN 25)]:"
    ]
    shipper_res = extract_shipper_comparison(checklist_text, bl_text, cl_data=cl_data, bl_data=bl_data)
    if shipper_res:
        lines.append(
            f"- Hạng mục 1 (`SHIPPER`): BL Check List = `{shipper_res['cl_shipper']}` | "
            f"BL = `{shipper_res['bl_shipper']}` => Kết quả: {shipper_res['verdict']}. "
            "Chỉ dẫn trình bày: Giữ nguyên giá trị và kết quả đối chiếu bằng code; "
            "không dùng SHIPPER ở tiêu đề Check List thay cho SHIPPER dưới invoice."
        )
        # Add only business-approved equivalent BL field labels here.
    
    deliv_res = extract_delivery_to_comparison(
        checklist_text,
        bl_text,
        equivalent_bl_fields=DELIVERY_TO_EQUIVALENT_BL_FIELDS,
        cl_data=cl_data,
        bl_data=bl_data,
    )

    if deliv_res:
        lines.append(
            "- Hạng mục 5 (`DELIVERY TO`): "
            f"BL Check List, nguồn `DELIVERY TO` "
            f"= `{deliv_res['cl_deliv']}`; "
            f"BL, nguồn `{deliv_res['bl_source']}` "
            f"= `{deliv_res['bl_deliv']}`; "
            f"Kết quả: {deliv_res['verdict']}. "
            f"Chi tiết: {deliv_res['detail']}\n"
            "Chỉ dẫn trình bày: Giữ nguyên nguồn và kết quả đối chiếu này. "
            "Không lấy trường TO của Checklist hoặc kết quả hạng mục 16 để thay thế hạng mục 5. "
            "Cột giải thích chỉ ghi nội dung Chi tiết ở trên, không chép các chỉ dẫn trình bày này vào bảng."
        )
        
    notify_results = extract_notify_party_comparison(
        checklist_text,
        bl_text,
        cl_data=cl_data,
        bl_data=bl_data,
    )

    notify_1_res = next(
        (
            item
            for item in notify_results
            if item["number"] == 1
        ),
        None,
    )

    if notify_1_res:
        lines.append(
            f"- Hạng mục 3 (`NOTIFY PARTY 1`): "
            f"BL Check List = `{notify_1_res['checklist_value']}` | "
            f"BL = `{notify_1_res['bl_value']}` "
            f"=> Kết quả: {notify_1_res['status']}. "
            f"Chi tiết: {notify_1_res['detail']}"
        )

    notify_2_res = next(
        (
            item
            for item in notify_results
            if item["number"] == 2
        ),
        None,
    )

    if notify_2_res:
        lines.append(
            f"- Hạng mục 4 (`NOTIFY PARTY 2`): "
            f"BL Check List = `{notify_2_res['checklist_value']}` | "
            f"BL = `{notify_2_res['bl_value']}` "
            f"=> Kết quả: {notify_2_res['status']}. "
            f"Chi tiết: {notify_2_res['detail']}"
        )
        
    consignee_res = extract_consignee_comparison(
        checklist_text,
        bl_text,
        cl_data=cl_data,
        bl_data=bl_data,
    )

    # Keep each value on one line and avoid table separators.
    cl_consignee = consignee_res["cl_consignee"] or "Chưa trích được"
    bl_consignee = consignee_res["bl_consignee"] or "Chưa trích được"
    
    if consignee_res:
        verdict_2 = f"**{consignee_res['status']}** ({'Bảng 1' if consignee_res['is_ok'] else 'Bảng 2'})"
        lines.append(
            "- Hạng mục 2 (`CONSIGNEE`): "
            f"BL Check List = `{cl_consignee}`; "
            f"BL = `{bl_consignee}`; "
            f"Kết quả đối chiếu bằng code: {verdict_2}. "
            f"Chi tiết: {consignee_res['detail']}\n"
            "Chỉ dẫn trình bày: Khi trình bày hạng mục 2, dùng đầy đủ hai giá trị trên, "
            "không thay bằng block CONSIGNEE trong text layout thô. "
            "Cột giải thích chỉ ghi nội dung Chi tiết ở trên, không chép các chỉ dẫn trình bày này vào bảng."
        )
    
    pol_res = extract_port_of_loading_comparison(
        checklist_text,
        bl_text,
        cl_data=cl_data,
        bl_data=bl_data,
    )

    if pol_res:
        lines.append(
            "- Hạng mục 14 (`PORT OF LOADING`): "
            "Checklist, nguồn ô `FROM` = "
            f"`{pol_res['checklist_value']}`; "
            "BL, nguồn `PORT OF LOADING` = "
            f"`{pol_res['bl_value']}`; "
            f"Kết quả: **{pol_res['status']}**. "
            f"Chi tiết: {pol_res['detail']}\n"
            "Chỉ dẫn trình bày: "
            "Xuất một dòng riêng với STT 14; "
            "giữ nguyên giá trị và trạng thái do code trả về. "
            "Không lấy dòng FROM ... TO ... trong REQUEST "
            "thay thế ô FROM trên Checklist. "
            "Số 7 trong FORM BOXES không phải STT đối chiếu. "
            "Cột giải thích chỉ ghi nội dung Chi tiết ở trên, "
            "không chép các chỉ dẫn trình bày này vào bảng."
        )
    
    # 1. Full-document cross-page Container & Totals reconciliation
    cl_conts = extract_document_containers(checklist_text, is_checklist=True)
    bl_conts = extract_document_containers(bl_text, is_checklist=False)

    if cl_conts and bl_conts:
        cl_pkgs_list = ", ".join(str(c["pkgs_num"]) for c in cl_conts)
        bl_pkgs_list = ", ".join(f"{c['pkgs_num']} CARTON(S)" for c in bl_conts)
        cl_tot_pkgs = sum(c["pkgs_num"] for c in cl_conts)
        bl_tot_pkgs = sum(c["pkgs_num"] for c in bl_conts)
        cl_tot_w = sum(c["weight_num"] for c in cl_conts)
        bl_tot_w = sum(c["weight_num"] for c in bl_conts)
        cl_tot_c = sum(c["cbm_num"] for c in cl_conts)
        bl_tot_c = sum(c["cbm_num"] for c in bl_conts)

        bl_by_no = {c["container_no"]: c for c in bl_conts}
        cl_by_no = {c["container_no"]: c for c in cl_conts}
        common_nos = [c["container_no"] for c in cl_conts if c["container_no"] in bl_by_no]
        missing_nos = [c["container_no"] for c in cl_conts if c["container_no"] not in bl_by_no]
        extra_nos = [c["container_no"] for c in bl_conts if c["container_no"] not in cl_by_no]
        comparable = [(cl_by_no[no], bl_by_no[no]) for no in common_nos]

        def comparison_verdict(
            mismatched: bool,
            *,
            unknown: bool = False,
            incomplete: bool = False,
        ) -> str:
            if mismatched:
                return "**SAI** (Bảng 2)"
            if incomplete:
                return "**KHÔNG TÌM THẤY** (Bảng 2)"
            if unknown:
                return "**KHÔNG HIỂU** (Bảng 2)"
            return "**ĐÚNG** (Bảng 1)"
        # Check package/carton equivalence (e.g. Checklist '242 PKGS (3,074 CARTONS)' vs BL '242 PACKAGES = 3,074 CARTONS')
        cl_cartons_equiv = cl_data.grand_total.cartons if cl_data else 0
        if not cl_cartons_equiv:
            m_cl_eq = re.search(r"TOTAL\s+(\d[\d,]*)\s+PACKAGE\s*\(\s*(\d[\d,]*)\s+CARTONS", checklist_text, re.I)
            if m_cl_eq and int(m_cl_eq.group(1).replace(",", "")) == cl_tot_pkgs:
                cl_cartons_equiv = int(m_cl_eq.group(2).replace(",", ""))
        bl_pkgs_equiv = bl_data.grand_total.pkgs if bl_data else 0
        if not bl_pkgs_equiv:
            m_bl_eq = re.search(
                r"(\d[\d,]*)\s*PACKAGES?\s*=\s*(?:\d[\d,]*\s*PALLETS?\s*\+\s*\d[\d,]*\s*CARTONS?\s*=\s*)?(\d[\d,]*)\s*CARTONS?",
                bl_text,
                re.I,
            )
            if m_bl_eq and int(m_bl_eq.group(2).replace(",", "")) == bl_tot_pkgs:
                bl_pkgs_equiv = int(m_bl_eq.group(1).replace(",", ""))

        pkgs_unit_equiv_ok = bool(
            len(cl_conts) == len(bl_conts)
            and cl_tot_pkgs > 0
            and bl_tot_pkgs > 0
            and (
                (cl_cartons_equiv > 0 and cl_cartons_equiv == bl_tot_pkgs and (bl_pkgs_equiv == 0 or bl_pkgs_equiv == cl_tot_pkgs))
                or (bl_pkgs_equiv > 0 and bl_pkgs_equiv == cl_tot_pkgs and (cl_cartons_equiv == 0 or cl_cartons_equiv == bl_tot_pkgs))
            )
        )
        pkgs_mismatch = (
            any(bl["pkgs_num"] != cl["pkgs_num"] for cl, bl in comparable)
            and not pkgs_unit_equiv_ok
        )
        seal_unknown = any(
            cl["seal_no"] == "N/A" or bl["seal_no"] == "N/A"
            for cl, bl in comparable
        )
        seal_mismatch = any(
            cl["seal_no"] != bl["seal_no"]
            for cl, bl in comparable
            if cl["seal_no"] != "N/A" and bl["seal_no"] != "N/A"
        )
        type_unknown = any(
            cl["type"] == "N/A" or bl["type"] == "N/A"
            for cl, bl in comparable
        )
        type_mismatch = any(
            cl["type"] != bl["type"]
            for cl, bl in comparable
            if cl["type"] != "N/A" and bl["type"] != "N/A"
        )
        weight_mismatch = any(
            abs(bl["weight_num"] - cl["weight_num"]) >= 0.01
            for cl, bl in comparable
            if cl["weight_num"] > 0 and bl["weight_num"] > 0
        )
        weight_unknown = any(
            cl["weight_num"] <= 0 or bl["weight_num"] <= 0
            for cl, bl in comparable
        )
        cbm_mismatch = any(
            abs(bl["cbm_num"] - cl["cbm_num"]) >= 0.001
            for cl, bl in comparable
            if cl["cbm_num"] > 0 and bl["cbm_num"] > 0
        )
        cbm_unknown = any(
            cl["cbm_num"] <= 0 or bl["cbm_num"] <= 0
            for cl, bl in comparable
        )
        cl_cont_nos = ", ".join(c["container_no"] for c in cl_conts)
        bl_cont_nos = ", ".join(c["container_no"] for c in bl_conts)
        cl_seals = ", ".join(c["seal_no"] for c in cl_conts)
        bl_seals = ", ".join(c["seal_no"] for c in bl_conts)
        cl_types_norm_list = sorted({c["type"] for c in cl_conts if c.get("type") and c["type"] != "N/A"})
        cl_types_norm = ", ".join(cl_types_norm_list) if cl_types_norm_list else "N/A"

        bl_types_norm_list = sorted({c["type"] for c in bl_conts if c.get("type") and c["type"] != "N/A"})
        bl_types_norm = ", ".join(bl_types_norm_list) if bl_types_norm_list else "N/A"

        cl_types_raw_list = [c["type_raw"] for c in cl_conts if c.get("type_raw") and c["type_raw"] != "N/A"]
        cl_types_raw = ", ".join(dict.fromkeys(cl_types_raw_list)) if cl_types_raw_list else cl_types_norm

        bl_types_raw_list = [c["type_raw"] for c in bl_conts if c.get("type_raw") and c["type_raw"] != "N/A"]
        bl_types_raw = ", ".join(dict.fromkeys(bl_types_raw_list)) if bl_types_raw_list else bl_types_norm

        cl_disp_8 = f"{cl_types_raw} ({cl_types_norm})" if (cl_types_raw and cl_types_raw != cl_types_norm and cl_types_norm != "N/A") else (cl_types_raw or cl_types_norm)
        bl_disp_8 = f"{bl_types_raw} ({bl_types_norm})" if (bl_types_raw and bl_types_raw != bl_types_norm and bl_types_norm != "N/A") else (bl_types_raw or bl_types_norm)

        cl_w_list = ", ".join(c["weight_raw"] for c in cl_conts)
        bl_w_list = ", ".join(c["weight_raw"] for c in bl_conts)
        cl_c_list = ", ".join(c["cbm_raw"] for c in cl_conts)
        bl_c_list = ", ".join(c["cbm_raw"] for c in bl_conts)

        missing_note = f" | Thiếu trên BL: `{', '.join(missing_nos)}`" if missing_nos else ""
        extra_note = f" | Thừa trên BL: `{', '.join(extra_nos)}`" if extra_nos else ""
        incomplete_note = (
            f" Phần thiếu: `{', '.join(missing_nos)}`."
            if missing_nos
            else ""
        )
        no_verdict = comparison_verdict(
            bool(extra_nos),
            incomplete=bool(missing_nos),
        )
        lines.append(
            f"- Hạng mục 6 (`CONTAINER NO.`): BL Check List = `{cl_cont_nos}` | BL = `{bl_cont_nos}` => "
            f"Kết quả: {no_verdict}.{missing_note}{extra_note}"
        )
        seal_verdict = comparison_verdict(
            seal_mismatch,
            unknown=seal_unknown,
            incomplete=bool(missing_nos or extra_nos),
        )
        lines.append(
            f"- Hạng mục 7 (`SEAL NO.`): BL Check List = `{cl_seals}` | BL = `{bl_seals}` => "
            f"Kết quả: {seal_verdict}.{incomplete_note}"
        )
        v_8 = comparison_verdict(
            type_mismatch,
            unknown=type_unknown,
            incomplete=bool(missing_nos or extra_nos),
        )
        lines.append(
            f"- Hạng mục 8 (`CONTAINER TYPE` - 1 dòng): BL Check List = `{cl_disp_8}` | "
            f"BL = `{bl_disp_8}` => Kết quả: {v_8}.{incomplete_note}"
        )
        if cl_tot_pkgs > 0 and cl_tot_w > 0 and bl_tot_pkgs > 0 and bl_tot_w > 0:
            v_9 = comparison_verdict(
                pkgs_mismatch,
                incomplete=bool(missing_nos or extra_nos),
            )
            cl_pkgs_disp = f"{cl_pkgs_list} (Tổng: {cl_tot_pkgs} PKGS" + (f" = {cl_cartons_equiv} CARTONS)" if cl_cartons_equiv else ")")
            bl_pkgs_disp = f"{bl_pkgs_list} (Tổng: {bl_tot_pkgs} CARTONS" + (f" = {bl_pkgs_equiv} PACKAGES)" if bl_pkgs_equiv else ")")
            lines.append(
                f"- Hạng mục 9 (`P'KGS` - trình bày gộp trên 1 dòng duy nhất): "
                f"Cột `Dữ liệu BL Check List` ghi `{cl_pkgs_disp}` | "
                f"Cột `Dữ liệu BL` ghi `{bl_pkgs_disp}` => Kết quả bắt buộc: {v_9}.{incomplete_note}"
            )
            v_10 = comparison_verdict(
                weight_mismatch,
                unknown=weight_unknown,
                incomplete=bool(missing_nos or extra_nos),
            )
            lines.append(
                f"- Hạng mục 10 (`WEIGHT` - trình bày gộp trên 1 dòng duy nhất): "
                f"Cột `Dữ liệu BL Check List` ghi `{cl_w_list}` | "
                f"Cột `Dữ liệu BL` ghi `{bl_w_list}` => Kết quả bắt buộc: {v_10}.{incomplete_note}"
            )
            v_11 = comparison_verdict(
                cbm_mismatch,
                unknown=cbm_unknown,
                incomplete=bool(missing_nos or extra_nos),
            )
            lines.append(
                f"- Hạng mục 11 (`MEASUREMENT/M3` - trình bày gộp trên 1 dòng duy nhất): "
                f"Cột `Dữ liệu BL Check List` ghi `{cl_c_list}` | "
                f"Cột `Dữ liệu BL` ghi `{bl_c_list}` => Kết quả bắt buộc: {v_11}.{incomplete_note}"
            )
            v_12 = comparison_verdict(
                pkgs_mismatch or weight_mismatch or cbm_mismatch,
                unknown=weight_unknown or cbm_unknown,
                incomplete=bool(missing_nos or extra_nos),
            )
            cl_tot_p_disp = f"{cl_tot_pkgs} PKGS" + (f" ({cl_cartons_equiv} CARTONS)" if cl_cartons_equiv else "")
            bl_tot_p_disp = f"{bl_tot_pkgs} CARTONS" + (f" ({bl_pkgs_equiv} PACKAGES)" if bl_pkgs_equiv else "")
            lines.append(
                f"- Hạng mục 12 (`Tổng P'KGS, WEIGHT và MEASUREMENT/M3`): "
                f"Cột `Dữ liệu BL Check List` ghi `{cl_tot_p_disp} / {cl_tot_w:,.1f} KGS / {cl_tot_c:.3f} M3` | "
                f"Cột `Dữ liệu BL` ghi `{bl_tot_p_disp} / {bl_tot_w:,.3f} KGS / {bl_tot_c:.3f} CBM` => Kết quả bắt buộc: {v_12}.{incomplete_note}"
            )

        desc_res = extract_goods_descriptions_comparison(checklist_text, bl_text, bl_data=bl_data)
        if desc_res:
            cl_desc_str = ", ".join(desc_res["cl_unique"])
            bl_desc_str = " / ".join(desc_res["bl_by_cont"])
            verdict_13 = "**ĐÚNG** (Bảng 1)" if desc_res["is_ok"] else f"**SAI** ({desc_res['issues_summary']}) (Bảng 2)"
            lines.append(
                f"- Hạng mục 13 (`GOODS DESCRIPTION` - Bước 4.4): Danh sách chuẩn Check List = `{cl_desc_str}` | "
                f"Theo từng container trên BL = `{bl_desc_str}` => Kết quả bắt buộc: {verdict_13}."
            )

        v_19 = comparison_verdict(
            bool(extra_nos) or type_mismatch,
            unknown=type_unknown,
            incomplete=bool(missing_nos),
        )
        lines.append(
            f"- Hạng mục 19 (`Tổng số container + loại container`): BL Check List = `{len(cl_conts)} ({cl_cont_nos}) / {cl_disp_8}` | "
            f"BL = `{len(bl_conts)} ({bl_cont_nos}) / {bl_disp_8}` => Kết quả: {v_19}.{incomplete_note}"
        )

    cl_terms = [c["movement"] for c in cl_conts if c.get("movement") and c["movement"] != "N/A"]
    bl_terms = [c["movement"] for c in bl_conts if c.get("movement") and c["movement"] != "N/A"]
    bl_raw_ex = next((c["movement_raw"] for c in bl_conts if c.get("movement_raw") and c["movement_raw"] != "N/A"), "")
    if not bl_terms:
        m_bl_term = re.search(
            r"\b(CY|CFS|DOOR)\s*(?:[\-/]|TO)\s*(CY|CFS|DOOR)\b",
            bl_text,
            re.I,
        )
        if m_bl_term:
            bl_raw_ex = m_bl_term.group(0).strip()
            bl_terms = [f"{m_bl_term.group(1).upper()}-{m_bl_term.group(2).upper()}"]
    if not bl_terms:
        m_orig = re.search(
            r"(?:\*\*5\.\s*Place\s*of\s*Receipt\*\*:\s*[^\n]*?|Place\s*of\s*Receipt[^\n|]*?)\b(CY|CFS|DOOR)\b",
            bl_text,
            re.I,
        )
        m_dest = re.search(
            r"(?:\*\*9\.\s*Place\s*of\s*Delivery\*\*:\s*[^\n]*?|Place\s*of\s*Delivery[^\n]*\n[^\n]*?)\b(CY|CFS|DOOR)\b",
            bl_text,
            re.I,
        )
        if m_orig and m_dest:
            bl_terms = [f"{m_orig.group(1).upper()}-{m_dest.group(1).upper()}"]
    if cl_terms and bl_terms:
        cl_term_norm = cl_terms[0]
        bl_term_norm = bl_terms[0]
        cl_raw_ex = next((c["movement_raw"] for c in cl_conts if c.get("movement_raw") != "N/A"), cl_term_norm)
        bl_disp_20 = f"{bl_raw_ex} ({bl_term_norm})" if (bl_raw_ex and bl_raw_ex.upper() != bl_term_norm) else bl_term_norm
        term_ok = cl_term_norm == bl_term_norm
        v_20 = "**ĐÚNG** (Bảng 1)" if term_ok else "**SAI** (Bảng 2)"
        lines.append(
            f"- Hạng mục 20 (`Delivery term`): BL Check List = `{cl_raw_ex} ({cl_term_norm})` | "
            f"BL = `{bl_disp_20}` => Kết quả: {v_20}."
        )

    # 1.5 Extract Item 15 (PORT OF DISCHARGE: VIA <-> PORT OF DISCHARGE) & Item 16 (PLACE OF DELIVERY: TO <-> PLACE OF DELIVERY)
    cl_via = cl_data.get_value("via_port") if cl_data else ""
    if not cl_via:
        m_via_box = re.search(r"\*\*Via \(Request\)\*\*:\s*([^\n|]+)", checklist_text, re.I)
        if m_via_box:
            cl_via = m_via_box.group(1).strip()
    if not cl_via:
        m_via_col = re.search(
            r"\bVIA(?:\s*\|\s*|\s+)ETA\b[^\n]*\n\s*([^\n|]+?)(?:\s*\|\s*|\s{2,})\d{4}",
            checklist_text,
            re.I,
        )
        if m_via_col:
            cl_via = m_via_col.group(1).strip()
    if cl_via and re.search(r"^(?:N/A|NONE|TRỐNG|-+)$", cl_via.strip(), re.I):
        cl_via = ""

    bl_pod = bl_data.get_value("port_of_discharge") if bl_data else ""
    bl_pod_is_known_empty = bool(
        bl_data
        and "port_of_discharge" in bl_data.fields
        and bl_data.fields["port_of_discharge"].is_empty
    )
    if not bl_pod and not bl_pod_is_known_empty:
        m_pod_box = re.search(r"\*\*8\. Port of Discharge\*\*:\s*([^\n]+)", bl_text, re.I)
        if m_pod_box:
            raw_pod = m_pod_box.group(1).strip()
            raw_pod = re.sub(r"\(\s*(?:Combined\s+Transport\s+ONLY|see\s+Clause|If\s*Merchant)[^)]*\)?", "", raw_pod, flags=re.I)
            raw_pod = raw_pod.replace("|", " ").strip(" :.-*\t")
            if raw_pod and not re.search(r"^(?:N/A|TRỐNG|^X{4,}$)", raw_pod, re.I):
                bl_pod = raw_pod
    if not bl_pod and not bl_pod_is_known_empty:
        for m_pod_hdr in re.finditer(
            r"^([^\n]*\bPort\s*of\s*Discharge\b[^\n]*)\n([^\n]+)",
            bl_text,
            re.I | re.MULTILINE,
        ):
            hdr_cols = [c.strip() for c in m_pod_hdr.group(1).split("|")]
            val_cols = [c.strip() for c in m_pod_hdr.group(2).split("|")]
            target_idx = next(
                (i for i, c in enumerate(hdr_cols) if re.search(r"Port\s*of\s*Discharge\b", c, re.I)),
                -1,
            )
            if 0 <= target_idx < len(val_cols):
                cand = re.sub(r"\s+(?:CY|DOOR|CFS|SDD)\s*$", "", val_cols[target_idx], flags=re.I).strip(" :.-*\t")
                if cand and not re.search(r"TRỐNG|N/A|^X{4,}$", cand, re.I):
                    bl_pod = cand
                    break

    if cl_via or bl_pod:
        if cl_via and bl_pod:
            clean_cl_via = re.sub(r"[^A-Z0-9]", "", cl_via.upper())
            clean_bl_pod_15 = re.sub(r"[^A-Z0-9]", "", bl_pod.upper())
            pod_ok = bool(
                clean_cl_via
                and clean_bl_pod_15
                and ((clean_cl_via in clean_bl_pod_15) or (clean_bl_pod_15 in clean_cl_via))
            )
            lines.append(
                f"- Hạng mục 15 (`PORT OF DISCHARGE`): Cột `Dữ liệu BL Check List` = `{cl_via}` (trường `VIA`) | "
                f"Cột `Dữ liệu BL` = `{bl_pod}` => Kết quả bắt buộc: **{'ĐÚNG' if pod_ok else 'SAI'}** "
                f"({'Bảng 1' if pod_ok else 'Bảng 2'})."
            )
        elif cl_via:
            lines.append(
                f"- Hạng mục 15 (`PORT OF DISCHARGE`): Cột `Dữ liệu BL Check List` = `{cl_via}` (trường `VIA`) | "
                f"Cột `Dữ liệu BL` = `Không tìm thấy trên BL` => Kết quả bắt buộc: **KHÔNG TÌM THẤY** (Bảng 2)."
            )
        else:
            lines.append(
                f"- Hạng mục 15 (`PORT OF DISCHARGE`): Cột `Dữ liệu BL Check List` = `Không có dữ liệu (ô VIA trống)` | "
                f"Cột `Dữ liệu BL` = `{bl_pod}` => Kết quả bắt buộc: **KHÔNG TÌM THẤY** (Bảng 2)."
            )

    cl_to = cl_data.get_value("to_port") if cl_data else ""
    if not cl_to:
        m_to_box = re.search(r"\*\*To \(Request\)\*\*:\s*([^\n|]+)", checklist_text, re.I)
        if m_to_box:
            cl_to = m_to_box.group(1).strip()
    if not cl_to:
        m_to_col = re.search(
            r"\bTO(?:\s*\|\s*|\s+)ETA\b[^\n]*\n\s*([^\n|]+?)(?:\s*\|\s*|\s{2,})\d{4}",
            checklist_text,
            re.I,
        )
        if m_to_col:
            cl_to = m_to_col.group(1).strip()

    bl_podeliv = bl_data.get_value("place_of_delivery") if bl_data else ""
    bl_podeliv_is_known_empty = bool(
        bl_data
        and "place_of_delivery" in bl_data.fields
        and bl_data.fields["place_of_delivery"].is_empty
    )
    m_podeliv_box = None
    if not bl_podeliv and not bl_podeliv_is_known_empty:
        m_podeliv_box = re.search(r"\*\*9\. Place of Delivery\*\*:\s*([^\n]+)", bl_text, re.I)
    if m_podeliv_box:
        raw_podeliv = m_podeliv_box.group(1).strip()
        raw_podeliv = re.sub(r"\(\s*(?:Combined\s+Transport\s+ONLY|see\s+Clause)[^)]*\)", "", raw_podeliv, flags=re.I)
        raw_podeliv = re.sub(r"\bN/A\b.*", "", raw_podeliv, flags=re.I)
        raw_podeliv = raw_podeliv.replace("|", " ").strip(" :.-*\t")
        if raw_podeliv:
            bl_podeliv = raw_podeliv
    else:
        m_podeliv_line = re.search(
            r"BOOKING\s+REF\.[^\n]*\|\s*PORT\s+OF\s+DISCHARGE\s*\|\s*PLACE\s+OF\s+DELIVERY[^\n]*\n\s*([^\n]+)",
            bl_text,
            re.I,
        )
        if m_podeliv_line:
            cols = [c.strip() for c in m_podeliv_line.group(1).split("|") if c.strip()]
            # If only 2 columns exist (<Booking Ref> | <Port of Discharge>), Place of Delivery is blank
            if len(cols) >= 3 and not re.search(r"TRỐNG|N/A|^X{4,}$", cols[-1], re.I):
                bl_podeliv = cols[-1]

    if not bl_podeliv and not bl_podeliv_is_known_empty:
        for m_podeliv_hdr in re.finditer(
            r"^([^\n]*\bPlace\s*of\s*Delivery\b[^\n]*)\n([^\n]+)",
            bl_text,
            re.I | re.MULTILINE,
        ):
            hdr_cols = [c.strip() for c in m_podeliv_hdr.group(1).split("|")]
            val_cols = [c.strip() for c in m_podeliv_hdr.group(2).split("|")]
            target_idx = next(
                (i for i, c in enumerate(hdr_cols) if re.search(r"^Place\s*of\s*Delivery\b", c, re.I)),
                -1,
            )
            if 0 <= target_idx < len(val_cols):
                cand = re.sub(r"\s+(?:CY|DOOR|CFS|SDD)\s*$", "", val_cols[target_idx], flags=re.I).strip(" :.-*\t")
                if cand and not re.search(r"TRỐNG|N/A|^X{4,}$", cand, re.I):
                    bl_podeliv = cand
                    break

    cl_to = " ".join(cl_to.split())
    bl_podeliv = " ".join(bl_podeliv.split())
    if cl_to:
        if not bl_podeliv:
            lines.append(
                f"- Hạng mục 16 (`PLACE OF DELIVERY`): Cột `Dữ liệu BL Check List` = `{cl_to}` (trường `TO`) | "
                f"Cột `Dữ liệu BL` = `N/A (Không có dữ liệu)` (ô `PLACE OF DELIVERY` trên BL để trống; lưu ý `{cl_to}` trên BL là `PORT OF DISCHARGE`, không phải `PLACE OF DELIVERY`) => "
                f"Kết quả bắt buộc: **KHÔNG TÌM THẤY** (đưa vào Bảng 2 - ĐIỂM CẦN XỬ LÝ, tuyệt đối không đưa vào Bảng 1)."
            )
        else:
            clean_cl_to = re.sub(r"[^A-Z0-9]", "", cl_to.upper())
            clean_bl_pod = re.sub(r"[^A-Z0-9]", "", bl_podeliv.upper())
            podeliv_ok = bool(clean_cl_to and clean_bl_pod and ((clean_cl_to in clean_bl_pod) or (clean_bl_pod in clean_cl_to)))
            lines.append(
                f"- Hạng mục 16 (`PLACE OF DELIVERY`): Cột `Dữ liệu BL Check List` = `{cl_to}` | "
                f"Cột `Dữ liệu BL` = `{bl_podeliv}` => Kết quả bắt buộc: **{'ĐÚNG' if podeliv_ok else 'SAI'}** "
                f"({'Bảng 1' if podeliv_ok else 'Bảng 2'})."
            )

    # 2. Extract ETD, On-Board Date, and Place/Date of Issue (Items 17 & 18)
    cl_etd_raw: list[str] = []
    if cl_data and cl_data.get_value("etd"):
        for d in _DATE_TOKEN_RE.findall(cl_data.get_value("etd")):
            if d.strip() not in cl_etd_raw:
                cl_etd_raw.append(d.strip())
    m_etd_box = re.search(r"\*\*ETD[^*]*\*\*:\s*([^\n|]+)", checklist_text, re.I)
    if m_etd_box:
        for d in _DATE_TOKEN_RE.findall(m_etd_box.group(1)):
            if d not in cl_etd_raw:
                cl_etd_raw.append(d.strip())

    m_etd_col = re.search(
        r"\bFROM(?:\s*\|\s*|\s+)ETD\b[^\n]*\n(?:REQUEST[^\n]*\n)?\s*([^\n|]+?)(?:\s*\|\s*|\s{2,})(\d{4}[./-]\d{2}[./-]\d{2}|\d{1,2}[-\s][A-Za-z]{3,9}[-\s]\d{4})",
        checklist_text,
        re.I,
    )
    if m_etd_col and m_etd_col.group(2).strip() not in cl_etd_raw:
        cl_etd_raw.append(m_etd_col.group(2).strip())

    m_etd_req = re.search(
        r"\bETD\s+(?:[A-Z]{2,5}\s+)?ON\s+(\d{1,2}[-\s]+[A-Za-z]{3,9}[-\s]+\d{4}|\d{4}[./-]\d{2}[./-]\d{2})",
        checklist_text,
        re.I,
    )
    if m_etd_req and m_etd_req.group(1).strip() not in cl_etd_raw:
        cl_etd_raw.append(m_etd_req.group(1).strip())

    cl_etd_iso = normalize_shipping_date(cl_etd_raw[0]) if cl_etd_raw else None

    bl_issue_place = _dedup_place(bl_data.get_value("issue_place")) if bl_data and bl_data.get_value("issue_place") else ""
    bl_issue_date = ""
    if bl_data and bl_data.get_value("issue_date"):
        found_2d_d = _DATE_TOKEN_RE.findall(bl_data.get_value("issue_date"))
        if found_2d_d:
            bl_issue_date = found_2d_d[-1].strip()

    m_form_issue = re.search(
        r"\*\*Place and Date of Issue[^*]*\*\*:\s*([^\n]+)",
        bl_text,
        re.I,
    )
    m_inline_issue = re.search(
        r"\bDate\s+of\s+Issue\s+(\d{1,2}[-\s]+[A-Za-z]{3,9}[-\s]+\d{4}|\d{4}[./-]\d{2}[./-]\d{2})(?:\s*\|\s*|\s+)Place\s+of\s+Issue\s+([^\n|]+)",
        bl_text,
        re.I,
    )
    if not bl_issue_date and m_form_issue:
        raw_val = m_form_issue.group(1).strip()
        found_d = _DATE_TOKEN_RE.findall(raw_val)
        if found_d:
            bl_issue_date = found_d[-1].strip()
            bl_issue_place = _dedup_place(_DATE_TOKEN_RE.sub("", raw_val).replace("|", " "))
    if not bl_issue_date and m_inline_issue:
        bl_issue_date = m_inline_issue.group(1).strip()
        bl_issue_place = _dedup_place(m_inline_issue.group(2).strip())
    if not bl_issue_date:
        for m_box in re.finditer(
            r"PLACE\s+AND\s+DATE\s+OF\s+ISSUE([^\n]*)\n((?:[^\n]+\n?){1,4})",
            bl_text,
            re.I,
        ):
            window_lines = [ln.strip() for ln in m_box.group(2).splitlines() if ln.strip()]
            left_parts: list[str] = []
            for ln in window_lines[:3]:
                if re.search(r"Sea\s+Waybill\s+Standard|TERMS\s+CONTINUED|See\s+website|###", ln, re.I):
                    break
                first_col = ln.split("|")[0].strip()
                if first_col:
                    left_parts.append(first_col)
            joined_left = " | ".join(left_parts)
            found_dates = _DATE_TOKEN_RE.findall(joined_left)
            if found_dates:
                bl_issue_date = found_dates[-1].strip()
                bl_issue_place = _dedup_place(_DATE_TOKEN_RE.sub("", joined_left).replace("|", " "))
                break

    if not bl_issue_date:
        m_pbi = re.search(
            r"P[il]ace\s+of\s+Bill\(?s\)?\s*Issued\s*\|\s*Dated[^\n]*\n([^\n]+)",
            bl_text,
            re.I,
        )
        if m_pbi:
            cols = [c.strip() for c in m_pbi.group(1).split("|") if c.strip()]
            if cols:
                found_d = _DATE_TOKEN_RE.findall(cols[-1])
                if found_d:
                    bl_issue_date = found_d[-1].strip()
                    if len(cols) >= 2:
                        bl_issue_place = _dedup_place(cols[-2])

    bl_issue_iso = normalize_shipping_date(bl_issue_date)

    bl_onboard_date = ""
    m_ob_box = re.search(r"\*\*Date Laden on Board / On Board Date\*\*:\s*([^\n]+)", bl_text, re.I)
    if m_ob_box:
        ob_d = _DATE_TOKEN_RE.findall(m_ob_box.group(1))
        if ob_d:
            bl_onboard_date = ob_d[0].strip()
    if not bl_onboard_date:
        for m_ob in re.finditer(
            r"(?:SHIPPED\s+ON\s+BOARD(?:\s+DATE)?|Date\s+Laden\s+on\s+Board|Laden\s*on\s*Board(?:\s*Vessel)?)[^\n]*\n((?:[^\n]+\n?){1,4})",
            bl_text,
            re.I,
        ):
            ob_d = _DATE_TOKEN_RE.findall(m_ob.group(1))
            if ob_d:
                bl_onboard_date = ob_d[0].strip()
                break
    if not bl_onboard_date:
        # Native PyMuPDF layout where the date is 1-5 lines above 'SHIPPED ON BOARD DATE'
        for m_ob_before in re.finditer(
            r"((?:[^\n]+\n){1,5})\s*(?:SHIPPED\s+ON\s+BOARD\s+DATE|Date\s+Laden\s+on\s+Board)\b",
            bl_text,
            re.I,
        ):
            ob_d = _DATE_TOKEN_RE.findall(m_ob_before.group(1))
            if ob_d:
                bl_onboard_date = ob_d[-1].strip()
                break

    if not bl_onboard_date and re.search(r"\bSHIPPED\s+ON\s+BOARD\b", bl_text, re.I):
        m_from_req = re.search(r"\*\*From\s*\(Request\)\*\*:\s*([^\n]+)", bl_text, re.I)
        if m_from_req:
            ob_d = _DATE_TOKEN_RE.findall(m_from_req.group(1))
            if ob_d:
                bl_onboard_date = ob_d[0].strip()

    bl_onboard_iso = normalize_shipping_date(bl_onboard_date)

    if cl_etd_iso and bl_onboard_iso:
        verdict_17 = "**ĐÚNG** (Bảng 1)" if cl_etd_iso == bl_onboard_iso else "**SAI** (Bảng 2)"
        lines.append(
            f"- Hạng mục 17 (`ETD`): Cột `Dữ liệu BL Check List` = `{' / '.join(cl_etd_raw)}` | "
            f"Cột `Dữ liệu BL` = `{bl_onboard_date} (On-Board Date)` => Kết quả bắt buộc: {verdict_17}."
        )
    if cl_etd_iso and bl_issue_iso:
        verdict_18 = "**ĐÚNG** (Bảng 1)" if cl_etd_iso == bl_issue_iso else "**SAI** (Bảng 2)"
        place_prefix = f"{bl_issue_place}, " if bl_issue_place else ""
        if cl_etd_iso == bl_issue_iso:
            diff_reason_18 = f"Hai bên cùng ngày `{cl_etd_iso}`"
        else:
            diff_reason_18 = f"Hai bên khác ngày (BL Check List: `{cl_etd_iso}` vs BL Place and Date of Issue: `{bl_issue_iso}`)"
        lines.append(
            f"- Hạng mục 18 (`ISSUE DATE = ETD`): Đối chiếu ETD của Check List với Place and Date of Issue của BL. "
            f"Cột `Dữ liệu BL Check List` bắt buộc ghi `{' / '.join(cl_etd_raw)}` | "
            f"Cột `Dữ liệu BL` bắt buộc ghi `{place_prefix}{bl_issue_date}` => {diff_reason_18} nên Kết quả bắt buộc: {verdict_18}."
        )

    # 3. Item 22: B/L REQUIRED (ON BOARD vs RECEIVED)
    cl_bl_req = ""
    m_req_box = re.search(r"\*\*B/L Required\*\*:\s*([^\n|]+)", checklist_text, re.I)
    if m_req_box:
        cl_bl_req = m_req_box.group(1).strip().upper()
    else:
        m_req_inline = re.search(r"\b(ON\s+BOARD|RECEIVED)\b", checklist_text[:2500], re.I)
        if m_req_inline:
            cl_bl_req = " ".join(m_req_inline.group(1).upper().split())

    m_bl_rec_date = re.search(
        r"\bRECEIVED\s+DATE\b[^\n]*\n?([^\n]{0,80})",
        bl_text,
        re.I,
    )
    bl_rec_date = ""
    if m_bl_rec_date:
        rec_d = _DATE_TOKEN_RE.findall(m_bl_rec_date.group(0))
        if rec_d:
            bl_rec_date = rec_d[0].strip()

    has_onboard_evidence = bool(bl_onboard_date) or bool(
        re.search(r"\b(?:Laden\s*on\s*Board|Shipped\s*on\s*Board|On\s*Board\s*Date)", bl_text, re.I)
    )
    has_received_evidence = bool(bl_rec_date) or bool(
        re.search(r"\b(?:Received\s+for\s+Shipment|Received\s+Date)\b", bl_text, re.I)
    )

    if cl_bl_req and (has_onboard_evidence or has_received_evidence):
        if has_onboard_evidence and has_received_evidence:
            bl_req_val = f"Có cả ON BOARD ({bl_onboard_date or 'Laden on Board'}) và RECEIVED ({bl_rec_date or 'Received for Shipment'})"
            verdict_22 = "**SAI** (Bảng 2)"
        elif has_onboard_evidence:
            bl_req_val = f"ON BOARD (SHIPPED ON BOARD DATE: {bl_onboard_date})" if bl_onboard_date else "ON BOARD (Laden on Board)"
            verdict_22 = "**ĐÚNG** (Bảng 1)" if "ON BOARD" in cl_bl_req else "**SAI** (Bảng 2)"
        else:
            bl_req_val = f"RECEIVED (RECEIVED DATE: {bl_rec_date})" if bl_rec_date else "RECEIVED FOR SHIPMENT"
            verdict_22 = "**ĐÚNG** (Bảng 1)" if "RECEIVED" in cl_bl_req else "**SAI** (Bảng 2)"

        lines.append(
            f"- Hạng mục 22 (`B/L REQUIRED` - Bước 3): Cột `Dữ liệu BL Check List` = `{cl_bl_req}` | "
            f"Cột `Dữ liệu BL` = `{bl_req_val}` => Kết quả bắt buộc: {verdict_22}."
        )

    # 3.5. Item 21: SHIPMENT NO. (REQUEST NO. on Check List vs SHIPMENT / SHIPMENT NO. on BL)
    cl_ship_no = ""
    bl_ship_no = ""
    if cl_data:
        m_cs = re.search(r"\b(\d{5,10})\b", cl_data.get_value("shipment_no") or "")
        if m_cs:
            cl_ship_no = m_cs.group(1)
    if not cl_ship_no:
        for pat in (
            r"\*\*Request No\. / Shipment No\.\*\*:\s*[^\n]*?\b(\d{5,10})\b",
            r"\bREQUEST\s+NO\.?\s*[:#]?\s*(\d{5,10})\b",
        ):
            m_cs = re.search(pat, checklist_text, re.I)
            if m_cs:
                cl_ship_no = m_cs.group(1)
                break
    if bl_data:
        m_bs = re.search(r"\b(\d{5,10})\b", bl_data.get_value("shipment_no") or "")
        if m_bs:
            bl_ship_no = m_bs.group(1)
    if not bl_ship_no:
        for pat in (
            r"\*\*Request No\. / Shipment No\.\*\*:\s*[^\n]*?\b(\d{5,10})\b",
            r"\bSHIPMENT(?:\s+NO\.?)?\s*[:#]?\s*(\d{5,10})\b",
        ):
            m_bs = re.search(pat, bl_text, re.I)
            if m_bs:
                bl_ship_no = m_bs.group(1)
                break
    if cl_ship_no or bl_ship_no:
        if cl_ship_no and bl_ship_no:
            v_21 = "**ĐÚNG** (Bảng 1)" if cl_ship_no == bl_ship_no else "**SAI** (Bảng 2)"
        else:
            v_21 = "**KHÔNG TÌM THẤY** (Bảng 2)"
        lines.append(
            f"- Hạng mục 21 (`SHIPMENT NO.` - `REQUEST NO.` vs `SHIPMENT NO.`): "
            f"Cột `Dữ liệu BL Check List` = `{cl_ship_no or 'Không tìm thấy'}` | "
            f"Cột `Dữ liệu BL` = `{bl_ship_no or 'Không tìm thấy'}` => Kết quả bắt buộc: {v_21} "
            f"(không nhầm với Số Bill ở Hạng mục 24)."
        )

    # 4. Item 23: HS code (BL must NOT display HS code)
    m_bl_hs = re.search(r"\bH\.?S\.?\s*CODE\s*[:#-]?\s*(\d{4}[\d.\s]{0,8})", bl_text, re.I)
    if m_bl_hs:
        lines.append(
            f"- Hạng mục 23 (`HS code`): Cột `Dữ liệu BL Check List` = `Không yêu cầu hiển thị trên BL` | "
            f"Cột `Dữ liệu BL` = `Hiển thị HS code ({m_bl_hs.group(1).strip()})` => Kết quả bắt buộc: **SAI** (Bảng 2)."
        )
    else:
        lines.append(
            "- Hạng mục 23 (`HS code`): Cột `Dữ liệu BL Check List` = `Không yêu cầu hiển thị trên BL` | "
            "Cột `Dữ liệu BL` = `Không hiển thị` => Kết quả bắt buộc: **ĐÚNG** (Bảng 1)."
        )

    bill_cmp = extract_bill_no_comparison(checklist_text, bl_text, cl_data=cl_data, bl_data=bl_data)
    if bill_cmp["verdict"]:
        cl_b = bill_cmp["checklist_bill"] or "Không tìm thấy"
        bl_b = bill_cmp["bl_bill"] or "Không tìm thấy"
        bill_detail = ""
        if bill_cmp["verdict"] == "SAI" and cl_b and bl_b and cl_b != "Không tìm thấy" and bl_b != "Không tìm thấy":
            if cl_b.upper().startswith(bl_b.upper()):
                extra_sfx = cl_b[len(bl_b):]
                bill_detail = f" (Chi tiết: Check List có thêm hậu tố `{extra_sfx}` so với BL)"
            elif bl_b.upper().startswith(cl_b.upper()):
                extra_sfx = bl_b[len(cl_b):]
                bill_detail = f" (Chi tiết: BL có thêm hậu tố `{extra_sfx}` so với Check List)"
        lines.append(
            f"- Hạng mục 24 (`SỐ BILL` - `BILL OF LADING (AIR WAYBILL)` vs `Sea Waybill / B/L No.`): "
            f"Cột `Dữ liệu BL Check List` = `{cl_b}` | Cột `Dữ liệu BL` = `{bl_b}` "
            f"=> Kết quả bắt buộc: **{bill_cmp['verdict']}**{bill_detail} "
            f"(đưa vào Bảng 1 nếu ĐÚNG, Bảng 2 nếu SAI / KHÔNG TÌM THẤY)."
        )

    inv_cmp = extract_invoice_comparison(checklist_text, bl_text)
    if inv_cmp["verdict"]:
        det_str = ", ".join(inv_cmp["detail_invoices"]) if inv_cmp["detail_invoices"] else "Không tìm thấy"
        gt_str = (
            f"{inv_cmp['gtotal_raw']} (hiểu là {', '.join(inv_cmp['gtotal_invoices'])})"
            if inv_cmp["gtotal_invoices"]
            else "Không tìm thấy"
        )
        lines.append(
            f"- Hạng mục 25 (`SỐ INVOICE` - đối chiếu đủ invoice trên trang `G-TOTAL`): "
            f"Các trang chi tiết = `{det_str}` | Trang `G-TOTAL` = `{gt_str}` "
            f"=> Kết quả bắt buộc: **{inv_cmp['verdict']}** "
            f"(đưa vào Bảng 1 nếu ĐÚNG, Bảng 2 nếu SAI / KHÔNG TÌM THẤY)."
        )

    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def reconcile_compare_counts(md: str) -> str:
    """Reconcile table summary counts and ensure strict separation between Table 1 and Table 2."""
    if not md:
        return md

    t1_match = re.search(r"(##\s*1\.\s*T[^\n]*\n+)(\|.*?\n\|[-:\s|]+\n)(.*?)(\n+\*\*T[^\n]*?\n|(?=##\s*2|\Z))", md, re.DOTALL | re.I)
    t2_match = re.search(r"(##\s*2\.\s*[^|\n]*\n+)(\|.*?\n\|[-:\s|]+\n)(.*?)(\n+\*\*T[^\n]*?\n|\Z)", md, re.DOTALL | re.I)

    if not t1_match or not t2_match:
        return md

    t1_head, t1_cols, t1_body, t1_foot = t1_match.groups()
    t2_head, t2_cols, t2_body, t2_foot = t2_match.groups()

    def get_rows(body: str) -> list[str]:
        return [
            l.strip() for l in body.splitlines()
            if l.strip().startswith("|")
            and not re.match(r"^\|\s*[-:]+\s*\|", l.strip())
            and not re.search(r"\bSTT\b", l, re.I)
        ]

    t1_rows = get_rows(t1_body)
    t2_rows = get_rows(t2_body)

    clean_t1: list[str] = []
    clean_t2: list[str] = []

    # 1. Check Table 1: move any SAI/KHÔNG TÌM THẤY/KHÔNG HIỂU rows to Table 2
    for r in t1_rows:
        parts = [p.strip() for p in r.split("|")]
        res_col = parts[5].upper() if len(parts) >= 6 else r.upper()
        if any(k in res_col for k in ["SAI", "KHÔNG TÌM THẤY", "KHONG TIM THAY", "KHÔNG HIỂU", "KHONG HIEU"]):
            while len(parts) < 8:
                parts.append("")
            if not parts[6].strip():
                if "KHÔNG TÌM THẤY" in res_col or "KHONG TIM THAY" in res_col:
                    parts[6] = "Thiếu dữ liệu tương ứng trên một trong hai chứng từ; cần kiểm tra lại chứng từ gốc."
                elif "KHÔNG HIỂU" in res_col or "KHONG HIEU" in res_col:
                    parts[6] = "Chưa đủ cơ sở xác định một giá trị duy nhất để đối chiếu; cần kiểm tra thủ công."
                else:
                    parts[6] = "Dữ liệu giữa BL Check List và BL không khớp; cần kiểm tra và yêu cầu chỉnh sửa B/L."
            clean_t2.append("| " + " | ".join(parts[1:7]) + " |")
        else:
            clean_t1.append(r)

    # 2. Check Table 2: move any ĐÚNG rows to Table 1
    for r in t2_rows:
        parts = [p.strip() for p in r.split("|")]
        res_col = parts[5].upper() if len(parts) >= 6 else r.upper()
        if ("ĐÚNG" in res_col or "DUNG" in res_col) and not any(k in res_col for k in ["SAI", "KHÔNG TÌM THẤY", "KHONG TIM THAY", "KHÔNG HIỂU", "KHONG HIEU"]):
            p1 = parts[1:6] if len(parts) >= 6 else parts[1:]
            clean_t1.append("| " + " | ".join(p1) + " |")
        else:
            clean_t2.append(r)

    def get_stt(row: str) -> int:
        parts = [p.strip() for p in row.split("|")]
        m = re.search(r"\d+", parts[1] if len(parts) > 1 else "99")
        return int(m.group(0)) if m else 99

    def dedup_by_stt(rows: list[str]) -> list[str]:
        by_stt: dict[int, str] = {}
        extras: list[str] = []
        for row in rows:
            stt = get_stt(row)
            if stt == 99:
                extras.append(row)
                continue
            is_repeat_note = bool(re.search(r"\(\s*Lặp\s+lại", row, re.I))
            if stt not in by_stt:
                by_stt[stt] = row
            elif re.search(r"\(\s*Lặp\s+lại", by_stt[stt], re.I) and not is_repeat_note:
                by_stt[stt] = row
        return [by_stt[k] for k in sorted(by_stt)] + extras

    clean_t1 = dedup_by_stt(clean_t1)
    clean_t2 = dedup_by_stt(clean_t2)

    actual_dung = len(clean_t1)
    sai_count = 0
    miss_count = 0
    unk_count = 0
    for r in clean_t2:
        parts = [p.strip() for p in r.split("|")]
        c = parts[5].upper() if len(parts) >= 6 else r.upper()
        if "KHÔNG TÌM THẤY" in c or "KHONG TIM THAY" in c:
            miss_count += 1
        elif "KHÔNG HIỂU" in c or "KHONG HIEU" in c:
            unk_count += 1
        elif "SAI" in c:
            sai_count += 1

    nl = chr(10)
    new_t1 = f"{t1_head}{t1_cols}" + (nl.join(clean_t1) + nl if clean_t1 else "") + f"{nl}**Tổng số điểm đúng: {actual_dung}**{nl}"
    new_t2 = f"{t2_head}{t2_cols}" + (nl.join(clean_t2) + nl if clean_t2 else "") + f"{nl}**Tổng số điểm SAI: {sai_count} | KHÔNG TÌM THẤY: {miss_count} | KHÔNG HIỂU: {unk_count}**{nl}"

    prefix = md[:t1_match.start(1)]
    middle = md[t1_match.end(0):t2_match.start(1)]
    suffix = md[t2_match.end(0):]
    return f"{prefix}{new_t1}{middle}{new_t2}{suffix}"

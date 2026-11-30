"""Parser for Colruyt receipts.

Two inputs:
- PDF with a text layer (the digital receipt): poppler's `pdftotext -layout`
  keeps the column layout, and strict regexes pull out the article lines.
- Photo of a paper receipt: Tesseract OCR turns it into text. OCR text is
  noisy (columns collapse, ',' becomes '.', the VAT letter goes missing), so
  it goes through a more lenient parser that flags lines that don't add up.
"""
from __future__ import annotations

import os
import re
import subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path

OCR_LANG = os.environ.get("RECEIPT_OCR_LANG", "nld")

# ---------------------------------------------------------------- PDF (strict)
# A   4680 BONI yoghurt zwarte kers 200g     3    1,05    3,15
# A   8099 BONI appel jonagold 6st     0,931kg 1,42    1,32
ITEM_RE = re.compile(
    r"^\s*(?P<vat>[A-Z])\s+(?P<art>\d{2,7})\s+(?P<name>.+?)\s{2,}"
    r"(?:(?P<deposit>-?\d+,\d{2})\s+)?"
    r"(?P<qty>-?\d+(?:,\d+)?)(?P<unit>kg)?\s+"
    r"(?P<unit_price>-?\d+,\d+)\s+(?P<amount>-?\d+,\d{2})\s*$"
)
# Discount / promotion lines without an article number, ending in a negative amount
DISCOUNT_RE = re.compile(r"^\s*(?P<name>[^\d\s].*?)\s{2,}.*?(?P<amount>-\d+,\d{2})\s*$")
TOTAL_RE = re.compile(r"Totaal betaald\s+(?:€\s*)?(?P<total>-?\d+,\d{2})")
TE_BETALEN_RE = re.compile(r"TE BETALEN.*\n.*?(?:€\s*)?(?P<total>-?\d+,\d{2})\s*$", re.M)
DATE_RE = re.compile(r"(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2})")

# ---------------------------------------------------------------- OCR (lenient)
# An item line is "[VAT] article name  numbers", where numbers is
# "[deposit] qty[kg] unit_price amount [VAT]". OCR may drop the comma from the
# unit price, glue qty and unit price together, read a column border as "1",
# turn "kg" into "kgf", or put the numbers on their own line (wrapped or
# slightly rotated photo). _resolve() picks the reading where
# qty x unit price = amount.
# The VAT column comes out as junk ("Al", "Af", "MIA", "IA)", "C _"), and
# article digits get misread as letters ("S3304", "S00S9", "529B").
OCR_LEAD_RE = re.compile(
    r"^\s*(?:[^\s\d]{1,4}\s+){0,2}_?"
    r"(?P<art>(?=[\dSOBIl]*\d[\dSOBIl]*\d)[\dSOBIl]{3,7})[\s/]+(?P<rest>.*)$"
)
# Trailing junk after the amount: VAT letter or bits of the table border ("RN")
_AMOUNT = r"(?P<amount>-?\d+,\d{2})(?:\s+[A-Za-z]{1,3})?\s*$"
OCR_TAIL3_RE = re.compile(
    r"(?:^|\s)(?:(?P<deposit>\d+,\d{2})\s+)?(?P<qty>\d+(?:,\d{1,3})?)\s*(?P<unit>k[a-z]{0,2})?\s+"
    r"(?P<price>\d+(?:,\d{2,3})?)\s+" + _AMOUNT
)
OCR_TAIL2_RE = re.compile(r"(?:^|\s)(?P<pq>\d+(?:,\d{2,3})?)\s+" + _AMOUNT)
OCR_DISCOUNT_RE = re.compile(r"^\s*(?:[A-Z]\s+)?(?P<name>[^\d\s-].*?)\s+(?P<amount>-\d+,\d{2})\s*$")
OCR_AMOUNT_AT_END_RE = re.compile(r"-?\d+,\d{2}\s*[A-D]?\s*$")
OCR_OPENING_HOURS_RE = re.compile(r"\d{2},\d{2}\s*-\s*\d{2},\d{2}")
# Misreads inside product names: "2009"/"1259" -> "200g"/"125g", "750m!" -> "750ml"
NAME_FIXES = (
    (re.compile(r"\b(\d{1,3}[05])9\b"), r"\1g"),
    (re.compile(r"(\d)m!"), r"\1ml"),
    (re.compile(r"\bBON!"), "BONI"),
    (re.compile(r"\bIst\b"), "1st"),
)
OCR_HEADER_RE = re.compile(r"Art\.?\s*Nr", re.I)
OCR_END_RE = re.compile(r"TOTAAL\s+GOEDEREN|TE\s+BETALEN|TOT\.?\s*LEEGGOED", re.I)
OCR_TOTAL_RES = (
    re.compile(r"Totaal\s+betaald\D{0,12}?(?P<total>\d+,\d{2})", re.I),
    re.compile(r"TE\s+BETALEN\D{0,12}?(?P<total>\d+,\d{2})", re.I),
    re.compile(r"TE\s+BETALEN.*\n(?:.*\s)?(?P<total>\d+,\d{2})\s*$", re.I | re.M),
)


_NUM_FIX = str.maketrans("OolI", "0011")


def _num(s: str) -> Decimal:
    return Decimal(s.replace(",", "."))


def _clean_name(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip(" .:;|_-")


def pdf_to_text(path: Path) -> str:
    return subprocess.run(
        ["pdftotext", "-layout", str(path), "-"],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout


def image_to_text(path: Path, psm: str = "4") -> str:
    """OCR a receipt photo.

    --psm 4 = one column of text with varying sizes; --psm 6 = one uniform
    block, which keeps the number columns on the line far more often.
    """
    return subprocess.run(
        ["tesseract", str(path), "stdout", "-l", OCR_LANG, "--psm", psm,
         "-c", "preserve_interword_spaces=1"],
        check=True, capture_output=True, text=True, timeout=120,
    ).stdout


def _apply_discounts(items: list[dict]) -> list[dict]:
    """Take discount lines (negative amount, no article) off the item above them.

    "Top promo 6+2 gratis  -2,58" right under "MONSTER ... 8 x 1,29 = 10,32"
    becomes one line of 7,74 with "discount": "-2.58". A discount with no
    item above it stays a line of its own. Returns (negative amount *with* an
    article number) are separate products and stay as they are.
    """
    out: list[dict] = []
    for item in items:
        amount = Decimal(item["amount"])
        if amount < 0 and not item["article"] and out and Decimal(out[-1]["amount"]) > 0:
            prev = out[-1]
            prev["amount"] = str(Decimal(prev["amount"]) + amount)
            prev["discount"] = str(Decimal(prev.get("discount", "0")) + amount)
            prev.setdefault("discount_names", []).append(item["name"])
            continue
        out.append(item)
    return out


def _summary(items: list[dict], total: str | None, text: str) -> dict:
    items = _apply_discounts(items)
    date = DATE_RE.search(text)
    item_sum = sum((Decimal(i["amount"]) for i in items), Decimal("0"))
    return {
        "date": f"{date[1]} {date[2]}" if date else None,
        "items": items,
        "items_total": str(item_sum),
        "receipt_total": total,
        "total_matches": total is not None and Decimal(total) == item_sum,
    }


def parse_text(text: str) -> dict:
    items = []
    in_items = False
    for line in text.splitlines():
        if "Art.Nr" in line:
            in_items = True
            continue
        if not in_items:
            continue
        if "TOTAAL GOEDEREN" in line or "TE BETALEN" in line:
            break
        m = ITEM_RE.match(line)
        if m:
            items.append({
                "article": m["art"],
                "name": re.sub(r"\s+", " ", m["name"]).strip(),
                "quantity": m["qty"] + (m["unit"] or ""),
                "unit_price": str(_num(m["unit_price"])),
                "amount": str(_num(m["amount"])),
            })
            continue
        d = DISCOUNT_RE.match(line)
        if d:
            items.append({
                "article": "",
                "name": re.sub(r"\s+", " ", d["name"]).strip(),
                "quantity": "",
                "unit_price": "",
                "amount": str(_num(d["amount"])),
            })

    total = None
    for rx in (TOTAL_RE, TE_BETALEN_RE):
        if (m := rx.search(text)):
            total = str(_num(m["total"]))
            break
    return _summary(items, total, text)


# ---------------------------------------------------------------- OCR parsing
def _normalize_ocr_line(line: str) -> str:
    line = line.replace("€", " ").replace("—", "-").replace("–", "-")
    # table borders / column separators read as characters: "4680 [BONI", "9801/BONI"
    line = re.sub(r"[\[\]{}|]", " ", line)
    line = re.sub(r"(?:(?<=\d)|(?<=\s))/(?=[A-Za-z])", " ", line)
    # OCR confusions inside amounts ("1,O9", "l2,99"): O/o -> 0, l/I -> 1
    line = re.sub(
        r"(?<!\S)-?[\dOolI]+[.,][\dOolI]{2,3}(?=kg|\s|$)",
        lambda m: m[0].translate(_NUM_FIX) if re.search(r"\d", m[0]) else m[0],
        line,
    )
    # "1.09", "1 ,09", "1, 09" -> "1,09"  (decimal part of 2-3 digits)
    line = re.sub(r"(\d)\s?[.,]\s?(\d{2,3})(?!\d)", r"\1,\2", line)
    line = re.sub(r"[ \t]+", " ", line).rstrip()
    # quantity with stray punctuation ("2.", "1-") and a letter glued to a price ("F219")
    line = re.sub(r"(?<=\s)(\d{1,2})[.:-](?=\s)", r"\1", line)
    line = re.sub(r"(?<=\s)[A-Za-z](?=\d+(?:,\d{2,3})?\s+-?\d+,\d{2}\b)", "", line)
    return line


def _ocr_name(s: str) -> str:
    s = _clean_name(s)
    for rx, repl in NAME_FIXES:
        s = rx.sub(repl, s)
    return s


def _price_readings(raw: str) -> list[Decimal]:
    """A unit price as read, then with its usual misreads corrected."""
    if "," not in raw:  # "249": comma lost
        return [Decimal(raw) / 100, Decimal(raw) / 1000]
    out = [_num(raw)]
    if raw.startswith("1") and raw.index(",") > 1:  # "12,29": column border read as "1"
        out.append(_num(raw[1:]))
    return out


def _fits(qty: Decimal, price: Decimal, amount: Decimal) -> bool:
    return abs(qty * price - amount) <= Decimal("0.02")


def _resolve(m: re.Match) -> tuple[str, Decimal, bool] | None:
    """(qty as read, unit price, adds up?) for a TAIL3 or TAIL2 match."""
    amount = _num(m["amount"])
    if "pq" in m.groupdict():  # qty and unit price glued together, or qty missing
        pq = m["pq"]
        ints = pq.split(",")[0]
        options = [("1", p) for p in _price_readings(pq)]
        for k in range(1, len(ints)):
            options += [(pq[:k], p) for p in _price_readings(pq[k:])]
        # quantity column lost entirely: "1,39 4,17" is 3 x 1,39
        price = _num(pq) if "," in pq else None
        if price and amount > price and (amount / price) % 1 == 0:
            options.append((str(int(amount / price)), price))
        for qty, price in options:
            if _fits(_num(qty), price, amount):
                return qty, price, True
        return None  # two numbers that don't add up: not an item line
    readings = _price_readings(m["price"])
    for price in readings:
        if _fits(_num(m["qty"]), price, amount):
            return m["qty"], price, True
    return m["qty"], readings[0], bool(m["deposit"])  # a deposit breaks qty x price


def _match_numbers(s: str, whole: bool) -> tuple[int, dict] | None:
    """The numbers at the end of s (or all of s when whole): (start index, fields)."""
    fallback = None
    for rx in (OCR_TAIL3_RE, OCR_TAIL2_RE):
        m = rx.fullmatch(" " + s) if whole else rx.search(s)
        if not m or not (r := _resolve(m)):
            continue
        qty, price, ok = r
        weight = bool(m.groupdict().get("unit")) or ("," in qty and len(qty.split(",")[1]) == 3)
        fields = {
            "quantity": qty + ("kg" if weight else ""),
            "unit_price": str(price),
            "amount": str(_num(m["amount"])),
        }
        if not ok:
            fields["check"] = True  # OCR misread something: ask the user to check this line
        found = (m.start(), fields)
        if ok:
            return found
        fallback = fallback or found
    return fallback


def parse_ocr_text(text: str) -> dict:
    lines = [_normalize_ocr_line(l) for l in text.splitlines()]
    lines = [l for l in lines if l.strip()]
    start = next((i + 1 for i, l in enumerate(lines) if OCR_HEADER_RE.search(l)), 0)

    items, skipped = [], []
    name_wait = None  # (article, name) whose numbers are on the next line (wrapped)
    nums_wait = None  # numbers whose name is on the next line (rotated photo)
    for line in lines[start:]:
        if OCR_END_RE.search(line):
            break
        lead = OCR_LEAD_RE.match(line)
        if lead and (t := _match_numbers(lead["rest"], whole=False)):
            name = lead["rest"][:t[0]]
            if re.search(r"[A-Za-z]{2}", name):
                items.append({"article": lead["art"], "name": _ocr_name(name), **t[1]})
                name_wait = nums_wait = None
                continue
        if (t := _match_numbers(line.strip(), whole=True)):
            if name_wait:
                items.append({"article": name_wait[0], "name": name_wait[1], **t[1]})
                name_wait = None
            else:
                nums_wait = t[1]
            continue
        if lead and not OCR_AMOUNT_AT_END_RE.search(line) and re.search(r"[A-Za-z]{2}", lead["rest"]):
            if nums_wait:
                items.append({"article": lead["art"], "name": _ocr_name(lead["rest"]), **nums_wait})
                nums_wait = None
            else:
                name_wait = (lead["art"], _ocr_name(lead["rest"]))
            continue
        if (d := OCR_DISCOUNT_RE.match(line)):
            name = re.sub(r"^\S\s+", "", d["name"])  # VAT column read as "Á", "|", ...
            items.append({"article": "", "name": _ocr_name(name), "quantity": "",
                          "unit_price": "", "amount": str(_num(d["amount"]))})
            name_wait = nums_wait = None
        elif OCR_AMOUNT_AT_END_RE.search(line) and not OCR_OPENING_HOURS_RE.search(line):
            # looks like a priced line we couldn't read: let the user add it by hand
            skipped.append(line.strip())

    clean = "\n".join(lines)
    total = None
    for rx in OCR_TOTAL_RES:
        if (m := rx.search(clean)):
            try:
                total = str(_num(m["total"]))
                break
            except InvalidOperation:
                pass
    result = _summary(items, total, clean)
    result["skipped"] = skipped
    return result


def parse_pdf(path: Path) -> dict:
    result = parse_text(pdf_to_text(path))
    result["file"] = path.name
    result["source"] = "pdf"
    return result


def _ocr_score(result: dict) -> tuple:
    items = result["items"]
    return (sum(not i.get("check") for i in items), len(items), -len(result["skipped"]))


def parse_image(path: Path) -> dict:
    # Which segmentation mode reads best depends on the photo; each run takes
    # about a second, so try both and keep the one that recognised the most.
    best = None
    for psm in ("6", "4"):
        text = image_to_text(path, psm)
        result = parse_ocr_text(text)
        if best is None or _ocr_score(result) > _ocr_score(best[1]):
            best = (text, result)
    text, result = best
    result["file"] = path.name
    result["source"] = "photo"
    result["ocr_text"] = text
    return result


if __name__ == "__main__":
    import json
    import sys
    p = Path(sys.argv[1])
    parse = parse_pdf if p.suffix.lower() == ".pdf" else parse_image
    print(json.dumps(parse(p), indent=2, ensure_ascii=False))

# Grocery DB — Complete Code & Architecture Audit

> **Updated**: 2026-04-23
> **Previous version**: 2026-04-11 (now superseded — many statuses were stale)
> **Files reviewed**: `ingest.py`, `archive/ingest_v2.py`, `archive/ingest_v1.py`, `dev_test.py`, `barcode_scanner.py`, `reset_db.py`, `test_supabase.py`, `barcode_database.csv`
> **Methodology**: Line-by-line code review + cross-file comparison + analysis of `barcode_database.csv` output + end-to-end pipeline trace
> **Status column**: ✅ Fixed | 🔧 Pending | ❌ Not started

---

## Severity Legend

| Icon | Level | Meaning |
|------|-------|---------|
| 🔴 | **CRITICAL** | Data loss, silent corruption, crash, or security breach |
| 🟠 | **HIGH** | Logic error that produces wrong data or blocks the pipeline |
| 🟡 | **MEDIUM** | Reliability issue — will fail under real-world conditions |
| 🔵 | **LOW** | Code quality / maintainability problem |

---

## Note on the Previous Audit

The 2026-04-11 audit marked 8 items as "Pending" (🔧) that have since been fixed in `ingest.py`. Anyone reading the old document to plan work was acting on a false picture. The corrected statuses are documented under each item below. Items that were fixed are retained for historical traceability with an updated status.

---

## Part A — Code Bugs

### A1 · 🔴 CRITICAL — `confirmed_barcode` Applied to Every Product in a Multi-Product Image *(NEW)*
**Status**: 🔧 Pending | `ingest.py` line 403

```python
for raw_item in extracted_data:
    item = standardize_data(raw_item, confirmed_barcode=confirmed_barcode)
```

The hardware scanner returns at most one barcode per image. When a shelf photo contains multiple products and the scanner reads one barcode, `standardize_data` stamps that same barcode on **every product** Gemini extracted. Products 2 and 3 silently get a barcode that belongs to product 1 — written to the DB with no warning, no flag, no review.

**Fix:** Only apply `confirmed_barcode` when there is exactly one product in the extraction result.
```python
single_product = len(extracted_data) == 1
for raw_item in extracted_data:
    barcode_override = confirmed_barcode if single_product else None
    item = standardize_data(raw_item, confirmed_barcode=barcode_override)
```

---

### A2 · 🟠 HIGH — Name Capitalization Regex Destroys Acronyms in Mixed Names *(NEW)*
**Status**: 🔧 Pending | `ingest.py` lines 211–214

```python
if not re.match(r'^[A-Z]{2,}$', name):
    ing["name"] = name.capitalize()
```

`r'^[A-Z]{2,}$'` only matches names that are **entirely** uppercase letters — no spaces, no digits. "UHT Lapte" fails the test (has a space and lowercase), so it gets `capitalize()` → `"Uht lapte"`. Only pure single-word acronyms like `"UHT"` survive intact. Any acronym embedded in a longer name is silently lowercased.

**Fix:**
```python
# Preserve if word starts with a 2+ letter acronym; otherwise sentence-case
if not re.match(r'^[A-Z]{2,}(\s|$)', name):
    ing["name"] = name[0].upper() + name[1:]
```

---

### A3 · 🟠 HIGH — Prompt Says "Set to 0" but Scientific Audit Treats All-Zeros as Failure *(NEW)*
**Status**: 🔧 Pending | `ingest.py` line 350 (prompt) vs lines 126–127 (audit)

```python
# Prompt instruction:
"If any nutrition field is unreadable, set it to 0."

# Scientific audit guard:
if p == 0 and c == 0 and f == 0 and reported_cal == 0:
    return False, "All macros and calories are zero — likely extraction failure."
```

Gemini follows the prompt and zeros unreadable fields. The audit then flags every such product as an extraction failure and sends it to `needs_review`. The two mechanisms fight each other. Additionally, products with legitimately near-zero nutrition (plain water, flavoured ice) will always be misflagged as extraction failures regardless of how well Gemini read them.

**Fix:** Change the prompt instruction to use `null` instead of `0`:
> *"If any nutrition field is unreadable or not present on the label, set it to `null`."*

Then update the all-zeros guard to check for `null`/missing rather than `0`:
```python
if all(nut.get(f) in (None, 0) for f in ["calories_kcal", "protein_g", "carbs_g", "total_fat_g"]):
    # Only flag if ALL are missing/null, not just zero
    if all(nut.get(f) is None for f in ["calories_kcal", "protein_g", "carbs_g", "total_fat_g"]):
        return False, "All macros are null — likely extraction failure."
```

---

### A4 · 🟠 HIGH — `dev_test.py` Tests the Old Schema, Not the Current One *(NEW)*
**Status**: ❌ Not started | `dev_test.py`

`dev_test.py` writes to: `stores`, `branded_ingredient`, `branded_ingredient_nutrition`, `product_snapshots`.

`ingest.py` writes to: `branded_foods`, `branded_foods_nutrition`, `bronze_raw_extractions`.

These are completely different table names — the test validates an obsolete schema. Running `dev_test.py` gives zero confidence in the production pipeline. It may succeed green while `ingest.py` is broken, or fail red because the old tables no longer exist.

**Fix:** Rewrite `dev_test.py` to use the current schema against an isolated test Supabase project (separate `SUPABASE_TEST_URL` / `SUPABASE_TEST_KEY` in `.env`). Add a post-test cleanup step that deletes all rows inserted during the run.

---

### A5 · 🔴 CRITICAL — `dev_test.py` Writes to Production Tables and Has a Randomised Fake Barcode
**Status**: ❌ Not started | `dev_test.py` line 143

Two problems in one:

1. `dev_test.py` inserts directly into the same tables used by the production pipeline. There is no isolation, no `test_` prefix, no cleanup. Running the test contaminates production data permanently.

2. The fake barcode fallback is still present:
   ```python
   barcode = ing_data.get("barcode") or f"ID-{BRAND_NAME}-{hash(ing_data.get('name'))%20000}"
   ```
   Python's `hash()` is randomised per process (PYTHONHASHSEED). The same product name produces a different fake barcode on every run, creating unbounded duplicate rows that can never be deduplicated. The old audit marked this as "Fixed (files archived)" — it was removed from the archive scripts but is **still present in `dev_test.py`**.

---

### A6 · 🟠 HIGH — `archive/ingest_v2.py` Moves the File Inside the Per-Product Loop *(NEW)*
**Status**: 🔵 Archive-only (does not affect production) | `archive/ingest_v2.py` lines 240–244

```python
for raw_item in extracted_data:
    ...
    if is_perfect:
        shutil.move(image_path, os.path.join(dest_dir, filename))  # ← per product, not per image
```

For a 3-product image, iteration 1 moves the file. Iterations 2 and 3 throw `FileNotFoundError`, silently caught by the outer `except`. The image lands in `./completed/` even if products 2 and 3 failed. **Documented here because the archive is used as a reference.** See A-Archive section for recommendation on archive deletion.

---

### A7 · 🟠 HIGH — `archive/ingest_v2.py` Finds Barcode but Never Applies It to DB Rows *(NEW)*
**Status**: 🔵 Archive-only | `archive/ingest_v2.py`

`scan_for_barcode()` is called and `confirmed_barcode` is injected into the LLM prompt string, but `standardize_data` does not accept it as a parameter. The barcode stored in the DB always comes from Gemini's extraction — the scanner result is silently discarded at the DB-write step.

---

### A8 · 🔴 CRITICAL — EAN-13 Algorithm — Audit Correction *(PREVIOUSLY MISFILED)*
**Status**: ✅ Fixed in all current files

The 2026-04-11 audit claimed `barcode_scanner.py` and `dev_test.py` still carried a broken `[:-1]` slice. After cross-checking both files against the EAN-13 specification:

- `digits[::2][:-1]` on a 13-digit list = positions 0,2,4,6,8,10 — **correct** (excludes position 12 which is the check digit)
- `sum(digits[i] for i in range(0, 12, 2))` = positions 0,2,4,6,8,10 — **identical result**

Both produce mathematically equivalent sums. The old audit was incorrect on this point. All three files (`ingest.py`, `barcode_scanner.py`, `dev_test.py`) implement EAN-13 correctly. No fix needed for the algorithm itself; the `utils.py` centralisation recommendation below is still valid for maintainability.

---

### A9 · 🔧→✅ — `**nut` Spread Injects Arbitrary Keys Into DB Insert
**Status**: ✅ Fixed in `ingest.py` | Was marked 🔧 Pending in previous audit

`_NUTRITION_FIELDS` whitelist was added (line 139) and applied in `standardize_data` (line 197):
```python
clean_nut = {k: v for k, v in nut.items() if k in _NUTRITION_FIELDS}
```
Only whitelisted keys reach the DB insert. Fixed.

---

### A10 · 🔧→✅ — Startup Crashes With Cryptic Error If `.env` Is Missing
**Status**: ✅ Fixed in `ingest.py` | Was marked 🔧 Pending in previous audit

Env-var guard added at lines 25–31. Raises `EnvironmentError` with the missing key names before any client is created. Fixed.

---

### A11 · 🔧→✅ — `reset_db.py` Had No Confirmation Prompt
**Status**: ✅ Fixed in `reset_db.py` | Was marked ❌ Not started in previous audit

Confirmation prompt is present. Requires typing `DELETE` to proceed. Fixed.

Remaining gap: the cleanup only targets `branded_foods` and `branded_foods_nutrition`. If `bronze_raw_extractions` or other tables need clearing, they are not covered. Add them to the cleanup list when needed.

---

### A12 · 🔧→✅ — `nutrition_has_changed` Float Comparison
**Status**: ✅ Fixed in `ingest.py` | Was marked 🔧 Pending in previous audit

`_floats_equal(a, b, tol=0.01)` function added (lines 144–149) and used in `nutrition_has_changed`. Fixed.

---

### A13 · 🔧→✅ — `perform_scientific_audit` Silent Pass on All-Zero Data
**Status**: ✅ Fixed in `ingest.py` | Was marked 🔧 Pending in previous audit

All-zeros guard added at lines 126–127. Returns `(False, "All macros and calories are zero")`. Fixed. (Note: A3 above documents a related prompt-level contradiction that creates a new path around this guard.)

---

### A14 · 🔧→✅ — `photo_timestamp` Used File Modification Time, Not EXIF
**Status**: ✅ Fixed in `ingest.py` | Was marked 🔧 Pending in previous audit

`get_photo_timestamp()` function reads EXIF `DateTimeOriginal` with mtime as fallback (lines 106–116). Fixed.

---

### A15 · 🔧→✅ — `normalize_quantity` Was Dead Code
**Status**: ✅ Fixed in `ingest.py` | Was marked 🔧 Pending in previous audit

`normalize_quantity` is now called in `standardize_data` at line 217:
```python
ing["unit_weight"] = normalize_quantity(ing.get("unit_weight_g"))
```
Fixed.

---

### A16 · 🔧→✅ — `perform_scientific_audit` Was Not Tracking the 15% Caloric Deviation Correctly
**Status**: ✅ Fixed in `ingest.py` | Was marked 🔧 Pending in previous audit

Atwater calculation (lines 130–134) now uses `(p * 4) + (c * 4) + (f * 9)` with a 15% deviation threshold. Fixed.

---

### A17 · 🟡 MEDIUM — `barcode_scanner.py` CSV Overwrites Silently
**Status**: ❌ Not started | `barcode_scanner.py` line 65

`mode='w'` silently overwrites the existing CSV on every run. If photos were moved between scans, previously found barcodes are lost.

**Fix:** Use a timestamped filename or `mode='a'` with deduplication:
```python
output_csv = f"barcode_database_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
```

---

### A18 · 🔵 LOW — `normalize_quantity` Regex Mismatches European Thousand-Separator
**Status**: 🔧 Pending | `ingest.py` lines 66–80

`"1,500 kg"` (thousand-separator common on Romanian labels) parses as `val=1.5` instead of `val=1500`. The regex interprets the comma as a decimal separator.

**Fix:** Detect context — if digits after the comma are more than 2, treat as thousand-separator:
```python
# Before the float conversion:
if ',' in raw_val and len(raw_val.split(',')[-1]) > 2:
    raw_val = raw_val.replace(',', '')  # thousand-sep
else:
    raw_val = raw_val.replace(',', '.')  # decimal-sep
```

---

### A19 · 🔵 LOW — `salt_g` Conversion Factor Diverges from EU Label Standard
**Status**: 🔧 Pending | `ingest.py` line 172

```python
"salt_g": round(sodium_mg * 2.5424 / 1000, 2)
```

`2.5424` is the molecular weight ratio of NaCl to Na (58.44/22.99). EU food labelling standard (Regulation 1169/2011) mandates exactly `2.5`. The stored `salt_g` will consistently not match what is printed on the label — a traceability issue for any future nutrition comparisons.

**Fix:** Use `2.5` to match EU labels exactly:
```python
"salt_g": round(sodium_mg * 2.5 / 1000, 2)
```

---

### A20 · 🔵 LOW — EAN-13 Logic Is Duplicated Across Three Files
**Status**: 🔧 Pending | `ingest.py`, `barcode_scanner.py`, `dev_test.py`

All three files define `is_valid_ean13` independently. Any future fix has to be applied in three places.

**Fix:** Extract to `utils.py`:
```python
# utils.py
def is_valid_ean13(ean: str) -> bool:
    if not ean or not str(ean).isdigit() or len(str(ean)) != 13:
        return False
    digits = [int(d) for d in str(ean)]
    odd_sum  = sum(digits[i] for i in range(0, 12, 2))
    even_sum = sum(digits[i] for i in range(1, 12, 2)) * 3
    return (10 - ((odd_sum + even_sum) % 10)) % 10 == digits[12]
```

---

## Part B — Architectural Problems

### B1 · 🔴 CRITICAL — Bronze Layer Does Not Store the Raw Image
**Status**: 🔧 Pending | `ingest.py`

Bronze stores the extracted JSON (`raw_gemini_json`) but not the original image. The image is moved to `./completed/` — a local path that is not backed up, not accessible for reprocessing, and lost on disk failure.

If the extraction schema changes (e.g. price fields are re-added), there is no way to re-run extraction on historical photos without physically having the files.

**Fix:** Upload the image to Supabase Storage before calling Gemini. Store the `storage_path` in `bronze_raw_extractions`.
```python
with open(image_path, "rb") as f:
    storage_path = f"raw/{store_brand}/{filename}"
    supabase.storage.from_("product-images").upload(storage_path, f)

supabase.table("bronze_raw_extractions").insert({
    "source_image_name": filename,
    "storage_path":      storage_path,
    "store_brand":       store_brand,
    "raw_gemini_json":   extracted_data,
}).execute()
```
Once Supabase Storage holds the canonical copy, the local file is disposable.

---

### B2 · 🔴 CRITICAL — Pipeline Has Never Been Run End-to-End
**Status**: ❌ Not started

As of 2026-04-23, `./completed/` and `./needs_review/` do not exist. All photos remain in `./photos/`. The pipeline has never been run against real data. Every bug found in code review is unverified against actual Gemini output, actual Supabase responses, and real HEIC images.

The most likely failure points on first run:
- Supabase table names in `ingest.py` (`branded_foods`, `branded_foods_nutrition`, `bronze_raw_extractions`) may not match the actual DB schema
- `pillow-heif` + `pyzbar` interaction can behave differently across macOS versions
- Gemini may return a list-of-one as a plain object, not an array (the `isinstance(dict)` guard handles this but should be verified)
- The 5s sleep between images may be insufficient if the Gemini quota is shared across calls

**Immediate action:** Run the pipeline on a single image before any batch:
```python
# One-shot test — add temporarily to __main__:
process_image("./photos/Lidl/IMG_6082.jpg", "Lidl")
```
Verify the Bronze row is written, the product appears in `branded_foods`, and nutrition appears in `branded_foods_nutrition` before running the full batch.

---

### B3 · 🟠 HIGH — No Barcode Source Provenance
**Status**: 🔧 Pending | `ingest.py`

A barcode could come from the hardware scanner (deterministic, near-100% reliable) or from Gemini (probabilistic, ~85% reliable). Both are stored identically with no way to distinguish them post-hoc. Any data quality report on the DB has no basis for confidence-weighting barcodes.

**Fix:** Add `barcode_source` to `branded_foods`:
```python
supabase.table("branded_foods").insert({
    ...
    "barcode":        barcode,
    "barcode_source": "HARD_SCAN" if confirmed_barcode else "AI_INFERRED",
})
```

---

### B4 · 🟠 HIGH — Scientific Audit Is Binary; Real Labels Are Not
**Status**: 🔧 Pending | `ingest.py` — `perform_scientific_audit`

The current Atwater check returns boolean valid/invalid with a flat 15% tolerance. Real food labels have legally-permitted rounding (EU 1169/2011), fiber adjustments, and polyol exclusions that produce deviations up to 20% for high-fibre products. The flat threshold both over-rejects valid products and over-accepts OCR errors near the boundary.

**Recommended: Confidence Score System**
```python
def perform_scientific_audit(nut):
    p, c, f = nut.get("protein_g",0) or 0, nut.get("carbs_g",0) or 0, nut.get("total_fat_g",0) or 0
    reported_cal = nut.get("calories_kcal", 0) or 0

    if all(v is None for v in [nut.get("calories_kcal"), nut.get("protein_g"), nut.get("carbs_g")]):
        return "REJECT", "All macros are null — extraction failure."
    if (p + c + f) > 100:
        return "REJECT", f"Impossible macros: {p+c+f:.1f}g per 100g."
    if reported_cal == 0:
        return "HIGH_CONFIDENCE", None

    deviation = abs(reported_cal - (p*4 + c*4 + f*9)) / reported_cal
    if deviation <= 0.05:   return "HIGH_CONFIDENCE", None
    if deviation <= 0.15:   return "NEEDS_REVIEW", f"Moderate deviation ({deviation:.0%}) — likely fiber/polyols."
    if deviation <= 0.20:   return "LOW_CONFIDENCE", f"High deviation ({deviation:.0%}) — verify manually."
    return "REJECT", f"Caloric mismatch: reported {reported_cal}, calculated {round(p*4+c*4+f*9,1)} ({deviation:.0%})."
```
The confidence tier should be persisted as a `quality_score` column in the Bronze or Silver table.

---

### B5 · 🟠 HIGH — Canonical Food Linking Has No Workflow
**Status**: ❌ Not started | DB schema

`branded_foods.canonical_food_id` is nullable with no population path. Branded products are islands — "Lidl Milbona Butter 250g" has no link to a generic "Butter" entity. This matters for:
- Cross-brand nutritional comparisons in the app
- Meal logging (typically works against generic foods, not specific SKUs)

Three approaches exist, each with different tradeoffs:

| Approach | Pros | Cons |
|---|---|---|
| Manual dropdown (user picks from list) | 100% accurate | Does not scale past ~50 products |
| Fuzzy name match auto-link | Fully automated | High false-positive rate ("Cream Cheese" ≠ "Sour Cream") |
| Barcode → Open Food Facts / USDA lookup | Authoritative where coverage exists | EU EAN-13 coverage is inconsistent |

**Recommendation for MVP:** Fuzzy match on name + category as a *suggestion only* that a human confirms in the HITL interface. Never auto-write `canonical_food_id`. Surface unlinked items as a separate review queue alongside flagged nutritional data.

---

### B6 · 🟠 HIGH — Single-Pass LLM Prompt Has High Hallucination Surface
**Status**: 🔧 Pending | `ingest.py` prompt

Asking Gemini to "extract everything" in one pass — barcode, nutrition table, product name, brand, weight — forces it to attend to the entire image simultaneously. For shelf photos with multiple products, partial glare, or cut-off labels, hallucination rates are significantly lower with a two-pass approach.

**Recommended: Two-Pass Prompting**
```python
PASS_1_PROMPT = """
Analyse this grocery product image. Return JSON:
- "has_barcode": bool
- "has_nutrition_table": bool
- "image_quality": "CLEAR" | "BLURRY" | "PARTIAL_GLARE" | "CUT_OFF"
- "product_count": int
- "notes": any text that is obscured, cut off, or hard to read
Do NOT transcribe any numbers yet.
"""

PASS_2_PROMPT = """
A previous analysis confirmed: {pass1_summary}.
Transcribe ONLY:
1. The 13-digit EAN barcode — verify every digit. If not fully visible, set to null.
2. The nutrition table — per 100g values only.
3. The product name and brand exactly as printed.
Sodium (mg) = Salt (g) / 2.5 * 1000. If a field is unclear, set to null.
"""
```

---

### B7 · 🟠 HIGH — Price Tracking Removed With No Migration Path
**Status**: 🔧 Pending (decision needed)

`ingest.py` no longer includes `price_info` in the Gemini schema or any DB write. The archive scripts (v1, v2) had full price extraction. This was a deliberate MVP cut.

The gap: if price tracking is added back, the Bronze records already store the raw Gemini JSON from the current schema. Re-running extraction with price fields added to the schema requires re-uploading all images to Gemini and re-paying for extraction — because the current Bronze records contain JSON extracted *without* the price fields.

**Options:**
1. Accept the gap — re-extract from images when price tracking is needed (requires images to be in Supabase Storage, see B1)
2. Add price fields back to the Gemini schema now (minimal cost, enables future use)

---

### B8 · 🟡 MEDIUM — Human Review Interface Is Missing
**Status**: ❌ Not started

The `./needs_review/` folder is a graveyard. Flagged products are parked there permanently with no consumption path. There is no UI, no CLI, no DB query to surface them for resolution.

**Minimum viable CLI** (before building a Streamlit app):
```python
# review_cli.py
from supabase import create_client
import os
from dotenv import load_dotenv

load_dotenv()
supabase = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))

rows = supabase.table("branded_foods") \
    .select("id, name, barcode, needs_review, flag_reason") \
    .eq("needs_review", True).execute().data

for r in rows:
    print(f"\n{r['name']} | barcode: {r['barcode']} | reason: {r['flag_reason']}")
    action = input("  [a]pprove / [r]eject / [s]kip: ").strip().lower()
    if action == 'a':
        supabase.table("branded_foods").update({"needs_review": False}).eq("id", r["id"]).execute()
    elif action == 'r':
        supabase.table("branded_foods").delete().eq("id", r["id"]).execute()
```

**Streamlit app** is the right long-term answer — it can show the source image alongside the extracted data. Requires images to be in Supabase Storage first (B1).

---

### B9 · 🟡 MEDIUM — Barcode Detection Miss Rate (~29% of Photos)
**Status**: 🔧 Pending | `barcode_scanner.py` / `ingest.py`

`barcode_database.csv` contains **92 valid barcodes from ~130 photos** (71% detection rate). The remaining ~38 photos produced no readable barcode from pyzbar. For those images, `ingest.py` falls back to Gemini, which is ~85% reliable — meaning a meaningful fraction of products will have no reliable barcode at all.

Known causes of pyzbar failure on shelf photos:
- Oblique camera angle (stripes appear skewed or compressed)
- Glare or shallow depth of field blurring the barcode region
- Multiple barcodes in one image (pyzbar returns first match, may be wrong label)

**Recommended improvement:** Pre-process the image before pyzbar decode:
```python
from PIL import ImageEnhance, ImageFilter

def scan_for_barcode(image_path):
    img = Image.open(image_path).convert('RGB')
    # Try raw first
    for obj in decode(img):
        if is_valid_ean13(obj.data.decode('utf-8')):
            return obj.data.decode('utf-8')
    # Retry with contrast boost
    enhanced = ImageEnhance.Contrast(img).enhance(2.0)
    for obj in decode(enhanced):
        if is_valid_ean13(obj.data.decode('utf-8')):
            return obj.data.decode('utf-8')
    return None
```

---

### B10 · 🟡 MEDIUM — No Error Resilience for Corrupt Files or Network Drops
**Status**: 🔧 Partially addressed

Current state:
- ✅ 3 API retries with 10s sleep on Gemini failures
- ✅ Bronze write failure is non-fatal (warns and continues)
- ✅ Per-product insert errors are caught and `needs_review_overall` is set
- ❌ No guard for corrupt or zero-byte image files — `Image.open()` throws and aborts `process_image` entirely
- ❌ No retry on Supabase write failures
- ❌ No progress checkpoint — a mid-batch crash requires reprocessing all prior images from scratch (Gemini API cost is re-incurred)

**Fix — add corrupt file guard before the API call:**
```python
try:
    Image.open(image_path).verify()
except Exception as e:
    print(f"  ❌ Corrupt file, skipping: {filename} ({e})")
    return
```

---

### B11 · 🟡 MEDIUM — Allergen Keyword List Has False Positives and Missing Terms
**Status**: 🔧 Pending | `ingest.py` lines 41–56

**False positives (substring matching):**
- `"fish"` matches "starfish", "jellyfish", "fisherman"
- `"egg"` matches "eggplant" (aubergine) on labels listing it as "eggplant extract"
- `"celery"` matches brand names or unrelated text containing "celery"

**Missing keywords (false negatives):**
- `tree_nuts` missing: `"brazil nut"`, `"pine nut"`, `"coconut"` (legally a tree nut under EU 1169/2011), `"nut"`
- `gluten` missing: `"kamut"`, `"triticale"`, `"seitan"`, `"malt"` (barley malt is one of the most common hidden gluten sources in Romanian products)
- `dairy` missing: `"ghee"`, `"casein"`, `"caseinate"`, `"lactalbumin"`, `"lactoglobulin"`, `"skimmed milk"`
- `soy` missing: `"edamame"`, `"miso"`, `"tempeh"`, `"tamari"`

**Structural issue:** The parser runs on Gemini's free-text `allergens` field. EU labels bold allergens within the full ingredients list, not always in a separate "allergens" field. If Gemini extracts the whole ingredients string, the keyword parser catches things not in the allergen declaration. If it only extracts the allergen box, things declared only in the ingredients list are missed.

**Fix — use word-boundary matching and add missing terms:**
```python
import re

_ALLERGEN_KEYWORDS = {
    "gluten":    ["gluten", "wheat", "flour", "barley", "rye", "oat", "spelt", "kamut", "triticale", "malt", "seitan"],
    "dairy":     ["milk", "cream", "cheese", "butter", "yogurt", "whey", "lactose", "dairy",
                  "ghee", "casein", "caseinate", "lactalbumin", "lactoglobulin", "skimmed milk"],
    "eggs":      ["egg"],
    "tree_nuts": ["almond", "cashew", "walnut", "pecan", "pistachio", "hazelnut", "macadamia",
                  "brazil nut", "pine nut", "coconut"],
    "peanuts":   ["peanut", "groundnut"],
    "soy":       ["soy", "soya", "tofu", "edamame", "miso", "tempeh", "tamari"],
    "fish":      ["fish", "salmon", "tuna", "cod", "anchovy", "sardine", "herring"],
    "shellfish": ["shrimp", "prawn", "crab", "lobster", "shellfish", "crayfish"],
    "sesame":    ["sesame", "tahini"],
    "mustard":   ["mustard"],
    "celery":    ["celery", "celeriac"],
    "lupin":     ["lupin"],
    "molluscs":  ["mollusc", "octopus", "squid", "clam", "mussel", "oyster", "scallop"],
    "sulphites": ["sulphite", "sulfite", "sulphur dioxide"],
}

def parse_allergens(allergen_str):
    if not allergen_str:
        return []
    text = allergen_str.lower()
    return sorted(
        tag for tag, kws in _ALLERGEN_KEYWORDS.items()
        if any(re.search(r'\b' + re.escape(kw) + r'\b', text) for kw in kws)
    )
```

---

### B12 · 🔵 LOW — `raw_photos/` and `photos/` Not in `.gitignore`
**Status**: ❌ Not started | `.gitignore`

Hundreds of HEIC and JPG files in `raw_photos/` and `photos/` could be accidentally committed. These are large (HEIC files from an iPhone camera are 3–8 MB each) and may contain metadata (GPS, device ID) that should not be in version control.

**Fix — add to `.gitignore`:**
```
raw_photos/
photos/
```

---

### B13 · 🔵 LOW — No `requirements.txt`
**Status**: ❌ Not started

Dependencies (`pillow`, `pyzbar`, `pillow-heif`, `google-genai`, `supabase`, `python-dotenv`) are implicit. Anyone cloning the project must guess the install list.

**Fix:**
```
pillow>=10.0.0
pyzbar>=0.1.9
pillow-heif>=0.13.0
google-genai>=1.0.0
supabase>=2.0.0
python-dotenv>=1.0.0
streamlit>=1.30.0  # for review app when built
```

---

### B14 · 🔵 LOW — Archive Folder Should Be Deleted
**Status**: 🔧 Pending

`archive/ingest_v1.py` and `archive/ingest_v2.py` have known bugs documented in A6 and A7. They are referenced by contributors as prior-art but carry misleading patterns (file-move inside loop, confirmed_barcode not applied to DB rows). Git history preserves them with full context — the `archive/` folder adds confusion, not value.

**Fix:** `git rm -r archive/` and reference the commit hash in this document if historical review is needed.

---

## Part C — Priority Fix Order

| Priority | Severity | Issue | File | Status |
|----------|----------|-------|------|--------|
| 1 | 🔴 | Run pipeline on one real image end-to-end before any batch | `ingest.py` | ❌ |
| 2 | 🔴 | Fix `confirmed_barcode` applied to all products in multi-product images | `ingest.py` | 🔧 |
| 3 | 🟠 | Fix name capitalization regex (breaks acronyms in mixed names) | `ingest.py` | 🔧 |
| 4 | 🟠 | Fix prompt "set to 0" vs scientific audit zero-detection contradiction | `ingest.py` | 🔧 |
| 5 | 🟠 | Rewrite `dev_test.py` against current schema with isolated test DB | `dev_test.py` | ❌ |
| 6 | 🔴 | Remove fake barcode from `dev_test.py` | `dev_test.py` | ❌ |
| 7 | 🔴 | Upload raw images to Supabase Storage in Bronze layer | `ingest.py` | 🔧 |
| 8 | 🟠 | Add `barcode_source` field (`HARD_SCAN` / `AI_INFERRED`) | `ingest.py` | 🔧 |
| 9 | 🟠 | Upgrade scientific audit to confidence-score system | `ingest.py` | 🔧 |
| 10 | 🟠 | Fix allergen keyword list (word boundaries + missing terms) | `ingest.py` | 🔧 |
| 11 | 🟠 | Design canonical food linking workflow | DB + new file | ❌ |
| 12 | 🟡 | Add corrupt file guard before Gemini upload | `ingest.py` | ❌ |
| 13 | 🟡 | Investigate barcode detection miss rate (~29%) with contrast pre-processing | `ingest.py` | 🔧 |
| 14 | 🟡 | Build minimum HITL review interface (CLI then Streamlit) | new file | ❌ |
| 15 | 🟡 | Fix `barcode_scanner.py` CSV overwrite (timestamped filename) | `barcode_scanner.py` | ❌ |
| 16 | 🟡 | Add `raw_photos/` and `photos/` to `.gitignore` | `.gitignore` | ❌ |
| 17 | 🔵 | Add `requirements.txt` | new file | ❌ |
| 18 | 🔵 | Delete `archive/` folder (git has history) | `archive/` | ❌ |
| 19 | 🔵 | Extract `is_valid_ean13` into `utils.py` | new file | ❌ |
| 20 | 🔵 | Fix `salt_g` conversion factor (`2.5424` → `2.5`) | `ingest.py` | 🔧 |
| 21 | 🔵 | Fix `normalize_quantity` thousand-separator regex | `ingest.py` | 🔧 |
| 22 | 🟠 | Two-pass LLM prompting (localise → transcribe) | `ingest.py` | ❌ |
| 23 | 🟠 | Decision: add price tracking back to Gemini schema or accept gap | `ingest.py` | ❌ |

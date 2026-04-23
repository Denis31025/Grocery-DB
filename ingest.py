import os
import sys
import copy
import json
import time
import re
import shutil
from datetime import datetime
from dotenv import load_dotenv
from PIL import Image, ExifTags
from pyzbar.pyzbar import decode
from pillow_heif import register_heif_opener
from google import genai
from google.genai import types
from supabase import create_client

register_heif_opener()
load_dotenv()

# --- 1. ENV GUARD ---
API_KEY      = os.getenv("GEMINI_API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

_missing = [k for k, v in {
    "GEMINI_API_KEY": API_KEY,
    "SUPABASE_URL":   SUPABASE_URL,
    "SUPABASE_KEY":   SUPABASE_KEY,
}.items() if not v]
if _missing:
    raise EnvironmentError(f"Missing env vars: {', '.join(_missing)}. Check your .env file.")

IMAGE_FOLDER = "./photos"
MODEL_NAME   = "gemini-2.5-flash"

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
client   = genai.Client(api_key=API_KEY)


# --- 2. ALLERGEN PARSING ---
_ALLERGEN_KEYWORDS = {
    "gluten":    ["gluten", "wheat", "flour", "barley", "rye", "oat", "spelt"],
    "dairy":     ["milk", "cream", "cheese", "butter", "yogurt", "whey", "lactose", "dairy"],
    "eggs":      ["egg"],
    "tree_nuts": ["almond", "cashew", "walnut", "pecan", "pistachio", "hazelnut", "macadamia"],
    "peanuts":   ["peanut", "groundnut"],
    "soy":       ["soy", "soya", "tofu"],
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
    return sorted(tag for tag, kws in _ALLERGEN_KEYWORDS.items() if any(kw in text for kw in kws))


# --- 3. QUANTITY NORMALIZATION ---
def normalize_quantity(quantity_str):
    if not quantity_str:
        return None
    match = re.search(r"(\d+[.,]?\d*)\s*([a-zA-Z]+)", str(quantity_str).lower())
    if not match:
        return None
    val  = float(match.group(1).replace(',', '.'))
    unit = match.group(2)
    if unit in ['kg', 'kilogram', 'kilograme']:
        return val * 1000
    if unit in ['l', 'litru', 'liter']:
        return val * 1000
    if unit in ['g', 'grame', 'gram', 'ml', 'mililitri']:
        return val
    return val


# --- 4. EAN-13 VALIDATION ---
def is_valid_ean13(ean):
    if not ean or not str(ean).isdigit() or len(str(ean)) != 13:
        return False
    digits      = [int(d) for d in str(ean)]
    odd_sum     = sum(digits[i] for i in range(0, 12, 2))
    even_sum    = sum(digits[i] for i in range(1, 12, 2)) * 3
    check_digit = (10 - ((odd_sum + even_sum) % 10)) % 10
    return check_digit == digits[12]

def scan_for_barcode(image_path):
    try:
        img = Image.open(image_path).convert('RGB')
        for obj in decode(img):
            data = obj.data.decode('utf-8')
            if is_valid_ean13(data):
                return data
    except Exception as e:
        print(f"     ⚠️  Barcode scan error: {e}")
    return None


# --- 5. PHOTO TIMESTAMP (EXIF-first, mtime fallback) ---
def get_photo_timestamp(image_path):
    try:
        with Image.open(image_path) as img:
            exif    = img._getexif() or {}
            tag_map = {v: k for k, v in ExifTags.TAGS.items()}
            raw_dt  = exif.get(tag_map.get("DateTimeOriginal"))
            if raw_dt:
                return datetime.strptime(raw_dt, "%Y:%m:%d %H:%M:%S").isoformat()
    except Exception:
        pass
    return datetime.fromtimestamp(os.path.getmtime(image_path)).isoformat()


# --- 6. SCIENTIFIC AUDIT (Atwater) ---
def perform_scientific_audit(nut):
    p            = nut.get("protein_g", 0) or 0
    c            = nut.get("carbs_g", 0) or 0
    f            = nut.get("total_fat_g", 0) or 0
    reported_cal = nut.get("calories_kcal", 0) or 0

    if p == 0 and c == 0 and f == 0 and reported_cal == 0:
        return False, "All macros and calories are zero — likely extraction failure."
    if (p + c + f) > 100:
        return False, f"Impossible macros: {round(p + c + f, 1)}g per 100g."
    if reported_cal > 0:
        calculated_cal = (p * 4) + (c * 4) + (f * 9)
        deviation      = abs(reported_cal - calculated_cal) / reported_cal
        if deviation > 0.15:
            return False, f"Caloric mismatch: reported {reported_cal}, calculated {round(calculated_cal, 1)} ({deviation:.0%})."
    return True, None


# --- 7. NUTRITION HELPERS ---
_NUTRITION_FIELDS = {
    "calories_kcal", "protein_g", "total_fat_g",
    "saturated_fat_g", "carbs_g", "sugar_g", "sodium_mg",
}

def _floats_equal(a, b, tol=0.01):
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= tol

def nutrition_has_changed(existing_row, new_nut_row):
    fields = ["energy_kcal", "protein_g", "fat_g", "saturated_fat_g",
              "carbs_g", "sugar_g", "salt_g", "sodium_mg"]
    return any(not _floats_equal(existing_row.get(f), new_nut_row.get(f)) for f in fields)

def _r1(v):
    if v is None:
        return None
    r = round(float(v), 1)
    return int(r) if r == int(r) else r

def build_nutrition_row(nut):
    sodium_mg = nut.get("sodium_mg") or 0
    return {
        "energy_kcal":     _r1(nut.get("calories_kcal")),
        "protein_g":       _r1(nut.get("protein_g")),
        "fat_g":           _r1(nut.get("total_fat_g")),
        "saturated_fat_g": _r1(nut.get("saturated_fat_g")),
        "carbs_g":         _r1(nut.get("carbs_g")),
        "sugar_g":         _r1(nut.get("sugar_g")),
        "sodium_mg":       _r1(sodium_mg) if sodium_mg else None,
        "salt_g":          round(sodium_mg * 2.5424 / 1000, 2) if sodium_mg else None,
    }


# --- 8. STANDARDIZE ---
def standardize_data(item, confirmed_barcode=None):
    item = copy.deepcopy(item)
    ing  = item.get("branded_ingredient", {})
    nut  = item.get("branded_ingredient_nutrition", {})

    flag_reasons = []
    needs_review = False

    # Barcode — prefer hardware scanner result
    barcode = confirmed_barcode or ing.get("barcode")
    if barcode and not is_valid_ean13(barcode):
        print(f"     ⚠️  Checksum failed for {barcode}. Nulling.")
        barcode = None
        flag_reasons.append("Barcode checksum failed.")
    if not barcode:
        needs_review = True
        flag_reasons.append("No valid barcode.")
    ing["barcode"] = barcode

    # Whitelist nutrition fields
    clean_nut = {k: v for k, v in nut.items() if k in _NUTRITION_FIELDS}

    # Scientific audit
    is_valid, reason = perform_scientific_audit(clean_nut)
    if not is_valid:
        needs_review = True
        flag_reasons.append(reason)

    # Core data
    if not ing.get("name"):
        needs_review = True
        flag_reasons.append("Missing product name.")

    # Name formatting — preserve acronyms (UHT, ECO), capitalise rest
    if ing.get("name"):
        name = ing["name"].strip()
        if not re.match(r'^[A-Z]{2,}$', name):
            ing["name"] = name.capitalize()

    # unit_weight → numeric grams
    ing["unit_weight"] = normalize_quantity(ing.get("unit_weight_g"))

    item["branded_ingredient"]            = ing
    item["branded_ingredient_nutrition"]  = clean_nut
    item["_needs_review"]                 = needs_review
    item["_flag_reason"]                  = " ".join(flag_reasons) if flag_reasons else None
    return item


# --- 9. GEMINI SCHEMA ---
_response_schema = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "branded_ingredient": {
                "type": "OBJECT",
                "properties": {
                    "name":          {"type": "STRING"},
                    "brand":         {"type": "STRING"},
                    "barcode":       {"type": "STRING", "nullable": True},
                    "allergens":     {"type": "STRING", "nullable": True},
                    "unit_weight_g": {"type": "STRING"},
                    "category":      {"type": "STRING"},
                },
                "required": ["name", "brand", "unit_weight_g", "category"],
            },
            "branded_ingredient_nutrition": {
                "type": "OBJECT",
                "properties": {
                    "calories_kcal":   {"type": "NUMBER"},
                    "protein_g":       {"type": "NUMBER"},
                    "total_fat_g":     {"type": "NUMBER"},
                    "saturated_fat_g": {"type": "NUMBER"},
                    "carbs_g":         {"type": "NUMBER"},
                    "sugar_g":         {"type": "NUMBER"},
                    "sodium_mg":       {"type": "NUMBER"},
                },
                "required": [
                    "calories_kcal", "protein_g", "total_fat_g",
                    "saturated_fat_g", "carbs_g", "sodium_mg",
                ],
            },
        },
    },
}


# --- 10. DB INSERT ---
def insert_branded_food(item, store_brand):
    ing     = item["branded_ingredient"]
    nut     = item["branded_ingredient_nutrition"]
    barcode = ing.get("barcode")

    # Dedup on barcode — update nutrition if changed, skip if unchanged
    if barcode:
        existing = supabase.table("branded_foods").select("id").eq("barcode", barcode).execute()
        if existing.data:
            food_id     = existing.data[0]["id"]
            current_nut = (
                supabase.table("branded_foods_nutrition")
                .select("*").eq("canonical_food_id", food_id).eq("is_current", True)
                .execute()
            )
            new_nut_row = build_nutrition_row(nut)
            if current_nut.data and not nutrition_has_changed(current_nut.data[0], new_nut_row):
                print(f"     ✓  {ing.get('name')} already up to date.")
                return food_id
            if current_nut.data:
                supabase.table("branded_foods_nutrition") \
                    .update({"is_current": False}) \
                    .eq("id", current_nut.data[0]["id"]) \
                    .execute()
            supabase.table("branded_foods_nutrition").insert({
                "canonical_food_id": food_id,
                "name":       ing.get("name"),
                "source":     "photo_scan",
                "is_current": True,
                **new_nut_row,
            }).execute()
            print(f"     🔄  Nutrition updated: {ing.get('name')}")
            return food_id

    # New product
    food_res = supabase.table("branded_foods").insert({
        "name":          ing.get("name"),
        "brand":         ing.get("brand"),
        "store_brand":   store_brand,
        "barcode":       barcode,
        "category":      ing.get("category"),
        "unit_weight":   ing.get("unit_weight"),
        "allergen_tags": parse_allergens(ing.get("allergens")),
    }).execute()
    food_id = food_res.data[0]["id"]

    supabase.table("branded_foods_nutrition").insert({
        "canonical_food_id": food_id,
        "name":       ing.get("name"),
        "source":     "photo_scan",
        "is_current": True,
        **build_nutrition_row(nut),
    }).execute()

    print(f"     ✅ Inserted: {ing.get('name')} (barcode: {barcode or 'none'})")
    return food_id


# --- 11. PIPELINE ---
def process_image(image_path, store_brand):
    filename = os.path.basename(image_path)
    print(f"\n🚀 {store_brand} / {filename}")

    confirmed_barcode = scan_for_barcode(image_path)
    if confirmed_barcode:
        print(f"     ✅ Barcode (scanner): {confirmed_barcode}")
        barcode_instruction = (
            f"CONFIRMED EAN-13 barcode from hardware scanner: {confirmed_barcode}. "
            f"Use this exact value — do not alter it."
        )
    else:
        print(f"     ⚠️  No barcode from scanner. Relying on Gemini.")
        barcode_instruction = (
            "No barcode detected by scanner. Extract from the image only if all 13 digits "
            "are clearly visible. Otherwise set barcode to null."
        )

    prompt = f"""
Extract ALL products visible in this grocery store shelf image.
{barcode_instruction}

RULES:
1. Only transcribe data that is visually readable. Never guess or invent values.
2. If any nutrition field is unreadable, set it to 0.
3. All nutrition values must be per 100g or per 100ml (standard EU label).
4. Sodium (mg) = Salt (g) ÷ 2.5 × 1000. Use whichever unit is printed on the label.
5. If multiple products are visible, return one object per product.
"""

    extracted_data = None
    for attempt in range(3):
        sample_file = None
        try:
            sample_file    = client.files.upload(file=image_path)
            response       = client.models.generate_content(
                model=MODEL_NAME,
                contents=[sample_file, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=_response_schema,
                ),
            )
            extracted_data = json.loads(response.text)
            if isinstance(extracted_data, dict):
                extracted_data = [extracted_data]
            break
        except Exception as e:
            if attempt < 2:
                print(f"     ⚠️  API error, retrying in 10s... ({e})")
                time.sleep(10)
            else:
                print(f"  ❌ AI extraction failed after 3 attempts: {e}")
                return
        finally:
            if sample_file:
                try:
                    client.files.delete(name=sample_file.name)
                except Exception:
                    pass

    if not extracted_data:
        print("  ❌ No data extracted.")
        return

    # Bronze backup — raw Gemini JSON, always written regardless of validation result
    try:
        supabase.table("bronze_raw_extractions").insert({
            "source_image_name": filename,
            "store_brand":       store_brand,
            "raw_gemini_json":   extracted_data,
        }).execute()
        print(f"     💾 Bronze saved.")
    except Exception as e:
        print(f"  ⚠️  Bronze write failed (continuing): {e}")

    needs_review_overall = False
    for raw_item in extracted_data:
        item = standardize_data(raw_item, confirmed_barcode=confirmed_barcode)
        ing  = item["branded_ingredient"]

        if not ing.get("name"):
            print(f"     ✗  Skipped — no product name.")
            needs_review_overall = True
            continue

        if item["_needs_review"]:
            needs_review_overall = True
            print(f"     ⚠️  Flagged ({item['_flag_reason']}) — inserting anyway.")

        try:
            insert_branded_food(item, store_brand)
        except Exception as e:
            print(f"  ❌ Insert failed for '{ing.get('name')}': {e}")
            needs_review_overall = True

    dest_dir = os.path.join(
        "./needs_review" if needs_review_overall else "./completed",
        store_brand,
    )
    os.makedirs(dest_dir, exist_ok=True)
    try:
        shutil.move(image_path, os.path.join(dest_dir, filename))
    except Exception as e:
        print(f"  ⚠️  Could not move '{filename}': {e}")


if __name__ == "__main__":
    for root, dirs, files in os.walk(IMAGE_FOLDER):
        store_brand = os.path.basename(root).capitalize()
        if store_brand.lower() in ["photos", "completed", "needs_review"]:
            continue
        for f in sorted(files):
            if f.lower().endswith(('.png', '.jpg', '.jpeg', '.heic', '.webp')):
                process_image(os.path.join(root, f), store_brand)
                time.sleep(5)

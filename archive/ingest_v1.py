import os
import json
import time
import re
import shutil
from datetime import datetime
from dotenv import load_dotenv
from google import genai
from google.genai import types
from supabase import create_client

# 1. Configuration
load_dotenv()
API_KEY = os.getenv("GEMINI_API_KEY")
IMAGE_FOLDER = "./photos"
MODEL_NAME = 'gemini-2.5-flash'

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
client = genai.Client(api_key=API_KEY)

# --- 🛡️ THE BULLETPROOF GUARD ---
def is_valid_ean13(ean):
    if not ean or not str(ean).isdigit() or len(str(ean)) != 13:
        return False
    digits = [int(d) for d in str(ean)]
    odd_sum = sum(digits[::2][:-1])
    even_sum = sum(digits[1::2]) * 3
    total = odd_sum + even_sum
    check_digit = (10 - (total % 10)) % 10
    return check_digit == digits[-1]

def standardize_data(item):
    ing = item.get("branded_ingredient", {})
    price = item.get("price_info", {})
    nut = item.get("branded_ingredient_nutrition", {})
    integrity = item.get("data_integrity", {})

    if "needs_human_review" not in integrity:
        integrity["needs_human_review"] = False
    if "flag_reason" not in integrity:
        integrity["flag_reason"] = None

    # Gate 1: Barcode Missing or Checksum Failure
    barcode = ing.get("barcode")
    if not barcode:
        integrity["needs_human_review"] = True
        reason = integrity.get("flag_reason") or ""
        integrity["flag_reason"] = f"{reason} Barcode missing from image.".strip()
    elif not is_valid_ean13(barcode):
        print(f"     ⚠️ Checksum Failed for {barcode}. Flagging for review.")
        ing["barcode"] = None 
        integrity["needs_human_review"] = True
        reason = integrity.get("flag_reason") or ""
        integrity["flag_reason"] = f"{reason} Barcode checksum failed.".strip()

    # Gate 2: The Macros Math Check
    total_macros = nut.get("protein_g", 0) + nut.get("carbs_g", 0) + nut.get("total_fat_g", 0)
    if total_macros > 105: 
        integrity["needs_human_review"] = True
        reason = integrity.get("flag_reason") or ""
        integrity["flag_reason"] = f"{reason} Impossible macros: Sum is {total_macros}g per 100g.".strip()

    # Gate 3: Missing Critical Data
    if not ing.get("name") or nut.get("calories_kcal") is None:
        integrity["needs_human_review"] = True
        reason = integrity.get("flag_reason") or ""
        integrity["flag_reason"] = f"{reason} Missing core nutritional or naming data.".strip()

    # Formatting Cleanups
    if ing.get("name"):
        name = ing["name"].strip()
        if not re.match(r'^[A-Z]{2,3}$', name):
            ing["name"] = name.capitalize()
        
    if ing.get("simplified_name"):
        s_name = ing["simplified_name"].lower()
        adjectives = ["extra", "cremoasa", "creamy", "maturata", "cremos", "premium", "deluxe", "veche"]
        pattern = re.compile(r'\b(' + '|'.join(adjectives) + r')\b', re.IGNORECASE)
        ing["simplified_name"] = pattern.sub('', s_name).strip().capitalize()

    if price.get("branch_info"):
        branch = price["branch_info"].strip()
        if len(branch.split()) > 4 or "valabil" in branch.lower():
            price["branch_info"] = None

    if ing.get("allergens"):
        ing["allergens"] = ing["allergens"].replace("Milk", "Dairy").replace("milk", "dairy")

    item["data_integrity"] = integrity
    return item

# --- 🛰️ Schema & Prompt ---
response_schema = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "branded_ingredient": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "brand": {"type": "STRING"},
                    "simplified_name": {"type": "STRING"},
                    "barcode": {"type": "STRING", "nullable": True},
                    "allergens": {"type": "STRING", "nullable": True},
                    "unit_weight_g": {"type": "STRING"},
                    "category": {"type": "STRING"},
                    "subcategory": {"type": "STRING"}
                },
                "required": ["name", "brand", "simplified_name", "unit_weight_g", "category", "subcategory"]
            },
            "branded_ingredient_nutrition": {
                "type": "OBJECT",
                "properties": {
                    "calories_kcal": {"type": "NUMBER"}, 
                    "protein_g": {"type": "NUMBER"},
                    "total_fat_g": {"type": "NUMBER"},
                    "saturated_fat_g": {"type": "NUMBER"},
                    "carbs_g": {"type": "NUMBER"},
                    "sugar_g": {"type": "NUMBER"},
                    "sodium_mg": {"type": "NUMBER"} 
                },
                "required": ["calories_kcal", "protein_g", "total_fat_g", "saturated_fat_g", "carbs_g", "sodium_mg"]
            },
            "price_info": {
                "type": "OBJECT",
                "properties": {
                    "normal_price": {"type": "NUMBER", "nullable": True},
                    "sale_price": {"type": "NUMBER", "nullable": True},
                    "loyalty_price": {"type": "NUMBER", "nullable": True},
                    "branch_info": {"type": "STRING", "nullable": True},
                    "currency": {"type": "STRING", "default": "RON"}
                }
            },
            "data_integrity": {
                "type": "OBJECT",
                "properties": {
                    "image_quality": {
                        "type": "STRING", 
                        "description": "Rate the visibility of the text and barcode: CLEAR, BLURRY, PARTIAL_GLARE, CUT_OFF"
                    },
                    "needs_human_review": {
                        "type": "BOOLEAN",
                        "description": "Set to true if text is blurry, or if required data is missing."
                    },
                    "flag_reason": {
                        "type": "STRING",
                        "nullable": True,
                        "description": "If needs_human_review is true, explain exactly what is hard to read."
                    }
                },
                "required": ["image_quality", "needs_human_review"]
            }
        }
    }
}

prompt = """
Extract ALL products in the image.
ANTI-HALLUCINATION & INTEGRITY RULES:
1. ONLY transcribe data that is VISUALLY readable. Do not guess.
2. If text is blurry or cut off, set 'needs_human_review' to true and explain why.
3. If a barcode is not visible, or is cut off, set 'barcode' to null AND set 'needs_human_review' to true. Do NOT invent a barcode.
4. Verify every digit. An EAN-13 barcode has exactly 13 digits.
SCIENTIFIC NUTRITION: Sodium (mg) = Salt (g) / 2.5 * 1000.
"""

def process_image(image_path, root_brand):
    filename = os.path.basename(image_path)
    observed_at = datetime.fromtimestamp(os.path.getmtime(image_path)).isoformat()

    print(f"  -> Scanning {filename}...")
    
    # --- 1. API RESILIENCE: Retry Loop ---
    max_retries = 3
    for attempt in range(max_retries):
        try:
            sample_file = client.files.upload(file=image_path)
            response = client.models.generate_content(
                model=MODEL_NAME, 
                contents=[sample_file, prompt],
                config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=response_schema),
            )
            extracted_data = json.loads(response.text)
            if isinstance(extracted_data, dict): extracted_data = [extracted_data]
            break 
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"     ⚠️ API Error, retrying in 10s... ({e})")
                time.sleep(10)
            else:
                print(f"  ❌ Failed {filename} after 3 attempts: {e}")
                return 

    # --- 2. DATABASE INGESTION ---
    try:
        for raw_item in extracted_data:
            item = standardize_data(raw_item) 
            
            ing_data = item["branded_ingredient"]
            nut_data = item.get("branded_ingredient_nutrition", {})
            price_info = item.get("price_info", {})
            integrity = item.get("data_integrity", {})
            
            # Temporary ID Generation if Barcode is Missing
            barcode = ing_data.get("barcode") or f"ID-{root_brand}-{hash(ing_data.get('name'))%20000}"
            ing_data["barcode"] = barcode 
            
            branch = price_info.get("branch_info") or "null"
            s_res = supabase.table("stores").select("id").eq("brand_name", root_brand).eq("branch_info", branch).execute()
            s_id = s_res.data[0]["id"] if s_res.data else supabase.table("stores").insert({"brand_name": root_brand, "branch_info": branch}).execute().data[0]["id"]

            ing_res = supabase.table("branded_ingredient").select("id").eq("barcode", barcode).execute()
            
            if not ing_res.data and not barcode.startswith("ID-"):
                ing_res = supabase.table("branded_ingredient").select("id").eq("name", ing_data.get("name")).eq("brand", ing_data.get("brand")).execute()

            ing_id = ing_res.data[0]["id"] if ing_res.data else supabase.table("branded_ingredient").insert(ing_data).execute().data[0]["id"]

            nut_data["ingredient_id"] = ing_id
            nut_data["source"] = f"{root_brand} - {filename}"
            supabase.table("branded_ingredient_nutrition").insert(nut_data).execute()

            snap = {
                "ingredient_id": ing_id, "store_id": s_id,
                "normal_price": price_info.get("normal_price"),
                "sale_price": price_info.get("sale_price"),
                "loyalty_price": price_info.get("loyalty_price"),
                "price": price_info.get("loyalty_price") or price_info.get("sale_price") or price_info.get("normal_price"), 
                "observed_at": observed_at, "source_image": filename,
                "needs_review": integrity.get("needs_human_review", False),
                "review_reason": integrity.get("flag_reason")
            }
            supabase.table("product_snapshots").insert(snap).execute()
            
            status_icon = "⚠️ (Needs Review)" if integrity.get("needs_human_review") else "✅"
            print(f"     {status_icon} Ingested: {ing_data.get('name')} | Barcode: {barcode}")

        # --- 3. SUCCESS: Move file out of the processing queue ---
        completed_dir = os.path.join("./completed", root_brand)
        os.makedirs(completed_dir, exist_ok=True)
        shutil.move(image_path, os.path.join(completed_dir, filename))

    except Exception as e:
        print(f"  ❌ Database Error on {filename}: {e}")

if __name__ == "__main__":
    for root, dirs, files in os.walk(IMAGE_FOLDER):
        brand_folder = os.path.basename(root).capitalize()
        if brand_folder.lower() == "photos": continue
        for f in files:
            if f.lower().endswith(('.png', '.jpg', '.jpeg', '.heic', '.webp', '.jpg_large')):
                process_image(os.path.join(root, f), brand_folder)
                time.sleep(5)
```
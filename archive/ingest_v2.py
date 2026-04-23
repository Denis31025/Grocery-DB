import os
import json
import time
import re
import shutil
from dotenv import load_dotenv
from PIL import Image
from pyzbar.pyzbar import decode
from pillow_heif import register_heif_opener
from google import genai
from google.genai import types
from supabase import create_client

# Enable HEIC support for Pillow
register_heif_opener()

# --- 1. CONFIGURATION ---
load_dotenv()
API_KEY = os.getenv("GEMINI_API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
IMAGE_FOLDER = "./photos"
MODEL_NAME = 'gemini-2.5-flash'

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
client = genai.Client(api_key=API_KEY)

# --- 2. BULLETPROOF GUARDS ---
def is_valid_ean13(ean):
    if not ean or not str(ean).isdigit() or len(str(ean)) != 13:
        return False
    digits = [int(d) for d in str(ean)]
    odd_sum = sum(digits[::2][:-1])
    even_sum = sum(digits[1::2]) * 3
    check_digit = (10 - ((odd_sum + even_sum) % 10)) % 10
    return check_digit == digits[-1]

def scan_for_barcode(image_path):
    """Deterministic step: Find a barcode BEFORE asking the LLM."""
    try:
        img = Image.open(image_path).convert('RGB')
        decoded_objects = decode(img)
        for obj in decoded_objects:
            barcode_data = obj.data.decode('utf-8')
            if is_valid_ean13(barcode_data):
                return barcode_data 
    except Exception as e:
        print(f"     ⚠️ Barcode scan failed: {e}")
    return None

def standardize_data(item):
    ing = item.get("branded_ingredient", {})
    nut = item.get("branded_ingredient_nutrition", {})
    integrity = item.get("data_integrity", {})

    if "needs_human_review" not in integrity:
        integrity["needs_human_review"] = False
    if "flag_reason" not in integrity:
        integrity["flag_reason"] = None

    barcode = ing.get("barcode")
    if not barcode or not is_valid_ean13(barcode):
        ing["barcode"] = None 
        integrity["needs_human_review"] = True
        reason = integrity.get("flag_reason") or ""
        integrity["flag_reason"] = f"{reason} Missing/Invalid barcode.".strip()

    total_macros = nut.get("protein_g", 0) + nut.get("carbs_g", 0) + nut.get("total_fat_g", 0)
    if total_macros > 105: 
        integrity["needs_human_review"] = True
        reason = integrity.get("flag_reason") or ""
        integrity["flag_reason"] = f"{reason} Impossible macros: Sum is {total_macros}g.".strip()

    if not ing.get("name") or nut.get("calories_kcal") is None:
        integrity["needs_human_review"] = True
        reason = integrity.get("flag_reason") or ""
        integrity["flag_reason"] = f"{reason} Missing core data.".strip()

    item["data_integrity"] = integrity
    return item

# --- 3. SCHEMA ---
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
                    "image_quality": {"type": "STRING"},
                    "needs_human_review": {"type": "BOOLEAN"},
                    "flag_reason": {"type": "STRING", "nullable": True}
                },
                "required": ["image_quality", "needs_human_review"]
            }
        }
    }
}

# --- 4. THE PIPELINE ---
def process_image_pipeline(image_path, root_brand):
    filename = os.path.basename(image_path)
    print(f"\n🚀 Processing: {filename}")

    # STEP A: Deterministic Scan
    confirmed_barcode = scan_for_barcode(image_path)
    if confirmed_barcode:
        print(f"     ✅ Found Barcode via Scanner: {confirmed_barcode}")
        barcode_instruction = f"CRITICAL: The confirmed EAN-13 barcode is {confirmed_barcode}. Use this exact barcode."
    else:
        print(f"     ⚠️ No barcode found by scanner. Relying on Gemini.")
        barcode_instruction = "CRITICAL: No barcode detected. If clearly visible, extract it. Otherwise, set to null and flag for review. Do NOT invent a barcode."

    # STEP B: AI Extraction with Retry Logic
    prompt = f"""
    Extract ALL products in the image.
    {barcode_instruction}
    ANTI-HALLUCINATION & INTEGRITY RULES:
    1. ONLY transcribe data that is VISUALLY readable. Do not guess.
    2. If text is blurry or cut off, set 'needs_human_review' to true.
    """
    
    extracted_data = None
    max_retries = 3
    for attempt in range(max_retries):
        try:
            sample_file = client.files.upload(file=image_path)
            response = client.models.generate_content(
                model=MODEL_NAME, 
                contents=[sample_file, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", 
                    response_schema=response_schema
                ),
            )
            extracted_data = json.loads(response.text)
            if isinstance(extracted_data, dict): extracted_data = [extracted_data]
            break # Success, break out of loop
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"     ⚠️ API Error, retrying in 10s... ({e})")
                time.sleep(10)
            else:
                print(f"  ❌ AI Extraction Failed after 3 attempts: {e}")
                return

    if not extracted_data:
        print("  ❌ No data extracted.")
        return

    # STEP C: Write to BRONZE (Raw Backup)
    try:
        bronze_res = supabase.table("bronze_raw_extractions").insert({
            "source_image_name": filename,
            "brand_folder": root_brand,
            "raw_gemini_json": extracted_data
        }).execute()
        bronze_id = bronze_res.data[0]['id']
        print(f"     💾 Saved to Bronze Layer.")
    except Exception as e:
        print(f"  ❌ Bronze Database Error: {e}")
        return

    # STEP D: Validate and Write to SILVER (Staging)
    for raw_item in extracted_data:
        item = standardize_data(raw_item) 
        ing_data = item["branded_ingredient"]
        nut_data = item.get("branded_ingredient_nutrition", {})
        price_info = item.get("price_info", {})
        integrity = item.get("data_integrity", {})

        try:
            is_perfect = not integrity.get("needs_human_review")
            silver_status = "approved" if is_perfect else "pending"
            
            silver_res = supabase.table("silver_staging_products").insert({
                "bronze_reference_id": bronze_id,
                "source_image_name": filename,
                "store_brand": root_brand,
                "branch_info": price_info.get("branch_info"),
                "product_name": ing_data.get("name"),
                "barcode": ing_data.get("barcode"), 
                "nutrition_data": nut_data,
                "price_data": price_info,
                "needs_human_review": integrity.get("needs_human_review"),
                "flag_reason": integrity.get("flag_reason"),
                "review_status": silver_status
            }).execute()
            
            silver_id = silver_res.data[0]['id']
            status_icon = "✅ (Auto-Approved)" if is_perfect else "⚠️ (Needs Review)"
            print(f"     {status_icon} Saved to Silver: {ing_data.get('name')}")

            # 2. TRIGGER THE RPC
            if is_perfect:
                supabase.rpc('promote_silver_to_gold', {'p_silver_id': silver_id}).execute()
                print(f"     🏆 Promoted {ing_data.get('name')} to Gold Production Tables!")
                
                # MOVE TO COMPLETED
                dest_dir = os.path.join("./completed", root_brand)
                os.makedirs(dest_dir, exist_ok=True)
                shutil.move(image_path, os.path.join(dest_dir, filename))
            else:
                # MOVE TO NEEDS REVIEW
                dest_dir = os.path.join("./needs_review", root_brand)
                os.makedirs(dest_dir, exist_ok=True)
                shutil.move(image_path, os.path.join(dest_dir, filename))

        except Exception as e:
            print(f"  ❌ Database Workflow Error: {e}")

if __name__ == "__main__":
    for root, dirs, files in os.walk(IMAGE_FOLDER):
        brand_folder = os.path.basename(root).capitalize()
        if brand_folder.lower() in ["photos", "completed", "needs_review", "no_barcode"]: continue
        for f in files:
            if f.lower().endswith(('.png', '.jpg', '.jpeg', '.heic', '.webp', '.jpg_large')):
                process_image_pipeline(os.path.join(root, f), brand_folder)
                time.sleep(5)
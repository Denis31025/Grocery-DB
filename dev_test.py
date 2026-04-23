
import os
import json
import re
from datetime import datetime
from dotenv import load_dotenv
from google import genai
from google.genai import types
from supabase import create_client

# Credentials
load_dotenv()
API_KEY = os.getenv("GEMINI_API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

# Setup
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
client = genai.Client(api_key=API_KEY)

# Test File
IMAGE_PATH = "./photos/Lidl/IMG_6110.HEIC"
BRAND_NAME = "Lidl"

# --- 🛡️ THE BULLETPROOF GUARD ---
def is_valid_ean13(ean):
    if not ean or not str(ean).isdigit() or len(str(ean)) != 13:
        return False
    digits = [int(d) for d in str(ean)]
    odd_sum  = sum(digits[i] for i in range(0, 12, 2))
    even_sum = sum(digits[i] for i in range(1, 12, 2)) * 3
    check_digit = (10 - ((odd_sum + even_sum) % 10)) % 10
    return check_digit == digits[12]

def standardize_data(item):
    ing = item.get("branded_ingredient", {})
    price = item.get("price_info", {})
    
    # 1. Checksum Fidelity
    barcode = ing.get("barcode")
    if barcode and not is_valid_ean13(barcode):
        print(f"     ⚠️ Checksum Failed for {barcode}. Nulling for safety.")
        ing["barcode"] = None

    if ing.get("name"):
        name = ing["name"].strip()
        if not re.match(r'^[A-Z]{2,3}$', name):
            ing["name"] = name.capitalize()
    
    if ing.get("simplified_name"):
        s_name = ing["simplified_name"].lower()
        adjectives = ["extra", "cremoasa", "creamy", "maturata", "cremos", "premium", "deluxe"]
        pattern = re.compile(r'\b(' + '|'.join(adjectives) + r')\b', re.IGNORECASE)
        ing["simplified_name"] = pattern.sub('', s_name).strip().capitalize()

    if price.get("branch_info"):
        branch = price["branch_info"].strip()
        if len(branch.split()) > 4 or "valabil" in branch.lower():
            price["branch_info"] = None

    return item

# Schema
schema = {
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
                    "branch_info": {"type": "STRING", "nullable": True}
                }
            }
        }
    }
}

prompt = """
Extract ALL products. 
ANTI-HALLUCINATION BARCODE RULES:
1. ONLY transcribe barcodes that are VISUALLY readable in the image.
2. DO NOT guess barcodes based on product knowledge.
3. If no 13-digit code is visible, set 'barcode' to null.
4. EAN-13 must be 13 digits.
"""

def test():
    print(f"--- FIDELITY TEST - {IMAGE_PATH} ---")
    if not os.path.exists(IMAGE_PATH): return
    observed_at = datetime.fromtimestamp(os.path.getmtime(IMAGE_PATH)).isoformat()
    filename = os.path.basename(IMAGE_PATH)

    try:
        sample_file = client.files.upload(file=IMAGE_PATH)
        response = client.models.generate_content(
            model='gemini-2.5-flash', 
            contents=[sample_file, prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema),
        )
        data_list = json.loads(response.text)

        for raw_item in data_list:
            item = standardize_data(raw_item)
            ing_data = item.get("branded_ingredient", {})
            nut_data = item.get("branded_ingredient_nutrition", {})
            price_info = item.get("price_info", {})
            
            branch = price_info.get("branch_info") or "null"
            s_res = supabase.table("stores").select("id").eq("brand_name", BRAND_NAME).eq("branch_info", branch).execute()
            s_id = s_res.data[0]["id"] if s_res.data else supabase.table("stores").insert({"brand_name": BRAND_NAME, "branch_info": branch}).execute().data[0]["id"]

            barcode = ing_data.get("barcode") or f"ID-{BRAND_NAME}-{hash(ing_data.get('name'))%20000}"
            ing_data["barcode"] = barcode # SYNC
            res = supabase.table("branded_ingredient").select("id").eq("barcode", barcode).execute()
            i_id = res.data[0]["id"] if res.data else supabase.table("branded_ingredient").insert(ing_data).execute().data[0]["id"]

            nut_data["ingredient_id"] = i_id
            nut_data["source"] = f"FIDELITY - {filename}"
            supabase.table("branded_ingredient_nutrition").insert(nut_data).execute()

            snap = {
                "ingredient_id": i_id, "store_id": s_id,
                "normal_price": price_info.get("normal_price"),
                "sale_price": price_info.get("sale_price"),
                "loyalty_price": price_info.get("loyalty_price"),
                "price": price_info.get("loyalty_price") or price_info.get("sale_price") or price_info.get("normal_price"),
                "observed_at": observed_at, "source_image": filename
            }
            supabase.table("product_snapshots").insert(snap).execute()
            print(f"     ✅ Result: {ing_data.get('name')} | Barcode: {ing_data.get('barcode')} (Checked)")

    except Exception as e:
        print(f"Test Failed: {e}")

if __name__ == "__main__":
    test()

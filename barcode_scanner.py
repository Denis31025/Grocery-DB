import os
import csv
from pyzbar.pyzbar import decode
from PIL import Image
from pillow_heif import register_heif_opener

# 1. Enable HEIC support for Pillow
register_heif_opener()

# The parent folder containing all your store subfolders (e.g., Lidl, Kaufland)
# "." means it will search the folder the script is currently sitting in
ROOT_FOLDER = "./photos" 
OUTPUT_CSV = "barcode_database.csv"

# --- 🛡️ THE BULLETPROOF GUARD (Borrowed from your run_test.py) ---
def is_valid_ean13(ean):
    if not ean or not str(ean).isdigit() or len(str(ean)) != 13:
        return False
    digits = [int(d) for d in str(ean)]
    odd_sum  = sum(digits[i] for i in range(0, 12, 2))
    even_sum = sum(digits[i] for i in range(1, 12, 2)) * 3
    check_digit = (10 - ((odd_sum + even_sum) % 10)) % 10
    return check_digit == digits[12]

def scan_images():
    results = []
    print("🚀 Starting bulk scan of HEIC/JPG images across all folders...")

    # 2. os.walk goes through the main folder AND all subfolders
    for dirpath, _, filenames in os.walk(ROOT_FOLDER):
        for filename in filenames:
            if filename.lower().endswith(('.png', '.jpg', '.jpeg', '.heic')):
                full_path = os.path.join(dirpath, filename)
                store_folder = os.path.basename(dirpath) # Gets 'Lidl', 'Kaufland', etc.
                
                try:
                    # Open the image
                    img = Image.open(full_path)
                    
                    # FIX: Convert to RGB to make it "iterable" for pyzbar
                    # This ensures HEIC data is readable by the scanner
                    img_rgb = img.convert('RGB')
                    
                    # Decode barcodes from the RGB version
                    decoded_objects = decode(img_rgb)
                    
                    if decoded_objects:
                        for obj in decoded_objects:
                            barcode_data = obj.data.decode('utf-8')
                            
                            # Validate using your EAN-13 logic
                            if is_valid_ean13(barcode_data):
                                results.append([store_folder, filename, barcode_data])
                                print(f"✅ Found [{store_folder}]: {barcode_data}")
                            else:
                                print(f"⚠️ Invalid checksum: {barcode_data} in {filename}")
                    else:
                        print(f"❌ No barcode found in {filename}")
                        
                except Exception as e:
                    print(f"🚨 Error reading {full_path}: {e}")

    # 4. Save to a free CSV Database
    print("\n💾 Saving database...")
    with open(OUTPUT_CSV, mode='w', newline='', encoding='utf-8') as file:
        writer = csv.writer(file)
        writer.writerow(["Store Folder", "File Name", "Valid Barcode"])
        writer.writerows(results)

    print(f"🎉 Done! Extracted {len(results)} valid barcodes to {OUTPUT_CSV}")

if __name__ == "__main__":
    scan_images()

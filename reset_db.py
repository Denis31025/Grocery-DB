
import os
import sys
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

def cleanup():
    confirm = input("⚠️  This will DELETE ALL branded_foods and branded_foods_nutrition data. Type DELETE to confirm: ").strip()
    if confirm != "DELETE":
        print("Aborted.")
        sys.exit(0)

    print("--- Clearing branded_foods_nutrition...")
    supabase.table("branded_foods_nutrition").delete().neq("id", "00000000-0000-0000-0000-000000000000").execute()

    print("--- Clearing branded_foods...")
    supabase.table("branded_foods").delete().neq("id", "00000000-0000-0000-0000-000000000000").execute()

    print("✅ Done.")

if __name__ == "__main__":
    cleanup()

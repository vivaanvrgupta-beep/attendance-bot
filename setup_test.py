import base64
import os
from dotenv import load_dotenv
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
import gspread
from google.oauth2.service_account import Credentials

load_dotenv()

# 1. Generate Web Push VAPID Keys
private_key = ec.generate_private_key(ec.SECP256R1())
priv_bytes = private_key.private_numbers().private_value.to_bytes(32, "big")
pub_bytes = private_key.public_key().public_bytes(
    serialization.Encoding.X962,
    serialization.PublicFormat.UncompressedPoint,
)

print("\n--- COPY THESE INTO YOUR .env FILE ---")
print("VAPID_PUBLIC_KEY=" + base64.urlsafe_b64encode(pub_bytes).decode().rstrip("="))
print("VAPID_PRIVATE_KEY=" + base64.urlsafe_b64encode(priv_bytes).decode().rstrip("="))
print("--------------------------------------\n")

# 2. Test Google Sheets Connection
scopes = ["https://www.googleapis.com/auth/spreadsheets"]
creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
client = gspread.authorize(creds)

sheet = client.open_by_key(os.getenv("SHEET_ID"))
print("Connected to Sheet:", sheet.title)
print("Tabs found:", [ws.title for ws in sheet.worksheets()])
print("Timetable rows:", sheet.worksheet("Timetable").get_all_records())
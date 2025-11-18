import os
import json
import pytesseract
import cv2
import numpy as np
import pdfplumber
import asyncio
import google.generativeai as genai
from celery import Celery
from pdf2image import convert_from_path
from backend.database import SessionLocal, redis_client
from backend.models import Invoice, InvoiceStatus
from google.cloud import storage
import tempfile


REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
celery = Celery(__name__, broker=REDIS_URL, backend=REDIS_URL)

def deskew_image(image: np.ndarray) -> np.ndarray:
    if len(image.shape) == 3:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    else:
        gray = image
    gray = cv2.bitwise_not(gray)
    coords = np.column_stack(np.where(gray > 0))
    angle = cv2.minAreaRect(coords)[-1]
    if angle < -45:
        angle = -(90 + angle)
    else:
        angle = -angle
    (h, w) = image.shape[:2]
    center = (w // 2, h // 2)
    M = cv2.getRotationMatrix2D(center, angle, 1.0)
    rotated = cv2.warpAffine(image, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    return rotated

def preprocess_image_for_ocr(image_path: str):
    image = cv2.imread(image_path)
    deskewed_image = deskew_image(image)
    gray_image = cv2.cvtColor(deskewed_image, cv2.COLOR_BGR2GRAY)
    _, processed_image = cv2.threshold(gray_image, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return processed_image



def extract_structured_data(text_from_ocr: str) -> dict:
    """
    Uses the Gemini model to extract structured data from raw OCR text.
    """
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        print("Error: GOOGLE_API_KEY not found in environment.")
        return {}

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel('gemini-pro-latest')

    prompt = f"""
    You are an expert invoice processing system.
    Analyze the following raw text extracted from an invoice and return a clean, structured JSON object.
    The JSON object must have the following keys: "vendor_name", "invoice_number", "invoice_date", "total_amount", "tax_type", "tax_rate", "tax_amount", and "payment_method".
    - "vendor_name" should be a string.
    - "invoice_number" should be a string.
    - "invoice_date" should be a string in "YYYY-MM-DD" format. If you find a date, convert it.
    - "total_amount" must be a number (float), not a string. Remove any currency symbols.
    - "tax_type" should be a string (e.g., "GST", "VAT", "CGST+SGST").
    - "tax_rate" should be a number (float), representing the percentage (e.g., for 18%, return 18).
    - "tax_amount" must be a number (float).
    - "payment_method" should be a string (e.g., "Credit Card", "UPI", "Cash").
    - "currency" should be a 3-letter currency code (e.g., "INR", "USD", "EUR").
    - "is_paid": must be a boolean (true or false). If the text mentions a specific payment method like 'Credit Card', 'UPI', or explicitly contains words like 'Paid', 'Payment Received', or 'Amount Paid', set this to true. Otherwise, set it to false.
    If a value for any key is not found, the key's value must be null.
    Only return the JSON object, with no other text or explanations.

    Raw Text:
    ---
    {text_from_ocr}
    ---
    """
    try:
        response = model.generate_content(prompt)
        json_text = response.text.strip().replace("```json", "").replace("```", "")
        return json.loads(json_text)
    except Exception as e:
        print(f"Error during Gemini API call or JSON parsing: {e}")
        return {}



def extract_text_from_file(file_path: str, invoice_id: int):
    """
    Intelligently extracts text from a file, handling different types.
    """
    custom_config = r'--oem 3 --psm 3'

    if file_path.lower().endswith('.pdf'):
        try:
            with pdfplumber.open(file_path) as pdf:
                full_text = ""
                for page in pdf.pages:
                    width = page.width
                    height = page.height
                    left_boundary = (0, 0, width / 2, height)
                    right_boundary = (width / 2, 0, width, height)
                    left_text = page.crop(left_boundary).extract_text()
                    right_text = page.crop(right_boundary).extract_text()
                    page_text = (left_text or "") + "\n" + (right_text or "")
                    full_text += page_text + "\n"
            
            if full_text.strip():
                print(f"--- [Invoice ID: {invoice_id}] PDF is text-based. Extracted directly. ---")
                return full_text
        except Exception as e:
            print(f"--- [Invoice ID: {invoice_id}] Direct extraction failed: {e}. Falling back to OCR. ---")

        print(f"--- [Invoice ID: {invoice_id}] PDF is image-based. Using OCR. ---")
        images = convert_from_path(file_path, dpi=300)
        full_text = ""
        for i, img in enumerate(images):
            temp_img_path = f"/app/uploads/temp_{invoice_id}_page_{i}.png"
            img.save(temp_img_path, 'PNG')
            processed_image_data = preprocess_image_for_ocr(temp_img_path)
            full_text += pytesseract.image_to_string(processed_image_data, config=custom_config) + "\n"
            os.remove(temp_img_path)
        return full_text
            
    else: 
        print(f"--- [Invoice ID: {invoice_id}] File is an image. Using OCR. ---")
        processed_image_data = preprocess_image_for_ocr(file_path)
        return pytesseract.image_to_string(processed_image_data, config=custom_config)
    
def run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(None) 

# --- Configure GCS Client ---
storage_client = storage.Client()
BUCKET_NAME = os.getenv("GCS_BUCKET_NAME")

@celery.task
def process_invoice_task(invoice_id: int, file_path: str):
    db = SessionLocal()
    invoice = None
    task_status = "FAILED"
    structured_data = {} 

    try:
        invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
        if not invoice:
            print(f"Invoice not found for id {invoice_id}")
            return
        if not BUCKET_NAME:
            raise Exception("Cloud Storage bucket not configured in worker.")
        
        bucket = storage_client.bucket(BUCKET_NAME)
        blob = bucket.blob(file_path)
        
        # Use tempfile to securely create a temporary file
        with tempfile.NamedTemporaryFile(suffix=os.path.splitext(file_path)[1]) as temp_file:
            blob.download_to_filename(temp_file.name)
            print(f"--- [Invoice ID: {invoice_id}] Downloaded {file_path} to {temp_file.name} ---")

            # 2. Process the *temporary file*
            extracted_text = extract_text_from_file(temp_file.name, invoice_id)
        
        structured_data = extract_structured_data(extracted_text)
        print("--- Structured Data from LLM ---")
        print(structured_data)
        
        if structured_data:
            invoice.vendor_name = structured_data.get("vendor_name")
            invoice.invoice_number = structured_data.get("invoice_number")
            invoice.total_amount = structured_data.get("total_amount")
            invoice.tax_type = structured_data.get("tax_type")
            invoice.tax_rate = structured_data.get("tax_rate")
            invoice.tax_amount = structured_data.get("tax_amount")
            invoice.payment_method = structured_data.get("payment_method")
            invoice.currency = structured_data.get("currency")
            invoice.is_paid = structured_data.get("is_paid", False)
        
        invoice.status = InvoiceStatus.COMPLETED
        task_status = "COMPLETED" 
        db.commit()
        
        print(f"--- [Invoice ID: {invoice_id}] Finished processing: {invoice.filename} ---")
        
    except Exception as e:
        db.rollback()
        task_status = "FAILED"
        if invoice:
            try:
                invoice.status = InvoiceStatus.FAILED
                db.commit()
            except Exception as db_err:
                db.rollback()
                print(f"Failed to update invoice status to FAILED for ID {invoice_id}: {db_err}")
        print(f"Error during processing invoice {invoice_id}: {e}")

    finally:
        if invoice: 
            channel = f"events:{invoice.user_id}"
            message = json.dumps({
                "status": task_status, 
                "invoice_id": invoice.id, 
                "filename": invoice.filename
            })
            try:
                run_async(redis_client.publish(channel, message))
                print(f"--- [Invoice ID: {invoice_id}] Published status '{task_status}' to {channel} ---")
            except Exception as pub_err:
                print(f"Failed to publish status for invoice {invoice_id}: {pub_err}")
        
        db.close()

    return {"invoice_id": invoice_id, "status": task_status, "data": structured_data}
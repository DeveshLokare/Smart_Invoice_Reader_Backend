import os
import random
import json
import aiosmtplib
import asyncio
from fastapi import FastAPI, UploadFile, Depends, HTTPException, Request
from email.message import EmailMessage 
from sqlalchemy.orm import Session
from datetime import datetime
from jose import jwt, JWTError
from .auth import SECRET_KEY, ALGORITHM 
from .database import engine
from .worker import process_invoice_task 
from . import models, schemas, crud, auth, database, middleware
from sse_starlette.sse import EventSourceResponse
from typing import List
from google.cloud import storage # <-- Add this
import uuid # <-- Add this


async def send_otp_email(email: str, otp: str):
    message = EmailMessage()
    message["From"] = os.getenv("MAIL_FROM")
    message["To"] = email
    message["Subject"] = "Your OTP for Smart Invoice Reader"
    
    html_body = f"""
    <html>
      <body>
        <p>Your OTP for Smart Invoice Reader is:</p>
        <h3>{otp}</h3>
        <p>This OTP is valid for 10 minutes.</p>
      </body>
    </html>
    """
    message.set_content(html_body, subtype='html')

    try:
        await aiosmtplib.send(
            message,
            hostname=os.getenv("MAIL_SERVER"),
            port=int(os.getenv("MAIL_PORT", 587)),
            start_tls=True,
            username=os.getenv("MAIL_USERNAME"),
            password=os.getenv("MAIL_PASSWORD"),
        )
        print(f"--- OTP for {email}: {otp} ---") 
    except Exception as e:
        print(f"Failed to send email: {e}")
        
        raise HTTPException(status_code=500, detail="Failed to send OTP email.")




models.Base.metadata.create_all(bind=engine)
app = FastAPI() 
middleware.add_cors_middleware(app)
UPLOADS_DIR = "/app/uploads"


# Routes and Endpoints
@app.on_event("startup")
def on_startup():
    os.makedirs(UPLOADS_DIR, exist_ok=True)

# --- AUTH ROUTES ---
@app.post("/auth/signup")
async def signup_request_otp(user: schemas.UserCreate, db: Session = Depends(database.get_db)): # <-- Add async
    db_user = crud.get_user_by_email(db, email=user.email)
    if db_user:
        raise HTTPException(status_code=400, detail="An account with this email already exists.")
    
    otp = str(random.randint(100000, 999999))
    pending_user_data = {"otp": otp, "full_name": user.full_name}
    await database.redis_client.set(f"pending_signup:{user.email}", json.dumps(pending_user_data), ex=600)
    
    await send_otp_email(user.email, otp) # <-- Add await
    
    return {"message": "OTP has been sent to your email for verification."}


@app.post("/auth/verify", response_model=schemas.Token)
async def signup_verify_otp(request: schemas.VerifyOTPRequest, db: Session = Depends(database.get_db)):
    """
    Step 2 of Signup: User provides OTP, we create the account and return a token.
    """
    pending_data_str = await database.redis_client.get(f"pending_signup:{request.email}")
    if not pending_data_str:
        raise HTTPException(status_code=400, detail="Invalid or expired request. Please sign up again.")
        
    pending_user_data = json.loads(pending_data_str)
    
    if pending_user_data.get("otp") != request.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP.")

   
    user_to_create = schemas.UserCreate(
        email=request.email, 
        full_name=pending_user_data.get("full_name")
    )
    crud.create_user(db=db, user=user_to_create)
    
    
    await database.redis_client.delete(f"pending_signup:{request.email}")
    
    
    access_token = auth.create_access_token(data={"sub": request.email})
    return {"access_token": access_token, "token_type": "bearer"}

@app.post("/auth/login")
async def login_request_otp(request: schemas.LoginRequest, db: Session = Depends(database.get_db)):
    db_user = crud.get_user_by_email(db, email=request.email)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    otp = str(random.randint(100000, 999999))
    await database.redis_client.set(f"otp:{request.email}", otp, ex=600)
    
    await send_otp_email(request.email, otp) # <-- Add await
    
    return {"message": "OTP sent to your email for login."}

@app.post("/auth/login/verify", response_model=schemas.Token)
async def login_verify_otp(request: schemas.VerifyOTPRequest, db: Session = Depends(database.get_db)):
    stored_otp = await database.redis_client.get(f"otp:{request.email}")
    if not stored_otp or stored_otp.decode() != request.otp:
        raise HTTPException(status_code=400, detail="Invalid or expired OTP")
    
    await database.redis_client.delete(f"otp:{request.email}")
    
    access_token = auth.create_access_token(data={"sub": request.email})
    return {"access_token": access_token, "token_type": "bearer"}


# --- LOGOUT ROUTE ---

@app.post("/logout")
async def logout(request: Request, db: Session = Depends(database.get_db)):
    auth_header = request.headers.get('authorization')
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")

    token = auth_header.split("Bearer ")[1]
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        jti = payload.get("jti")
        exp = payload.get("exp")
        
        if not jti or not exp:
            raise HTTPException(status_code=401, detail="Invalid token")

        
        remaining_time = datetime.fromtimestamp(exp) - datetime.utcnow()
        
        
        await database.redis_client.set(f"jti:{jti}", "blocked", ex=remaining_time)
        
        return {"message": "Successfully logged out"}
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

# Home route   
@app.get("/")
def read_root():
    return {"message": "Invoice processing service is running!"}

# --- INVOICE ROUTES ---
# --- Configure GCS Client ---
storage_client = storage.Client()
BUCKET_NAME = os.getenv("GCS_BUCKET_NAME")

@app.post("/invoices/")
async def upload_invoice(
    file: UploadFile, 
    db: Session = Depends(database.get_db), 
    current_user: models.User = Depends(auth.get_current_user)
):
    if not BUCKET_NAME:
        raise HTTPException(status_code=500, detail="Cloud Storage bucket not configured.")

    # 1. Create a unique filename to prevent overwrites
    file_extension = os.path.splitext(file.filename)[1]
    unique_filename = f"{current_user.id}/{uuid.uuid4()}{file_extension}"
    
    # 2. Upload the file to Cloud Storage
    try:
        bucket = storage_client.bucket(BUCKET_NAME)
        blob = bucket.blob(unique_filename)
        
        # Read file into memory and upload
        file_content = await file.read()
        blob.upload_from_string(
            file_content,
            content_type=file.content_type
        )
    except Exception as e:
        print(f"Failed to upload to GCS: {e}")
        raise HTTPException(status_code=500, detail="Failed to upload file.")

    # 3. Save the *GCS path* to the database, not a local path
    new_invoice = models.Invoice(
        filename=file.filename, # Still save the original filename
        file_path=unique_filename, # Save the GCS object name
        user_id=current_user.id 
    )
    db.add(new_invoice)
    db.commit()
    db.refresh(new_invoice)

    # 4. Send the GCS path to the worker
    process_invoice_task.delay(new_invoice.id, unique_filename) # <-- Pass the GCS path
    
    return {
        "message": f"Invoice '{file.filename}' received and is now processing.",
        "invoice_id": new_invoice.id,
        "status": new_invoice.status
    }
# --- SSE ENDPOINT FOR REAL-TIME UPDATES ---
@app.get("/events")
async def sse_events(
    request: Request,
    current_user: models.User = Depends(auth.get_current_user)
):
    channel = f"events:{current_user.id}"
    print(f"SSE connection opened for channel: {channel}") 

    async def event_generator():
        pubsub = database.redis_client.pubsub()
        await pubsub.subscribe(channel)
        print(f"Subscribed to Redis channel: {channel}") 

        try:
            while True:
                if await request.is_disconnected():
                    print(f"Client disconnected from channel: {channel}") 
                    await pubsub.unsubscribe(channel)
                    break

                
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message and message["type"] == "message":
                    print(f"Received message from Redis: {message['data']}")
                    yield {"data": message["data"]}
                else:
                    # print(f"Polling channel {channel}, no message.")
                    pass 

                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            print(f"SSE Task cancelled for channel: {channel}")
            await pubsub.unsubscribe(channel)
            raise
        finally:
            print(f"Unsubscribing from Redis channel: {channel}")
            await pubsub.unsubscribe(channel)

    return EventSourceResponse(event_generator())

@app.get("/invoices", response_model=List[schemas.Invoice]) 
async def get_user_invoices(
    db: Session = Depends(database.get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """
    Fetches all invoices belonging to the currently logged-in user.
    """
    invoices = db.query(models.Invoice).filter(models.Invoice.user_id == current_user.id).order_by(models.Invoice.uploaded_at.desc()).all()
    return invoices
from sqlalchemy import Column, Integer, String, Float, DateTime, Enum, Boolean, ForeignKey
from sqlalchemy.orm import relationship
from .database import Base
import enum
from datetime import datetime


class InvoiceStatus(str, enum.Enum):
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"

class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    full_name = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

class Invoice(Base):
    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, index=True)

    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    user = relationship("User")
    
    filename = Column(String, index=True)
    file_path = Column(String, nullable=True)
    extracted_text = Column(String, nullable=True)
    status = Column(Enum(InvoiceStatus), default=InvoiceStatus.PROCESSING)
    
   
    vendor_name = Column(String, nullable=True)
    invoice_number = Column(String, nullable=True)
    total_amount = Column(Float, nullable=True)
    

    tax_type = Column(String, nullable=True)
    tax_rate = Column(Float, nullable=True)
    tax_amount = Column(Float, nullable=True)
    payment_method = Column(String, nullable=True)
    currency = Column(String, nullable=True)
    is_paid = Column(Boolean, default=False, nullable=False)
   
    
    uploaded_at = Column(DateTime, default=datetime.utcnow)
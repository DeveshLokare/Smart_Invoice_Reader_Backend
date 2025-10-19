
FROM python:3.9-slim


RUN apt-get update && apt-get install -y tesseract-ocr tesseract-ocr-eng  poppler-utils # <-- ADD THIS


WORKDIR /app


COPY ./backend/requirements.txt .


RUN pip install --no-cache-dir -r requirements.txt


COPY ./backend /app/backend

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "80", "--reload"]
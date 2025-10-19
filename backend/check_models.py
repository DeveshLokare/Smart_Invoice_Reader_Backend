
import os
import google.generativeai as genai

print("--- Checking available Gemini models ---")

api_key = os.getenv("GOOGLE_API_KEY")

if not api_key:
    print("Error: Could not find GOOGLE_API_KEY in environment.")
else:
    genai.configure(api_key=api_key)
    print("Found API Key. Listing models...\n")
    
    for model in genai.list_models():
        if 'generateContent' in model.supported_generation_methods:
            print(f"Model Name: {model.name}")

print("\n--- Check complete ---")
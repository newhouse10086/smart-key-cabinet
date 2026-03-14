import os
from pathlib import Path

from dotenv import load_dotenv
import uvicorn

load_dotenv(Path(__file__).resolve().parent / ".env")

if __name__ == "__main__":
    uvicorn.run("apps.cloud.main:app", host="0.0.0.0", port=int(os.getenv("CLOUD_PORT", "8000")), reload=False)


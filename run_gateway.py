import os
from pathlib import Path

from dotenv import load_dotenv
import uvicorn

load_dotenv(Path(__file__).resolve().parent / ".env")

if __name__ == "__main__":
    uvicorn.run("apps.gateway.main:app", host="0.0.0.0", port=int(os.getenv("GATEWAY_PORT", "8092")), reload=False)

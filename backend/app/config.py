import os
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = Path(__file__).resolve().parent.parent / "simulator.db"

CONTENT_PATH = Path(__file__).resolve().parent.parent / "content" / "learn.json"
GUIDES_PATH = CONTENT_PATH.with_name("guides.md")
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"

SECRET_PATH = Path(__file__).resolve().parent.parent / "jwt_secret.key"
SESSION_DAYS = 7
# Settings for hosting it somewhere other than your own computer.
HTTPS = os.environ.get("SIMULATOR_HTTPS") == "1"
HOSTS = os.environ.get("SIMULATOR_HOSTS", "127.0.0.1,localhost").split(",")
SHOW_DOCS = os.environ.get("SIMULATOR_DOCS") == "1"

# The AI Coach runs on Ollama. The first model writes the answers, the second finds the right passages.
OLLAMA_URL = os.environ.get("SIMULATOR_OLLAMA", "http://127.0.0.1:11434")
COACH_MODEL, SEARCH_MODEL = "qwen3:4b", "nomic-embed-text"

# The market is replayed this many days late. A multiple of 7 keeps weekdays aligned.
LAG_DAYS = 35
# Never download prices newer than this (SEBI's lag for educational use).
MIN_DATA_AGE_DAYS = 30
# Yahoo serves 2-minute candles for roughly the last 60 days.
MAX_INTRADAY_AGE_DAYS = 58
BAR_SECONDS = 120
REFRESH_SECONDS = 6 * 3600

DEFAULT_CASH_PAISE = 1_00_000_00  # Rs 1,00,000

assert LAG_DAYS >= MIN_DATA_AGE_DAYS and LAG_DAYS % 7 == 0

# symbol -> (Yahoo ticker, name, sector, tradable)
INSTRUMENTS = {
    "NIFTY50": ("^NSEI", "NIFTY 50", "Index", False),
    "SENSEX": ("^BSESN", "SENSEX", "Index", False),
    "RELIANCE": ("RELIANCE.NS", "Reliance Industries", "Energy", True),
    "TCS": ("TCS.NS", "Tata Consultancy Services", "IT", True),
    "INFY": ("INFY.NS", "Infosys", "IT", True),
    "WIPRO": ("WIPRO.NS", "Wipro", "IT", True),
    "HDFCBANK": ("HDFCBANK.NS", "HDFC Bank", "Banking", True),
    "ICICIBANK": ("ICICIBANK.NS", "ICICI Bank", "Banking", True),
    "SBIN": ("SBIN.NS", "State Bank of India", "Banking", True),
    "KOTAKBANK": ("KOTAKBANK.NS", "Kotak Mahindra Bank", "Banking", True),
    "AXISBANK": ("AXISBANK.NS", "Axis Bank", "Banking", True),
    "BAJFINANCE": ("BAJFINANCE.NS", "Bajaj Finance", "Finance", True),
    "HINDUNILVR": ("HINDUNILVR.NS", "Hindustan Unilever", "Consumer", True),
    "ITC": ("ITC.NS", "ITC", "Consumer", True),
    "TITAN": ("TITAN.NS", "Titan Company", "Consumer", True),
    "ASIANPAINT": ("ASIANPAINT.NS", "Asian Paints", "Consumer", True),
    "BHARTIARTL": ("BHARTIARTL.NS", "Bharti Airtel", "Telecom", True),
    "LT": ("LT.NS", "Larsen & Toubro", "Infrastructure", True),
    "NTPC": ("NTPC.NS", "NTPC", "Energy", True),
    "MARUTI": ("MARUTI.NS", "Maruti Suzuki", "Auto", True),
    "SUNPHARMA": ("SUNPHARMA.NS", "Sun Pharma", "Pharma", True),
    "TATASTEEL": ("TATASTEEL.NS", "Tata Steel", "Metals", True),
}

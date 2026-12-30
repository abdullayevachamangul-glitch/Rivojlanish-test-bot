import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")

ADMIN_IDS = [
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "812148481").split(",")
    if x.strip().isdigit()
]

REQUIRED_CHANNEL = "@Rivojlanish_maktabi1"
REQUIRED_GROUP = "@Rivojlanishmaktabi"

REFERRALS_FOR_MOCK_CREDIT = 3
MOCK_QUESTION_COUNT = 50
MOCK_SPECIALTY_COUNT = 35
MOCK_STANDARD_COUNT = 5
MOCK_PEDAGOGY_COUNT = 10
MOCK_DURATION_MINUTES = 75

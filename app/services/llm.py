from langchain_google_genai import ChatGoogleGenerativeAI
from app.core.config import settings
from app.services.copilot.telemetry import configure_telemetry, get_langfuse_callbacks

configure_telemetry()

llm = ChatGoogleGenerativeAI(
    model=settings.GEMINI_MODEL,
    google_api_key=settings.GOOGLE_API_KEY,
    temperature=0,
    callbacks=get_langfuse_callbacks() or None,
)
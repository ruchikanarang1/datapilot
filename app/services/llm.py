import os

from langchain_google_genai import ChatGoogleGenerativeAI
from app.core.config import settings


def build_chat_llm(
    model: str | None = None,
    *,
    location: str | None = None,
) -> ChatGoogleGenerativeAI:
    """Create a ChatGoogleGenerativeAI instance using Vertex AI or Gemini API key."""
    from app.services.copilot.telemetry import configure_telemetry, get_langfuse_callbacks

    configure_telemetry()
    model_name = model or settings.GEMINI_MODEL
    callbacks = get_langfuse_callbacks() or None

    use_vertex = settings.USE_VERTEX_AI or (
        bool(settings.GOOGLE_CLOUD_PROJECT) and not settings.GOOGLE_API_KEY
    )
    if use_vertex:
        if settings.GOOGLE_APPLICATION_CREDENTIALS:
            os.environ.setdefault(
                "GOOGLE_APPLICATION_CREDENTIALS",
                settings.GOOGLE_APPLICATION_CREDENTIALS,
            )
        return ChatGoogleGenerativeAI(
            model=model_name,
            vertexai=True,
            project=settings.GOOGLE_CLOUD_PROJECT,
            location=location or settings.GOOGLE_CLOUD_LOCATION,
            temperature=0,
            callbacks=callbacks,
        )

    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=settings.GOOGLE_API_KEY,
        temperature=0,
        callbacks=callbacks,
    )


llm = build_chat_llm()

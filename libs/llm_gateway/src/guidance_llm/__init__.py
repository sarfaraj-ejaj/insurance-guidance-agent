from guidance_core.settings import get_settings

from guidance_llm.errors import GatewayBusy, GatewayError, GatewayTimeout
from guidance_llm.fake import FakeGateway, RecordedCall
from guidance_llm.ollama import OllamaGateway
from guidance_llm.profile import Profile, load_profile
from guidance_llm.types import Completion, Message, ModelGateway, Task


def create_gateway() -> OllamaGateway:
    """Build the gateway for the profile and Ollama URL from ``guidance_core`` settings."""
    s = get_settings()
    return OllamaGateway(load_profile(s.model_profile), s.ollama_base_url)


__all__ = [
    "Completion",
    "FakeGateway",
    "GatewayBusy",
    "GatewayError",
    "GatewayTimeout",
    "Message",
    "ModelGateway",
    "OllamaGateway",
    "Profile",
    "RecordedCall",
    "Task",
    "create_gateway",
    "load_profile",
]

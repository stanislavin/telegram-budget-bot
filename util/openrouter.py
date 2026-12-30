import logging
import requests
import asyncio
import re

from util.config import (
    OPENROUTER_API_KEY,
    OPENROUTER_LLM_VERSION,
    OPENROUTER_FALLBACK_MODELS,
    OPENROUTER_URL,
    LOCAL_LLM_URL,
    LOCAL_LLM_MODEL,
    LOCAL_LLM_TIMEOUT,
    LOCAL_LLM_API_KEY,
    LLM_LOCAL_ONLY,
    DATABASE_URL,
    get_llm_prompt
)
from util.retry_handler import with_retry

logger = logging.getLogger(__name__)

# Define supported currencies
SUPPORTED_CURRENCIES = {'RSD', 'EUR', 'RUB', 'USD'}

VALID_SPENDING_TYPES = {'need', 'want', 'invest', 'wellbeing'}


def _currency_from_message(message: str) -> str | None:
    """Extract an explicitly stated currency from the user's message."""
    text = message.upper()
    for code in ('RUB', 'EUR', 'RSD', 'USD'):
        if re.search(rf'\b{code}\b', text):
            return code
    lowered = message.lower()
    if '€' in message:
        return 'EUR'
    if '₽' in message or 'руб' in lowered:
        return 'RUB'
    if 'динар' in lowered:
        return 'RSD'
    if '$' in message:
        return 'USD'
    return None


def _call_chat_completion(url, headers, model, messages, timeout=30):
    """Make a chat completion request and return (content, model)."""
    data = {"model": model, "messages": messages}
    response = requests.post(url, headers=headers, json=data, timeout=timeout)
    if 400 <= response.status_code < 500:
        raise ValueError(f"HTTP {response.status_code}: {response.text}")
    response.raise_for_status()
    content = response.json()['choices'][0]['message']['content'].strip()
    return content, model


def _build_provider_chain():
    """Build ordered list of (url, headers, model, timeout) from env vars (static fallback)."""
    chain = []

    # Preferred: local LLM (tailnet or proxy URL; Bearer key only if LOCAL_LLM_API_KEY is set)
    local_configured = bool(LOCAL_LLM_URL and LOCAL_LLM_MODEL)
    if local_configured:
        local_headers = {"Content-Type": "application/json"}
        if LOCAL_LLM_API_KEY:
            local_headers["Authorization"] = f"Bearer {LOCAL_LLM_API_KEY}"
        chain.append((LOCAL_LLM_URL, local_headers, LOCAL_LLM_MODEL, LOCAL_LLM_TIMEOUT))

    # LLM_LOCAL_ONLY: never call OpenRouter when a local model is configured
    if local_configured and LLM_LOCAL_ONLY:
        return chain

    # Fallback: OpenRouter models
    openrouter_headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/stanislavin/telegram-budget-bot",
    }
    for model in [OPENROUTER_LLM_VERSION] + OPENROUTER_FALLBACK_MODELS:
        chain.append((OPENROUTER_URL, openrouter_headers, model, 30))

    return chain


async def _build_provider_chain_dynamic(pool=None):
    """Build provider chain from DB settings with env var overrides.

    Args:
        pool: optional asyncpg pool to use (e.g. web API's own pool).
              If None, uses the bot's pool from util.postgres.

    Falls back to static _build_provider_chain() if DB is unavailable.
    """
    if not DATABASE_URL:
        return _build_provider_chain()

    try:
        from util.llm_settings import (
            get_enabled_settings,
            apply_env_overrides,
            build_provider_chain_from_settings,
        )
        if pool is None:
            from util.postgres import get_pool
            pool = await get_pool()
        settings = await get_enabled_settings(pool)
        settings = apply_env_overrides(settings)
        if LLM_LOCAL_ONLY and any(
            s["provider"] == "local" and s.get("enabled", True) for s in settings
        ):
            settings = [s for s in settings if s["provider"] == "local"]
        chain = build_provider_chain_from_settings(settings)
        if chain:
            return chain
    except Exception as e:
        logger.warning(f"Failed to load LLM settings from DB, using static config: {e}")

    return _build_provider_chain()


def _parse_openrouter_response(formatted_text: str):
    """Helper function to parse OpenRouter API response."""
    parts = formatted_text.split(',')
    if len(parts) == 5:
        amount = float(parts[0])
        currency = parts[1].upper()
        category = parts[2]
        spending_type = parts[3].strip().lower()
        description = parts[4]
    elif len(parts) == 4:
        # Backwards compatibility: no spending_type field
        amount = float(parts[0])
        currency = parts[1].upper()
        category = parts[2]
        spending_type = None
        description = parts[3]
    else:
        raise ValueError("Failed to parse OpenRouter response")

    # Ensure currency defaults to RUB if not specified or invalid
    if currency not in SUPPORTED_CURRENCIES:
        logger.warning(f"Invalid or ambiguous currency '{currency}' detected, defaulting to RUB")
        currency = 'RUB'

    # Validate spending_type
    if spending_type not in VALID_SPENDING_TYPES:
        logger.warning(f"Invalid spending_type '{spending_type}', defaulting to None")
        spending_type = None

    return amount, currency, category, spending_type, description


@with_retry(max_retries=1, error_message="Error processing with OpenRouter")
async def process_with_openrouter(message: str) -> tuple:
    """Process message using LLM and return formatted data and model used."""
    prompt = get_llm_prompt() + "\n\nDescription of expense is: " + message
    messages = [{"role": "user", "content": prompt}]

    chain = await _build_provider_chain_dynamic()

    last_error = None
    for url, headers, model, timeout in chain:
        try:
            logger.info(f"Attempting to process with model: {model}")
            content, used_model = await asyncio.to_thread(
                _call_chat_completion, url, headers, model, messages, timeout
            )
            parsed_data = _parse_openrouter_response(content)
            explicit_currency = _currency_from_message(message)
            if explicit_currency is None:
                # Never let the model invent a currency when the user did not state one.
                if parsed_data[1] != 'RUB':
                    logger.warning(
                        "No currency in message; overriding model currency %s with RUB",
                        parsed_data[1],
                    )
                parsed_data = (parsed_data[0], 'RUB', *parsed_data[2:])
            elif parsed_data[1] != explicit_currency:
                logger.warning(
                    "Model currency %s does not match message currency %s; using message currency",
                    parsed_data[1],
                    explicit_currency,
                )
                parsed_data = (parsed_data[0], explicit_currency, *parsed_data[2:])
            return parsed_data, used_model
        except Exception as e:
            logger.error(f"Error with model {model}: {str(e)}")
            last_error = str(e)
            continue

    raise RuntimeError(f"All models failed. Last error: {last_error}")

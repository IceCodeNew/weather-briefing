"""Compatibility metadata for the pinned any-llm SDK."""

UNSUPPORTED_JSON_OBJECT_PROVIDERS = frozenset(
    {
        "anthropic",
        "azure",
        "azureanthropic",
        "bedrock",
        "cerebras",
        "cohere",
        "gemini",
        "groq",
        "huggingface",
        "liner",
        "lmstudio",
        "mistral",
        "ollama",
        "sagemaker",
        "sarvam",
        "together",
        "vertexai",
        "vertexaianthropic",
        "watsonx",
        "xai",
    }
)

UNSUPPORTED_DEFAULT_HEADER_PROVIDERS = frozenset(
    {
        "azure",
        "bedrock",
        "cohere",
        "gemini",
        "huggingface",
        "liner",
        "lmstudio",
        "mistral",
        "ollama",
        "sagemaker",
        "sarvam",
        "vertexai",
        "watsonx",
        "xai",
    }
)

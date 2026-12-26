"""The reviewed API providers of Hermes: the only model settings, addresses and key files the kit accepts.

The host scripts and the scripts in the container load this file, so it uses only the standard library.
"""
import re

# Hermes v0.23.4 names, from hermes_cli/auth.py. azure-openai is the kit's own name for its azure-foundry.
PROVIDERS = {
    'openai': {
        'env': 'OPENAI_API_KEY', 'secret': 'openai-api-key',
        'model': {'provider': 'openai', 'base_url': 'https://api.openai.com/v1'}},
    'azure-openai': {
        'env': 'AZURE_FOUNDRY_API_KEY', 'secret': 'azure-openai-api-key',
        'model': {'provider': 'azure-foundry', 'base_url': 'https://{resource}.openai.azure.com/openai/v1',
                  'api_mode': 'chat_completions'}},
    'anthropic': {
        'env': 'ANTHROPIC_API_KEY', 'secret': 'anthropic-api-key',
        'model': {'provider': 'anthropic', 'base_url': 'https://api.anthropic.com'}},
}
# Only a host that uses them has these files. openai-api-key is on every host.
EXTRA_SECRETS = ('azure-openai-api-key', 'anthropic-api-key')
AZURE_RESOURCE = r'[a-z0-9][a-z0-9-]{0,61}[a-z0-9]'
# From _is_oauth_token() in agent/anthropic_credentials.py of Hermes v0.23.4, without sk-ant-admin: Hermes uses every
# other sk-ant- form as the login of a Claude plan. Check the list again when the Hermes pin changes.
ANTHROPIC_API_KEYS = ('sk-ant-api', 'sk-ant-usr', 'sk-ant-svc')


def problem(provider, resource):
    """What is wrong with HERMES_PROVIDER and HERMES_AZURE_RESOURCE ('' when it is absent), or None."""
    if provider not in PROVIDERS:
        return 'HERMES_PROVIDER: use openai, azure-openai or anthropic'
    if provider == 'azure-openai':
        if not re.fullmatch(AZURE_RESOURCE, resource):
            return 'HERMES_AZURE_RESOURCE: use only the name before .openai.azure.com, not an address'
    elif resource:
        return 'HERMES_AZURE_RESOURCE: only for HERMES_PROVIDER=azure-openai; remove the line'
    return None


def model(provider, resource):
    """The fixed model settings of Hermes for this provider, without the model name."""
    return {key: value.format(resource=resource) for key, value in PROVIDERS[provider]['model'].items()}


def key_problem(provider, value):
    """Why this value is not a key for this provider, or None. The text never contains the value."""
    if provider == 'openai' and value.startswith('sk-ant-'):
        return 'openai-api-key: this is an Anthropic key or token, not an OpenAI API key'
    if provider == 'azure-openai' and value.startswith('sk-'):
        return 'azure-openai-api-key: this is a key of another provider, not an Azure OpenAI key'
    if provider == 'anthropic' and not value.startswith(ANTHROPIC_API_KEYS):
        return 'anthropic-api-key: this is not an Anthropic API key. A Claude plan token or an admin key is refused'
    return None

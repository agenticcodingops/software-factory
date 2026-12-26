#!/bin/sh
# Shared by service startup and the one-shot recovery configurator.
API_SERVER_KEY=$(cat "/run/secrets/hermes_gateway_key")
export API_SERVER_KEY
for key in HERMES_DASHBOARD_BASIC_AUTH_PASSWORD HERMES_DASHBOARD_BASIC_AUTH_SECRET; do
    file=$(printf '%s' "$key" | tr '[:upper:]' '[:lower:]')
    value=$(cat "/run/secrets/$file")
    export "$key=$value"
done
# The names are those of hermes-providers.py. Compose mounts only the key file of the chosen provider.
case "${HERMES_PROVIDER:-openai}" in
    openai) key=OPENAI_API_KEY ;;
    azure-openai) key=AZURE_FOUNDRY_API_KEY ;;
    anthropic) key=ANTHROPIC_API_KEY ;;
    *) echo 'HERMES_PROVIDER: use openai, azure-openai or anthropic' >&2; exit 1 ;;
esac
value=$(cat "/run/secrets/provider_api_key")
export "$key=$value"

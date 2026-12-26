"""The reviewed provider table of Hermes. Every key-like value is generated in memory."""
import importlib.util
from pathlib import Path
import re
import secrets
import unittest

KIT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('hermes_providers', KIT / 'container/hermes-providers.py')
providers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(providers)


def anthropic_value(kind):
    return 'sk-ant-' + kind + secrets.token_hex(8)


class ProviderTests(unittest.TestCase):
    def test_each_provider_has_one_fixed_address(self):
        self.assertEqual(providers.model('openai', ''), {'provider': 'openai', 'base_url': 'https://api.openai.com/v1'})
        self.assertEqual(providers.model('azure-openai', 'demo-1'), {
            'provider': 'azure-foundry', 'base_url': 'https://demo-1.openai.azure.com/openai/v1', 'api_mode': 'chat_completions'})
        self.assertEqual(providers.model('anthropic', ''), {'provider': 'anthropic', 'base_url': 'https://api.anthropic.com'})

    def test_the_table_was_checked_against_the_pinned_hermes(self):
        pin = re.search(r'^FROM nousresearch/hermes-agent:(v[\d.]+)@', (KIT / 'Dockerfile.hermes').read_text(), re.M)[1]
        named = set(re.findall(r'Hermes (v\d+\.\d+\.\d+)', (KIT / 'container/hermes-providers.py').read_text()))
        self.assertEqual(named, {pin}, 'Check the names and the key forms in the new Hermes, then change the version in hermes-providers.py')

    def test_every_provider_has_the_key_file_that_compose_mounts(self):
        source = '  provider_api_key: {file: "./.secrets/${HERMES_PROVIDER:-openai}-api-key"}\n'
        self.assertIn(source, (KIT / 'compose.yaml').read_text())
        for name, item in providers.PROVIDERS.items():
            self.assertEqual(item['secret'], name + '-api-key')
        self.assertEqual({'openai-api-key', *providers.EXTRA_SECRETS}, {item['secret'] for item in providers.PROVIDERS.values()})

    def test_only_the_three_names_and_an_azure_resource_name_are_accepted(self):
        for provider, resource in (('openai', ''), ('anthropic', ''), ('azure-openai', 'ab'), ('azure-openai', 'a-1' + 'b' * 60)):
            with self.subTest(provider=provider, resource=resource):
                self.assertIsNone(providers.problem(provider, resource))
        for provider in ('', 'OpenAI', 'azure', 'azure-foundry', 'openrouter', 'openai\n'):
            with self.subTest(provider=provider):
                self.assertEqual(providers.problem(provider, ''), 'HERMES_PROVIDER: use openai, azure-openai or anthropic')
        for resource in ('', 'https://demo.openai.azure.com', 'https://x.openai.azure.com.evil.example', 'demo.openai.azure.com',
                         'demo.evil', 'demo/x', 'evil.example/', 'demo?', 'demo#', 'user@demo', 'Demo', '-demo', 'demo-', 'demo\n',
                         'a', 'a' * 64):
            with self.subTest(resource=resource):
                self.assertRegex(providers.problem('azure-openai', resource), '^HERMES_AZURE_RESOURCE: use only the name')
        for provider in ('openai', 'anthropic'):
            with self.subTest(provider=provider):
                self.assertRegex(providers.problem(provider, 'demo'), '^HERMES_AZURE_RESOURCE: only for .* remove the line$')

    def test_a_key_of_another_provider_or_a_plan_token_is_refused_without_its_value(self):
        plain = secrets.token_hex(32)
        self.assertIsNone(providers.key_problem('openai', 'sk-proj-' + plain))
        self.assertIsNone(providers.key_problem('azure-openai', plain))
        for kind in ('api03-', 'usr01-', 'svc01-'):
            self.assertIsNone(providers.key_problem('anthropic', anthropic_value(kind)))
        refused = [('openai', anthropic_value('oat01-')), ('openai', anthropic_value('api03-')),
                   ('azure-openai', 'sk-proj-' + plain), ('azure-openai', anthropic_value('api03-')),
                   ('anthropic', ''), ('anthropic', plain), ('anthropic', 'sk-proj-' + plain),
                   *(('anthropic', anthropic_value(kind)) for kind in ('oat01-', 'admin01-', 'new01-')),
                   *(('anthropic', prefix + plain) for prefix in ('eyJ', 'cc-', ' sk-ant-' + 'api03-'))]
        for provider, value in refused:
            with self.subTest(provider=provider, start=value[:9]):
                text = providers.key_problem(provider, value)
                self.assertTrue(text.startswith(providers.PROVIDERS[provider]['secret'] + ': '), text)
                self.assertFalse(value and value in text)

    def test_the_container_exports_the_names_of_the_table(self):
        pairs = dict(re.findall(r'^    ([a-z-]+)\) key=([A-Z_]+) ;;$', (KIT / 'container/hermes-secrets.sh').read_text(), re.M))
        self.assertEqual(pairs, {name: item['env'] for name, item in providers.PROVIDERS.items()})


if __name__ == '__main__':
    unittest.main()

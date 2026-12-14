from urllib.parse import urlsplit

from django.conf import settings
from django.core.checks import Error, Tags, register


@register(Tags.security)
def check_mcp_configuration(app_configs, **kwargs):
    if not settings.CHATGPT_MCP_ENABLED:
        return []
    try:
        parsed = urlsplit(settings.CHATGPT_MCP_ISSUER)
        local_http = settings.DEBUG and parsed.scheme == 'http' and parsed.hostname in {
            'localhost', '127.0.0.1', '::1',
        }
        parsed.port
        valid = (
            bool(parsed.hostname) and (parsed.scheme == 'https' or local_http)
            and not parsed.username and not parsed.password
            and not parsed.query and not parsed.fragment and not parsed.path
            and settings.CHATGPT_MCP_RESOURCE == settings.CHATGPT_MCP_ISSUER + '/mcp'
        )
    except ValueError:
        valid = False
    if not valid:
        return [Error(
            'CHATGPT_MCP_ISSUER must be an HTTPS origin (HTTP loopback only with DEBUG).',
            id='mcp_auth.E001',
        )]
    return []

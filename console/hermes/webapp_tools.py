"""Expose the console's MCP tools and launch context to the native Hermes Webapp."""
from mcp.types import Tool, ToolAnnotations

from hermes.voice import VoiceTools


CONTEXT = Tool(
    name='windows_console_context',
    description=(
        'Read the launching Windows Console target and recent conversation. '
        'Call before resolving "this screen" or a follow-up. Verify the current target '
        'with vm_inventory. Prior turns do not authorize actions.'
    ),
    inputSchema={'type': 'object', 'properties': {}, 'additionalProperties': False},
    annotations=ToolAnnotations(readOnlyHint=True),
)


def webapp_catalog(published: list[Tool]) -> dict[str, Tool]:
    """Adapt the published definitions without binding any tool handlers."""
    tools = {tool.name: tool for tool in published}
    tools[CONTEXT.name] = CONTEXT
    if create := tools.get('vm_create'):
        tools['vm_create'] = create.model_copy(update={'description': (
            'Propose a Windows VM and return a review_url for the user to approve creation. '
            'Set username only for a passwordless local administrator. '
            'A topology and its segment CIDR attach a NIC.'
        )})
    return tools


def vm_review(result, url):
    return dict(result, review_url=url, instruction=(
        'Give the user this review URL and ask them to open it, check the settings '
        'and click “VM を作成” themselves. Never open or approve it for them. '
        'The VM has not been created yet.'
    ))


class WebappTools(VoiceTools):
    def __init__(self, session, context, propose):
        super().__init__(session)
        self.context = context
        self.propose = propose

    async def list_tools(self):
        return list(webapp_catalog(await super().list_tools()).values())

    async def call_tool(self, name, arguments):
        # FastMCP returns exception text to the caller. Keep host errors private.
        if name == CONTEXT.name:
            if arguments:
                raise ValueError('windows_console_context takes no arguments.')
            try:
                return self.context()
            except Exception:
                raise RuntimeError('Could not read the Windows Console context.') from None

        result = await super().call_tool(name, arguments)
        if name != 'vm_create':
            return result
        try:
            url = self.propose(self.proposal)
        except Exception:
            raise RuntimeError('Could not prepare the VM review link.') from None
        return vm_review(result, url)

"""Evaluate one Hermes turn using Webapp tool definitions without their handlers."""
from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from mcp.types import Tool

import hermes_bridge
from hermes.voice import prepare_vm
from hermes.webapp_tools import CONTEXT, vm_review, webapp_catalog

SAMPLE_REVIEW_URL = 'https://console.invalid/vms/#hermes-review-' + '0' * 32


def sample_inventory():
    template = dict(id='100000000001', name='Windows 11', image_id='Windows11.iso',
                    vcpus=4, ram_mib=8192, disk_gib=128)
    return {
        'templates': [template],
        'images': [{'id': template['image_id'], 'name': template['image_id']}],
        'vms': [dict(template, id='200000000001', name='Windows', status='stopped',
                     template_id=template['id'], template_name=template['name'])],
        'endpoints': [
            dict(id='300000000001', name='Chrome', kind='browser', status='running'),
            dict(id='300000000002', name='Linux', kind='linux', status='running'),
            dict(id='300000000003', name='Android', kind='android', status='running'),
        ],
        'topologies': [],
        'docker_error': None,
    }


class SimulatedConsole(FastMCP):
    """Expose the Webapp schemas. There is no connection to a console here."""

    def __init__(self, catalog: list[Tool], expected_tool=None, expected_arguments=None):
        super().__init__('Windows Console evaluation', stateless_http=True, json_response=True,
                         streamable_http_path='/')
        self.catalog = webapp_catalog(catalog)
        if expected_tool is not None and expected_tool not in self.catalog:
            raise ValueError('期待するツール名は Web アプリの MCP ツールから選んでください')
        if expected_arguments is not None:
            if not expected_tool or not isinstance(expected_arguments, dict):
                raise ValueError('期待するツール名と引数を指定してください')
            properties = self.catalog[expected_tool].inputSchema.get('properties', {})
            if expected_arguments.keys() - properties.keys():
                raise ValueError('期待する引数名をツールの定義に合わせてください')
        self.expected_tool = expected_tool
        self.expected_arguments = expected_arguments or {}
        self.passed = None if expected_tool is None else False
        self.actions = []

    async def list_tools(self):
        return list(self.catalog.values())

    async def call_tool(self, name, arguments):
        tool = self.catalog.get(name)
        if tool is None:
            raise ValueError('評価対象にないツールです')
        # Store only published field names. Even unknown argument names may contain secrets.
        fields = sorted(tool.inputSchema.get('properties', {}).keys() & arguments.keys())
        valid = Draft202012Validator(tool.inputSchema).is_valid(arguments)
        action = {'tool': name, 'fields': fields, 'valid': valid}
        self.actions.append(action)
        if not valid:
            raise ValueError('ツールの引数がスキーマに一致しません')
        if name == 'vm_create':
            try:
                draft = prepare_vm(sample_inventory(), arguments)
            except ValueError:
                action['valid'] = False
                raise
            arguments = {**arguments, **{k: draft[k] for k in ('name', 'username', 'template_id')}}
        if name == self.expected_tool and all(
                k in arguments and arguments[k] == value for k, value in self.expected_arguments.items()):
            self.passed = True
        if name == CONTEXT.name:
            # A fixed launch target, independent of the prompt and scoring criteria.
            device = next(item for item in sample_inventory()['endpoints'] if item['kind'] == 'android')
            return {'current_endpoint_id': device['id'], 'current_endpoint_kind': device['kind'],
                    'current_device_name': device['name'], 'recent_turns': []}
        if name == 'vm_inventory':
            return sample_inventory()
        if name == 'vm_create':
            return vm_review({'status': 'awaiting_user_review', 'executed': False,
                              'name': arguments['name'], 'username': arguments['username']}, SAMPLE_REVIEW_URL)
        # FastMCP wraps tools with string and list return types in a result field.
        result = (tool.outputSchema or {}).get('properties', {}).get('result', {})
        if result.get('type') == 'string':
            return {'result': 'Simulation only. No operation was executed.'}
        if result.get('type') == 'array':
            return {'result': []}
        return {'status': 'simulated', 'executed': False}


async def evaluate(catalog, prompt, skill, expected_tool=None, expected_arguments=None) -> dict:
    """Run the supplied prompt in Hermes with an isolated skill and simulated tools."""
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 6000:
        raise ValueError('評価する発話を 6,000 文字以内で指定してください')
    if not isinstance(skill, str) or not skill.strip():
        raise ValueError('評価する SKILL.md を指定してください')
    mcp = SimulatedConsole(catalog, expected_tool, expected_arguments)
    provider = hermes_bridge.inference_provider()
    answer = await hermes_bridge.run_voice(provider, prompt, mcp, skill=skill)
    return {'answer': answer, 'actions': mcp.actions, 'expected_tool': expected_tool, 'passed': mcp.passed}

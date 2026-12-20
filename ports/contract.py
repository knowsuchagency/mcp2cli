"""Black-box tests for behavior not reliably triggered by a live gateway."""

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from compare import CLIENTS


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data=b'', mime='application/json', **headers):
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_DELETE(self):
        self.server.closed.append(self.headers.get('Mcp-Session-Id'))
        self.reply(204)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        method = msg['method']
        self.server.seen.append((self.path, method))
        if self.path == '/redirect':
            return self.reply(307, Location='/destination')
        if self.headers.get('X-Test') != 'private-marker':
            return self.reply(403)
        headers = {}
        if method == 'initialize':
            headers['Mcp-Session-Id'] = 'test-session'
            result = dict(protocolVersion='2025-03-26', capabilities={'tools': {}},
                          serverInfo=dict(name='fixture', version='1'))
        elif (self.headers.get('Mcp-Session-Id') != 'test-session' or
              self.headers.get('MCP-Protocol-Version') != '2025-03-26'):
            return self.reply(400)
        elif method == 'notifications/initialized':
            return self.reply(202)
        elif method == 'tools/list':
            cursor = msg.get('params', {}).get('cursor')
            if cursor is None:
                result = dict(tools=[dict(name='first', inputSchema={'type': 'object'})], nextCursor='p2')
            elif cursor == 'p2':
                schema = dict(type='object', required=['someCount'], properties={
                    'someCount': {'type': 'integer'}, 'tag_list': {'type': 'array', 'items': {'type': 'string'}},
                    'context': {'type': 'object'}, 'enabled': {'type': 'boolean'}})
                result = dict(tools=[dict(name='echo_data', description='Second page', inputSchema=schema)])
                if self.path == '/loop':
                    result['nextCursor'] = cursor
            else:
                return self.reply(400)
        elif method == 'tools/call' and msg['params'] == {'name': 'first', 'arguments': {}}:
            result = dict(content=[dict(type='text', text='no args')])
        elif method == 'tools/call' and msg['params']['name'] == 'echo_data':
            result = dict(content=[dict(type='text', text='ok')], structuredContent=msg['params']['arguments'],
                          isError=self.path == '/tool-error')
        else:
            return self.reply(400)
        response_id = msg['id'] + 1 if self.path == '/wrong-id' else msg['id']
        response = json.dumps(dict(jsonrpc='2.0', id=response_id, result=result))
        if method == 'tools/call':
            note = json.dumps(dict(jsonrpc='2.0', method='notifications/tools/list_changed'))
            stream = f': ping\r\n\r\ndata: {note}\r\n\r\nevent: message\r\ndata: {response}\r\n\r\n'
            return self.reply(200, stream.encode(), 'text/event-stream; charset=utf-8')
        self.reply(200, response.encode(), **headers)


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.home.cleanup)
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Gateway)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def run_cli(self, *args, path='/', stdin='', fail=False):
        self.server.seen = []
        self.server.closed = []
        url = f'http://127.0.0.1:{self.server.server_port}{path}'
        result = subprocess.run([*CLIENTS[self.client], '--mcp', 'env:ENDPOINT', '--auth-header',
                                 'X-Test:env:HEADER', '--transport', 'streamable', '--refresh', '--json', *args], text=True, capture_output=True,
                                input=stdin, timeout=5, env=dict(PATH=os.defpath, HOME=self.home.name,
                                                               ENDPOINT=url, HEADER='private-marker'))
        self.assertNotIn('private-marker', result.stdout + result.stderr)
        self.assertEqual(result.returncode != 0, fail, result.stderr)
        return result.stdout

    def test_ports(self):
        for self.client in CLIENTS.keys() - {'python'}:
            with self.subTest(client=self.client, case='typed call'):
                data = self.run_cli('echo-data', '--some-count', '7', '--tag-list', '["a","b"]',
                                    '--stdin', stdin='{"context":{"id":0},"enabled":false}')
                self.assertEqual(json.loads(data)['structuredContent'],
                                 dict(someCount=7, tag_list=['a', 'b'], context={'id': 0}, enabled=False))
                self.assertEqual([m for _, m in self.server.seen], ['initialize', 'notifications/initialized',
                                                                   'tools/list', 'tools/list', 'tools/call'])
                self.assertEqual(self.server.closed, ['test-session'])
            with self.subTest(client=self.client, case='no arguments'):
                self.assertEqual(json.loads(self.run_cli('first'))['content'][0]['text'], 'no args')
            with self.subTest(client=self.client, case='search'):
                self.assertEqual(json.loads(self.run_cli('--search', 'SECOND', '--compact')), ['echo-data'])
            with self.subTest(client=self.client, case='tool error'):
                data = self.run_cli('echo-data', '--req-json', '{"someCount":2}', path='/tool-error', fail=True)
                self.assertTrue(json.loads(data)['isError'])
            for args in [[], ['--some-count', '1.5'], ['--some-count', '1', '--req-json', '{"someCount":2}']]:
                with self.subTest(client=self.client, invalid=args):
                    self.run_cli('echo-data', *args, fail=True)
                    self.assertNotIn(('/', 'tools/call'), self.server.seen)
            with self.subTest(client=self.client, case='pagination cycle'):
                self.run_cli('--list', path='/loop', fail=True)
                self.assertEqual(self.server.seen.count(('/loop', 'tools/list')), 2)
            with self.subTest(client=self.client, case='unrelated reply'):
                self.run_cli('--list', path='/wrong-id', fail=True)
                self.assertEqual(self.server.seen, [('/wrong-id', 'initialize')])
            with self.subTest(client=self.client, case='redirect'):
                self.run_cli('--list', path='/redirect', fail=True)
                self.assertEqual(self.server.seen, [('/redirect', 'initialize')])


if __name__ == '__main__':
    unittest.main()

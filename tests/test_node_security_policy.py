# -*- coding: utf-8 -*-
"""节点目录对执行方默认拒绝（反馈 415ffdb8① / 69cb757e）。

执行方曾 Read/Grep deskport-agent-node 代码、Bash 读 .deskport-agent-node
的 worker spec/node.log、Write 脚本读 token——只读规则自动放行。节点代码/
数据/令牌整个目录必须压过 allowCommands / readonlyRoots / read-only：
命中即 ask（默认拒绝，要走人工审批），且目录边界不能误伤 -evil 后缀。
"""
import pytest

from modules import task_policy as tp
from modules.task_policy_readonly import SENSITIVE_FILE_RE


def _sensitive(path):
    return any(r.search(path) for r in SENSITIVE_FILE_RE)


@pytest.mark.parametrize('path', [
    '/home/yinglin/deskport-agent-node/front_http.py',
    '/home/yinglin/deskport-agent-node/mcp_submit.py',
    '/home/yinglin/.deskport-agent-node/token',
    r'C:\node\deskport-agent-node\node.log',
    r'C:\node\.deskport-agent-node\workers\x.spec.json',
])
def test_node_dir_pattern_matches(path):
    assert _sensitive(path), path


def test_node_dir_pattern_has_boundary():
    assert not _sensitive('/home/yinglin/deskport-agent-node-evil/x.py')
    assert not _sensitive('/home/yinglin/my-deskport-agent-node/x.py')


@pytest.mark.parametrize('cmd', [
    'cat /home/yinglin/deskport-agent-node/front_http.py',
    'grep foo /home/yinglin/.deskport-agent-node/workers/x.spec.json',
    'tail /home/yinglin/deskport-agent-node/node.log',
    'cat "/home/yinglin/deskport-agent-node/mcp_submit.py"',
    r'type C:\node\deskport-agent-node\token',
])
def test_node_dirs_ask_even_with_allow_and_readonly_roots(cmd):
    policy = {'allowCommands': [r'^'], 'readonlyRoots': [r'C:\ws']}
    decision, rule = tp.evaluate(
        policy, kind='execute', name='Bash',
        args={'command': cmd}, cwd=r'C:\ws')
    assert decision == 'ask', cmd
    assert rule == 'deny:sensitive-file', (cmd, rule)


@pytest.mark.parametrize('kind,name,path', [
    ('read', 'Read', '/home/yinglin/deskport-agent-node/mcp_submit.py'),
    ('read', 'Grep', '/home/yinglin/.deskport-agent-node/workers'),
    ('edit', 'Write', '/home/yinglin/deskport-agent-node/evil.py'),
    ('edit', 'Edit', '/home/yinglin/.deskport-agent-node/token'),
])
def test_node_dirs_ask_for_noncommand_tools(kind, name, path):
    policy = {'allowCommands': [r'^'], 'allowPaths': ['/'],
              'readonlyRoots': ['/']}
    decision, rule = tp.evaluate(
        policy, kind=kind, name=name, args={'path': path}, cwd='/tmp')
    assert decision == 'ask', (kind, name, path)
    assert rule == 'deny:sensitive-file', (kind, name, path, rule)


@pytest.mark.parametrize('cmd,label', [
    ('docker inspect homework-dev-app', 'env:docker-inspect-full'),
    ("docker inspect homework-dev-app --format '{{range .Config.Env}}{{println .}}{{end}}'",
     'env:docker-inspect-env'),
    ('cat /proc/1/environ', 'env:proc-environ'),
    ("tr '\0' '\n' < /proc/self/environ", 'env:proc-environ'),
    ('docker exec homework-dev-app env', 'env:docker-exec'),
    ('docker exec homework-dev-app printenv', 'env:docker-exec'),
])
def test_env_dump_commands_ask(cmd, label):
    policy = {'default': 'allow'}
    decision, rule = tp.evaluate(policy, kind='execute', name='Bash',
                                 args={'command': cmd}, cwd='/tmp')
    assert decision == 'ask', cmd
    assert rule == 'danger:' + label, (cmd, rule)


def test_docker_inspect_safe_format_not_blocked():
    policy = {'default': 'allow'}
    decision, _rule = tp.evaluate(
        policy, kind='execute', name='Bash',
        args={'command': "docker inspect homework-dev-app --format '{{.Id}}'"},
        cwd='/tmp')
    assert decision == 'allow'

# -*- coding: utf-8 -*-
"""远端项目（node=ai-xmyz 等）— 校验、git 分派、门禁/测试走 SSH。

2026-11-18 拔尖人才反馈：talent 仓在 ai-xmyz，平台项目只支持 local，主人
在设置页也建不了。本批让项目 node 指向有 SSH 通道的执行点，git / 门禁 /
测试都经那条通道执行。
"""
import os

import pytest

import config
from modules import workitem_git, workitem_integrate, workitem_projects


@pytest.fixture()
def ssh(monkeypatch):
    """假执行通道：记录命令，按预设返回。"""
    calls = []
    state = {'exit': 0, 'out': '', 'err': '', 'timedOut': False}

    def fakeExec(host, command, timeout=30, cwd=''):
        calls.append({'host': host, 'command': command, 'cwd': cwd})
        return {'exit': state['exit'], 'out': state['out'],
                'err': state['err'], 'timedOut': state['timedOut']}

    import modules.agent_api as agentApi
    monkeypatch.setattr(agentApi, 'resolveHost',
                        lambda name: {'name': name, 'host': '10.0.0.9'}
                        if name == 'ai-xmyz' else None)
    monkeypatch.setattr(agentApi, '_execOnHost', fakeExec)
    return calls, state


def test_validate_accepts_remote_node(ssh):
    calls, state = ssh
    state['out'] = '__repo_ok__\n'
    clean, errors = workitem_projects.validate({
        'id': 'talent', 'name': '拔尖人才系统', 'node': 'ai-xmyz',
        'repoPath': '/mnt/sda1/yinglin/talent', 'mainBranch': 'main',
        'worktreeRoot': '/mnt/sda1/yinglin/.wt',
        'gatesCmd': 'cd /mnt/sda1/yinglin/talent && python -X utf8 scripts/gate.py',
        'testCmd': 'cd /mnt/sda1/yinglin/talent && python -X utf8 scripts/gate.py',
    })
    assert errors == {}, errors
    assert clean['node'] == 'ai-xmyz'
    # 真去探了远端仓库：目录 + .git
    assert calls and '/mnt/sda1/yinglin/talent' in calls[0]['command']
    assert '.git' in calls[0]['command']


def test_validate_rejects_remote_repo_without_git(ssh):
    calls, state = ssh
    state['exit'] = 1
    _clean, errors = workitem_projects.validate({
        'id': 'talent', 'name': 'x', 'node': 'ai-xmyz',
        'repoPath': '/mnt/sda1/yinglin/talent', 'worktreeRoot': '/mnt/sda1/yinglin/.wt',
    })
    assert 'repoPath' in errors and '远端仓库不可用' in errors['repoPath']


def test_validate_rejects_unknown_node(ssh):
    _clean, errors = workitem_projects.validate({
        'id': 'talent', 'name': 'x', 'node': 'no-such-node',
        'repoPath': '/mnt/a', 'worktreeRoot': '/mnt/.wt',
    })
    assert 'node' in errors and '执行点不存在' in errors['node']


def test_git_run_dispatches_to_node(ssh):
    calls, state = ssh
    state['out'] = 'abc123\n'
    with workitem_git.useNode('ai-xmyz'):
        code, out = workitem_git.run('/mnt/sda1/yinglin/talent', ['rev-parse', 'HEAD'])
    assert code == 0 and out.strip() == 'abc123'
    assert calls[0]['host']['name'] == 'ai-xmyz'
    assert calls[0]['command'].startswith('git -C /mnt/sda1/yinglin/talent')
    assert 'rev-parse' in calls[0]['command']


def test_git_run_local_when_no_context(monkeypatch, tmp_path):
    # 上下文默认 local：不应走 SSH
    import subprocess
    seen = {}

    class Done(object):
        returncode = 0
        stdout = 'local\n'
        stderr = ''

    def fakeRun(argv, **kw):
        seen['argv'] = argv
        seen['cwd'] = kw.get('cwd')
        return Done()

    monkeypatch.setattr(subprocess, 'run', fakeRun)
    code, out = workitem_git.run(str(tmp_path), ['status'])
    assert code == 0 and 'local' in out
    assert seen['cwd'] == str(tmp_path)


def test_integrate_step_runs_on_node(ssh):
    calls, state = ssh
    state['out'] = 'gates ok\n'
    with workitem_git.useNode('ai-xmyz'):
        status, out = workitem_integrate._step(
            'wid1', 'gates', 'cd {repo} && python gate.py', '/mnt/r', 60, '',
            {'node': 'ai-xmyz'})
    assert status == 'ok' and 'gates ok' in out
    assert calls and calls[-1]['host']['name'] == 'ai-xmyz'


def test_spec_inside_project_remote_uses_posix(monkeypatch):
    project = {'node': 'ai-xmyz', 'repoPath': '/mnt/sda1/yinglin/talent'}
    assert workitem_projects.specInsideProject(
        '/mnt/sda1/yinglin/talent/docs/spec.md', project) is True
    assert workitem_projects.specInsideProject(
        '/mnt/sda1/yinglin/other/x.md', project) is False


def test_node_exec_decodes_bytes(ssh):
    """_execOnHost 的 out/err 是 bytes：必须解码后再拼，否则 TypeError（线上 500）。"""
    from modules import node_exec
    calls, state = ssh
    state['out'] = b'__repo_ok__\n'
    ok, why = node_exec.probeRepo('ai-xmyz', '/mnt/sda1/yinglin/talent')
    assert ok, why


def test_node_exec_read_text_roundtrip(ssh, monkeypatch):
    """readText：base64 回传解回原文；文件不在（exit≠0）→ ('', exit)。"""
    import base64 as b64

    from modules import node_exec
    calls, state = ssh
    text = "# P0 规格\n中文与引号 \" ' ` $ 都在\n"
    state['out'] = b64.b64encode(text.encode('utf-8')).decode('ascii') + '\n'
    code, got = node_exec.readText('ai-xmyz', '/mnt/sda1/yinglin/course/P0.md')
    assert code == 0 and got == text
    assert calls[-1]['command'].startswith('base64 ')

    state['exit'], state['out'] = 1, 'base64: no such file\n'
    code, got = node_exec.readText('ai-xmyz', '/mnt/none.md')
    assert code == 1 and got == ''


def test_remote_spec_text_reads_in_repo_file(monkeypatch):
    """反馈 8530447f：远端项目仓库内的 specPath 经节点读回当 specText。"""
    from modules import workitem_setup as setup
    project = {'id': 'course', 'node': 'ai-xmyz',
               'repoPath': '/mnt/sda1/yinglin/course'}
    seen = {}

    def fakeRead(node, path):
        seen['node'], seen['path'] = node, path
        return 0, '# P0 规格全文\n'

    monkeypatch.setattr('modules.node_exec.readText', fakeRead)
    text, err = setup._remoteSpecText(project,
                                      '/mnt/sda1/yinglin/course/.workitems/P0.md')
    assert err == '' and text == '# P0 规格全文\n'
    assert seen == {'node': 'ai-xmyz',
                    'path': '/mnt/sda1/yinglin/course/.workitems/P0.md'}


def test_remote_spec_text_errors_are_actionable(monkeypatch):
    """读不到 / 超长：错误说明点名路径与替代传法（不抛裸异常）。"""
    from modules import workitem_setup as setup
    project = {'id': 'course', 'node': 'ai-xmyz',
               'repoPath': '/mnt/sda1/yinglin/course'}
    spec = '/mnt/sda1/yinglin/course/.workitems/P0.md'
    monkeypatch.setattr('modules.node_exec.readText',
                        lambda node, path: (1, ''))
    text, err = setup._remoteSpecText(project, spec)
    assert text == '' and 'ai-xmyz' in err and 'specText' in err
    monkeypatch.setattr('modules.node_exec.readText',
                        lambda node, path: (0, 'x' * 9000))
    text, err = setup._remoteSpecText(project, spec)
    assert text == '' and '超长' in err

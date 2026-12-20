# -*- coding: utf-8 -*-
"""从已保存的 SSH 主机一键部署并登记 agent node。"""
import json, os, posixpath, re, secrets, shlex, threading, tomllib
from collections import OrderedDict
from datetime import date, datetime, time as dtTime
from urllib.parse import urlparse
from flask import Blueprint, jsonify, request
import config
from modules import agent_nodes, sensitive_values, ssh_hosts
blueprint = Blueprint('agent_node_deploy', __name__)
MAX_JOBS = 20
STEPS = ('预检', '准备 kimi', '同步 kimi 配置', '部署 agent_node', '启动服务', '登记执行点')
_jobs = OrderedDict()
_activeHosts = {}
_lock = threading.RLock()
_registrationLock = threading.RLock()
class DeployError(RuntimeError): pass
def register(parent):
    parent.register_blueprint(blueprint)
def _safe(text, secretValues=()):
    text = str(text)
    for value in secretValues:
        if value: text = text.replace(value.decode('utf-8', 'replace') if isinstance(value, bytes) else str(value), '<redacted:deploy-secret>')
    return sensitive_values.redactText(text)[-800:]
def _public(job):
    return {'state': job['state'], 'steps': [dict(s) for s in job['steps']],
            'nodeName': job.get('nodeName') or '', 'error': job.get('error')}

def _step(job, name, state, message=''):
    step = next(s for s in job['steps'] if s['name'] == name)
    step['state'], step['message'] = state, message
def _pruneLocked():
    for jobId in list(_jobs):
        if len(_jobs) < MAX_JOBS:
            break
        if _jobs[jobId]['state'] != 'running':
            del _jobs[jobId]
    if len(_jobs) >= MAX_JOBS: raise DeployError('部署作业已达上限，请稍后重试')
@blueprint.route('/api/settings/agent-nodes/deploy', methods=['POST'])
def startDeploy():
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是对象'}), 400
    hostId = data.get('hostId')
    if not isinstance(hostId, str) or not hostId.strip():
        return jsonify({'error': 'hostId 必填'}), 400
    hostId = hostId.strip()
    if ssh_hosts.findHost(hostId) is None:
        return jsonify({'error': 'SSH 主机不存在'}), 404
    name = data.get('name', '')
    if name is None:
        name = ''
    if not isinstance(name, str) or len(name.strip()) > 24 \
            or re.search(r'[\x00-\x1f\x7f]', name):
        return jsonify({'error': '节点名需为 1-24 个字符且不能含控制字符'}), 400
    port = data.get('port', 8622)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return jsonify({'error': '端口需为 1-65535 的整数'}), 400
    for key in ('syncKimiConfig', 'installKimi'):
        if key in data and not isinstance(data[key], bool):
            return jsonify({'error': '%s 需为布尔值' % key}), 400
    opts = {'name': name.strip(), 'port': port,
            'syncKimiConfig': data.get('syncKimiConfig', True),
            'installKimi': data.get('installKimi', True)}
    jobId = secrets.token_hex(8)
    with _lock:
        if hostId in _activeHosts:
            return jsonify({'error': '该 SSH 主机已有部署作业正在运行'}), 409
        try:
            _pruneLocked()
        except DeployError as exc:
            return jsonify({'error': str(exc)}), 503
        _jobs[jobId] = {'state': 'running', 'nodeName': '', 'error': None,
                        'steps': [{'name': n, 'state': 'pending', 'message': ''}
                                  for n in STEPS], 'secrets': []}
        _activeHosts[hostId] = jobId
    threading.Thread(target=_runJob, args=(jobId, hostId, opts), daemon=True).start()
    return jsonify({'jobId': jobId}), 202

@blueprint.route('/api/settings/agent-nodes/deploy/<jobId>')
def deployStatus(jobId):
    with _lock:
        job = _jobs.get(jobId)
        if job is None:
            return jsonify({'error': '部署作业不存在或已过期'}), 404
        return jsonify(_public(job))
def _exec(client, command, timeout=60):
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    try:
        out = stdout.read().decode('utf-8', 'replace')
        err = stderr.read().decode('utf-8', 'replace')
        code = stdout.channel.recv_exit_status()
    finally:
        stdin.close()
    return code, out, err
def _checked(client, command, timeout=60):
    code, out, err = _exec(client, command, timeout)
    if code: raise DeployError((err or out).strip()[-500:] or '命令失败')
    return out
def _preflight(client):
    command = r'''printf 'user=%s\n' "$(id -un)"
printf 'home=%s\n' "$HOME"
printf 'os=%s\n' "$(uname -s)"
printf 'python=%s\n' "$(command -v python3 || true)"
printf 'version=%s\n' "$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
printf 'hostname=%s\n' "$(hostname)"
printf 'curl=%s\n' "$(command -v curl || true)"
printf 'systemd=%s\n' "$([ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1 && echo yes || echo no)"
printf 'sudo=%s\n' "$([ "$(id -u)" = 0 ] && echo root || (command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null && echo yes || echo no))"
if [ -x "$HOME/.kimi-code/bin/kimi" ]; then printf 'kimi=%s\n' "$HOME/.kimi-code/bin/kimi"; elif command -v kimi >/dev/null 2>&1; then printf 'kimi=%s\n' "$(command -v kimi)"; else printf 'kimi=\n'; fi'''
    out = _checked(client, command)
    info = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    if info.get('os') != 'Linux':
        raise DeployError('首期只支持 Linux，目标机为 %s' % (info.get('os') or '未知'))
    for key in ('user', 'home', 'python', 'hostname', 'curl'):
        if not info.get(key):
            raise DeployError('无法读取远端 %s' % key)
    if not info['home'].startswith('/') or not info['python'].startswith('/'):
        raise DeployError('远端 home/python3 路径异常')
    try:
        version = tuple(int(x) for x in info.get('version', '').split('.')[:2])
    except ValueError:
        version = (0, 0)
    if version < (3, 11):
        raise DeployError('目标机 python3 需 ≥3.11，当前 %s' % (info.get('version') or '未知'))
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_.-]*\$?$', info['user']):
        raise DeployError('目标机用户名无法安全写入 systemd')
    return info
def _findKimi(client, home):
    cmd = 'if [ -x %s ]; then printf %s; elif command -v kimi >/dev/null 2>&1; then command -v kimi; fi' \
        % (shlex.quote(home + '/.kimi-code/bin/kimi'), shlex.quote(home + '/.kimi-code/bin/kimi'))
    return _checked(client, cmd).strip()
def _ensureKimi(client, info, install):
    kimi = _findKimi(client, info['home'])
    if not kimi and install:
        _checked(client, "bash -lc 'set -o pipefail; curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash'", 300)
        kimi = _findKimi(client, info['home'])
    if not kimi:
        raise DeployError('未找到 kimi，且本次未允许自动安装')
    _checked(client, '%s --version' % shlex.quote(kimi), 30)
    return kimi
def _tomlKey(key):
    key = str(key)
    return key if re.match(r'^[A-Za-z0-9_-]+$', key) else json.dumps(key, ensure_ascii=False)

def _tomlValue(value):
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (datetime, date, dtTime)):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return '[' + ', '.join(_tomlValue(v) for v in value) + ']'
    if isinstance(value, dict):
        return '{' + ', '.join(_tomlKey(k) + ' = ' + _tomlValue(v)
                              for k, v in value.items()) + '}'
    raise DeployError('kimi 配置含无法序列化的值')
def _kimiConfigBytes():
    path = os.path.join(os.path.expanduser('~'), '.kimi-code', 'config.toml')
    with open(path, 'rb') as handle:
        raw = handle.read()
    data = tomllib.loads(raw.decode('utf-8'))
    data.pop('hooks', None)
    text = '\n'.join(_tomlKey(k) + ' = ' + _tomlValue(v) for k, v in data.items()) + '\n'
    return raw, text.encode('utf-8')
def _mkdirs(sftp, path):
    current = ''
    for part in posixpath.normpath(path).strip('/').split('/'):
        if not part:
            continue
        current += '/' + part
        try:
            sftp.stat(current)
        except OSError:
            sftp.mkdir(current)
def _put(sftp, path, data, mode=0o600):
    _mkdirs(sftp, posixpath.dirname(path))
    tmp = path + '.tmp-' + secrets.token_hex(4)
    try:
        with sftp.open(tmp, 'wb') as handle:
            handle.write(data)
        sftp.chmod(tmp, mode)
        sftp.posix_rename(tmp, path)
    finally:
        try:
            sftp.stat(tmp)
            sftp.remove(tmp)
        except OSError:
            pass
def _syncConfig(client, sftp, info, job, jobId):
    try:
        raw, cleaned = _kimiConfigBytes()
    except FileNotFoundError:
        raise DeployError('hub 的 ~/.kimi-code/config.toml 不存在')
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise DeployError('hub kimi 配置读取失败: %s' % exc)
    job['secrets'].append(raw)
    path = info['home'] + '/.kimi-code/config.toml'
    backup = path + '.bak-' + jobId
    _checked(client, 'if [ -f %s ]; then cp -p -- %s %s; fi'
             % (shlex.quote(path), shlex.quote(path), shlex.quote(backup)))
    _put(sftp, path, cleaned, 0o600)
    job['secrets'].remove(raw)
def _ensureToken(sftp, home):
    path = home + '/.deskport-agent-node/token'
    try:
        with sftp.open(path, 'rb') as handle:
            token = handle.read(4097).decode('utf-8').strip()
        if not token or len(token) > 4096:
            raise DeployError('远端已有 token 文件为空或过大')
        sftp.chmod(path, 0o600)
        return token, path
    except FileNotFoundError:
        token = secrets.token_hex(24)
        _put(sftp, path, (token + '\n').encode('utf-8'), 0o600)
        return token, path
def _uploadNode(sftp, home):
    source = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'agent_node')
    target = home + '/deskport-agent-node'
    _mkdirs(sftp, target)
    for name in sorted(os.listdir(source)):
        path = os.path.join(source, name)
        if os.path.isfile(path) and (name.endswith('.py') or name == 'README.md'):
            with open(path, 'rb') as handle:
                _put(sftp, target + '/' + name, handle.read(), 0o644)
def _systemdQuote(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'
def _startSystemd(client, sftp, info, args, jobId):
    unit = '\n'.join([
        '[Unit]', 'Description=Deskport Agent Node', 'After=network.target', '',
        '[Service]', 'Type=simple', 'User=' + info['user'],
        'WorkingDirectory=' + _systemdQuote(info['home'] + '/deskport-agent-node'),
        'ExecStart=' + ' '.join(_systemdQuote(x) for x in args),
        'Restart=always', 'RestartSec=3', '', '[Install]',
        'WantedBy=multi-user.target', ''])
    tmp = info['home'] + '/.deskport-agent-node/unit-' + jobId
    _put(sftp, tmp, unit.encode('utf-8'), 0o600)
    script = ('install -m 644 -- %s /etc/systemd/system/deskport-agent-node.service && '
              'systemctl daemon-reload && systemctl enable --now deskport-agent-node.service && '
              'systemctl restart deskport-agent-node.service') % shlex.quote(tmp)
    cmd = script if info['sudo'] == 'root' else 'sudo -n sh -c ' + shlex.quote(script)
    _checked(client, cmd, 60)
    _checked(client, 'rm -f -- ' + shlex.quote(tmp))
def _startNohup(client, info, args):
    directory = info['home'] + '/deskport-agent-node'
    logfile = directory + '/node.log'
    pidfile = info['home'] + '/.deskport-agent-node/pid'
    script = directory + '/agent_node.py'
    command = shlex.join(args)
    start = ('if [ -f {pid} ]; then old=$(cat {pid}); '
             'if [ -r /proc/$old/cmdline ] && tr \'\\0\' \'\\n\' < /proc/$old/cmdline | '
             'grep -Fx -- {script} >/dev/null; then kill $old; sleep 1; fi; fi; '
             'cd {dir} || exit 1; setsid nohup {cmd} >> {log} 2>&1 < /dev/null & '
             'echo $! > {pid}').format(pid=shlex.quote(pidfile), script=shlex.quote(script),
                                       dir=shlex.quote(directory), cmd=command,
                                       log=shlex.quote(logfile))
    _checked(client, start, 30)
    cron = ('@reboot cd %s && setsid nohup %s >> %s 2>&1 < /dev/null # deskport-agent-node'
            % (shlex.quote(directory), command, shlex.quote(logfile))).replace('%', '\\%')
    update = ('tmp=$(mktemp); crontab -l 2>/dev/null | grep -v \'# deskport-agent-node\' > "$tmp" || true; '
              'printf \'%%s\\n\' %s >> "$tmp"; crontab "$tmp"; rm -f "$tmp"'
              % shlex.quote(cron))
    _checked(client, update, 30)
def _start(client, sftp, info, kimi, tokenPath, port, jobId):
    args = [info['python'], info['home'] + '/deskport-agent-node/agent_node.py',
            '--port', str(port), '--token-file', tokenPath, '--kimi', kimi,
            '--data', info['home'] + '/.deskport-agent-node']
    if info['systemd'] == 'yes' and info['sudo'] in ('root', 'yes'):
        _startSystemd(client, sftp, info, args, jobId)
        return 'systemd'
    _startNohup(client, info, args)
    return 'nohup/crontab'
def _waitRemoteHealth(client, port):
    cmd = ('for i in $(seq 1 20); do if curl --max-time 1 -fsS '
           'http://127.0.0.1:%d/health >/dev/null 2>&1; then exit 0; fi; '
           'sleep 0.5; done; exit 1') % port
    _checked(client, cmd, 25)
def _defaultName(info, host):
    raw = info.get('hostname') or host.get('name') or host['id']
    name = re.sub(r'[^A-Za-z0-9_.-]+', '-', raw).strip('-.')[:24]
    return name or ('node-' + host['id'][:6])
def _sameTarget(node, host, hostId, port):
    parsed = urlparse(node.get('url') or '')
    if (parsed.hostname or '').lower() == host['host'].lower() \
            and (parsed.port or (443 if parsed.scheme == 'https' else 80)) == port:
        return True
    return node.get('via') in (hostId, host.get('name'))
def _checkName(name, host, hostId, port):
    if not name or len(name) > 24 or re.search(r'[\x00-\x1f\x7f]', name) \
            or name.lower() == 'local':
        raise DeployError('节点名无效或使用了保留名 local')
    for node in config.getAgentNodes():
        if node['name'] == name and not _sameTarget(node, host, hostId, port):
            raise DeployError('节点名已被其他执行点占用: %s' % name)
def _probe(host, hostId, port, token, name):
    urlHost = '[%s]' % host['host'] if ':' in host['host'] else host['host']
    base = {'name': name, 'url': 'http://%s:%d' % (urlHost, port), 'token': token,
            'via': '', 'remote': '', 'models': [], 'model': ''}
    errors = []
    for via in ('', hostId):
        node = dict(base, via=via, remote=('127.0.0.1:%d' % port) if via else '')
        try:
            status, health = agent_nodes.nodeRequest(node, 'GET', '/health', timeout=8,
                                                     retry=False)
            if status == 200 and isinstance(health, dict):
                return node, health
            errors.append('HTTP %s' % status)
        except Exception as exc:
            errors.append(_safe(exc, (token,)))
    raise DeployError('中枢无法连接新节点（直连/SSH 隧道均失败）: ' + '; '.join(errors))
def _register(node, health):
    models = [m for m in health.get('models', []) if isinstance(m, str)] \
        if isinstance(health.get('models'), list) else []
    entry = dict(node, models=models, model=str(health.get('defaultModel') or ''))
    with _registrationLock:
        nodes = config.getAgentNodes()
        current = next((n for n in nodes if n['name'] == entry['name']), None)
        if current is None:
            nodes.append(entry)
        else:
            entry['maxRunning'] = current.get('maxRunning')
            entry['models'] = list(current.get('models') or entry['models'])
            entry['model'] = current.get('model') or entry['model']
            nodes[nodes.index(current)] = entry
        config.setAgentNodes(nodes)
    sensitive_values.invalidate()
    return len(models)
def _runJob(jobId, hostId, opts):
    with _lock:
        job = _jobs[jobId]
    sftp = None
    token = ''
    step = '预检'
    try:
        _step(job, step, 'running')
        host = ssh_hosts.findHost(hostId)
        if host is None:
            raise DeployError('SSH 主机不存在')
        client = ssh_hosts.getConnection(host)
        info = _preflight(client)
        name = opts['name'] or _defaultName(info, host)
        _checkName(name, host, hostId, opts['port'])
        job['nodeName'] = name
        _step(job, step, 'ok', '%s@%s · Python %s' % (info['user'], info['os'], info['version']))

        step = '准备 kimi'
        _step(job, step, 'running')
        kimi = _ensureKimi(client, info, opts['installKimi'])
        _step(job, step, 'ok', kimi)

        step = '同步 kimi 配置'
        _step(job, step, 'running')
        sftp = client.open_sftp()
        if opts['syncKimiConfig']:
            _syncConfig(client, sftp, info, job, jobId)
            _step(job, step, 'ok', '已备份并同步（hooks 已剔除）')
        else:
            _step(job, step, 'ok', '已跳过')

        step = '部署 agent_node'
        _step(job, step, 'running')
        _uploadNode(sftp, info['home'])
        token, tokenPath = _ensureToken(sftp, info['home'])
        sensitive_values.registerDynamic(token, 'agentNodeDeploy.%s.token' % jobId)
        _step(job, step, 'ok', '代码与令牌已就位')

        step = '启动服务'
        _step(job, step, 'running')
        mode = _start(client, sftp, info, kimi, tokenPath, opts['port'], jobId)
        _waitRemoteHealth(client, opts['port'])
        _step(job, step, 'ok', mode)

        step = '登记执行点'
        _step(job, step, 'running')
        node, health = _probe(host, hostId, opts['port'], token, name)
        count = _register(node, health)
        _step(job, step, 'ok', '已登记 %s · %d 个模型' % (name, count))
        job['state'] = 'ok'
        job['error'] = None
    except Exception as exc:
        error = _safe(exc, [token] + list(job.get('secrets') or []))
        _step(job, step, 'failed', error)
        job['state'] = 'failed'
        job['error'] = error
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass
        if token:
            sensitive_values.unregisterDynamic(token)
        with _lock:
            if _activeHosts.get(hostId) == jobId:
                _activeHosts.pop(hostId, None)

# -*- coding: utf-8 -*-
"""会话 broker：持有本机 ConPTY / SSH channel 与会话注册表。

sessiond front 重启不影响本进程；broker 重启才会丢会话。
"""
import hashlib
import hmac
import json
import logging
import os
import sys
import time

import requests
from flask import Flask, jsonify, request
from flask_sock import Sock
from werkzeug.serving import make_server

import config
import modules.internal_api as internal_api
from modules import state, termcore

KIND = (sys.argv[1] if len(sys.argv) > 1 else 'local').strip().lower()
if KIND not in ('local', 'ssh'):
    print('usage: python session_broker.py local|ssh', flush=True)
    sys.exit(2)

app = Flask(__name__)
sock = Sock(app)


def _setupLogging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s [%(name)s] %(message)s', '%Y-%m-%d %H:%M:%S'))
    for name in ('termcore', 'localterm' if KIND == 'local' else 'ssh'):
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


_setupLogging()
if KIND == 'local':
    from modules import terminal as terminalModule
else:
    from modules import ssh as sshModule


@app.before_request
def tokenGuard():
    if request.path == '/health':
        return None
    token = config.getSessiondBrokerToken(KIND)
    supplied = request.headers.get(internal_api.TOKEN_HEADER) or ''
    if not token or not hmac.compare_digest(token, supplied):
        return jsonify({'error': 'forbidden'}), 403
    return None


@app.route('/health')
def health():
    return jsonify({'ok': True, 'kind': KIND, 'pid': os.getpid(),
                    'proto': internal_api.PROTO, 'broker': True,
                    'caps': internal_api.CAPS,
                    'sessions': len(termcore.listSessions(kind=KIND))})


if KIND == 'local':
    @sock.route('/ws/terminal')
    def wsTerminal(ws):
        return terminalModule.wsLocalTerminal(ws)

    @app.route('/sessions')
    def sessions():
        return jsonify({'sessions': termcore.listSessions(kind='local')})
else:
    @sock.route('/ws/ssh')
    def wsSsh(ws):
        return sshModule.wsSshTerminal(ws)

    @app.route('/sessions')
    def sessions():
        return jsonify({'sessions': termcore.listSessions(kind='ssh')})

    @app.route('/disconnect', methods=['POST'])
    def disconnectHost():
        data = request.get_json(force=True, silent=True) or {}
        hostId = request.args.get('hostId') or data.get('hostId') or ''
        killed = 0
        for item in termcore.listSessions(kind='ssh'):
            if item.get('hostId') == hostId:
                session = termcore.getSession(item['id'])
                if session is not None:
                    termcore.terminateSession(session)
                    killed += 1
        sshModule.dropConnection(hostId)
        return jsonify({'ok': True, 'killed': killed})


@app.route('/sessions/<sessionID>', methods=['DELETE'])
def killSession(sessionID):
    session = termcore.getSession(sessionID)
    if session is None:
        return jsonify({'error': '会话不存在'}), 404
    termcore.terminateSession(session)
    return jsonify({'ok': True})


def _codeStamp():
    try:
        with open(os.path.abspath(__file__), 'rb') as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except OSError:
        return ''


def _writePortFile(port):
    path = config.sessiondBrokerPortPath(KIND)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    state.atomicWriteJson(path, {
        'kind': KIND, 'port': int(port), 'pid': os.getpid(),
        'proto': internal_api.PROTO, 'caps': internal_api.CAPS,
        'startedAt': int(time.time() * 1000), 'codeStamp': _codeStamp(),
    })


def _alreadyRunning():
    try:
        with open(config.sessiondBrokerPortPath(KIND), encoding='utf-8') as f:
            port = int(json.load(f).get('port') or 0)
        if port:
            resp = requests.get('http://127.0.0.1:%d/health' % port, timeout=1)
            return resp.status_code == 200 and resp.json().get('broker') is True
    except Exception:
        pass
    return False


def main():
    if _alreadyRunning():
        print('[session-broker:%s] already running' % KIND, flush=True)
        return 0
    server = make_server('127.0.0.1', 0, app, threaded=True)
    _writePortFile(server.server_port)
    print('[session-broker:%s] listening on 127.0.0.1:%d' % (
        KIND, server.server_port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())

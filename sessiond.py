# -*- coding: utf-8 -*-
"""sessiond front：本机终端与 SSH 的薄代理。

会话本体在 session_broker.py 中；重启本进程不会杀死 ConPTY/SSH 会话。
"""
import hmac
import logging
import os
import sys

import requests
from flask import Flask, jsonify, request
from flask_sock import Sock

import config
import modules.internal_api as internal_api
from modules.sessionproxy import _proxyWs

KIND = (sys.argv[1] if len(sys.argv) > 1 else 'local').strip().lower()
if KIND not in ('local', 'ssh'):
    print('usage: python sessiond.py local|ssh', flush=True)
    sys.exit(2)

app = Flask(__name__)
sock = Sock(app)


def _setupLogging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s [%(name)s] %(message)s', '%Y-%m-%d %H:%M:%S'))
    logger = logging.getLogger('sessiond-front')
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


_setupLogging()


@app.before_request
def tokenGuard():
    if request.path == '/health':
        return None
    token = config.getSessiondToken(KIND)
    supplied = request.headers.get(internal_api.TOKEN_HEADER) or ''
    if not token or not hmac.compare_digest(token, supplied):
        return jsonify({'error': 'forbidden'}), 403
    return None


def _brokerBase():
    return internal_api.brokerBase(KIND)


def _brokerHeaders():
    return internal_api.brokerHeaders(KIND)


def _brokerHealth():
    base = _brokerBase()
    if not base:
        return None
    try:
        resp = requests.get(base + '/health', timeout=1)
        return resp.json() if resp.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def _proxyJson(path, method='GET'):
    base = _brokerBase()
    if not base:
        return jsonify({'error': '会话 broker 不可用'}), 503
    try:
        resp = requests.request(method, base + path, headers=_brokerHeaders(),
                                params=request.args, timeout=5)
    except requests.RequestException as e:
        return jsonify({'error': '会话 broker 不可用: %s' % e}), 503
    try:
        return jsonify(resp.json()), resp.status_code
    except ValueError:
        return jsonify({'error': resp.text[:200]}), resp.status_code


@app.route('/health')
def health():
    broker = _brokerHealth()
    return jsonify({'ok': True, 'kind': KIND, 'pid': os.getpid(),
                    'proto': internal_api.PROTO, 'front': True,
                    'brokerOk': bool(broker),
                    'sessions': int((broker or {}).get('sessions') or 0)})


if KIND == 'local':
    @sock.route('/ws/terminal')
    def wsTerminal(ws):
        base = _brokerBase()
        if not base:
            from modules.sessionproxy import _fail
            _fail(ws, '会话 broker 不可用')
            return
        url = internal_api.brokerWsUrl(KIND, request.query_string.decode('utf-8', 'replace'))
        return _proxyWs(ws, url, _brokerHeaders())

    @app.route('/sessions')
    def sessions():
        return _proxyJson('/sessions')
else:
    @sock.route('/ws/ssh')
    def wsSsh(ws):
        base = _brokerBase()
        if not base:
            from modules.sessionproxy import _fail
            _fail(ws, '会话 broker 不可用')
            return
        url = internal_api.brokerWsUrl(KIND, request.query_string.decode('utf-8', 'replace'))
        return _proxyWs(ws, url, _brokerHeaders())

    @app.route('/sessions')
    def sessions():
        return _proxyJson('/sessions')

    @app.route('/disconnect', methods=['POST'])
    def disconnectHost():
        return _proxyJson('/disconnect', 'POST')


@app.route('/sessions/<sessionID>', methods=['DELETE'])
def killSession(sessionID):
    return _proxyJson('/sessions/%s' % sessionID, 'DELETE')


def _port():
    return config.getSessiondPort(KIND)


if __name__ == '__main__':
    port = _port()
    print('[sessiond-front:%s] listening on 127.0.0.1:%d' % (KIND, port), flush=True)
    app.run(host='127.0.0.1', port=port, debug=False, threaded=True)

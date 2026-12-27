#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deskport Agent Node 入口（批次 NODE-SPLIT 起为 front/worker 双模式）。

用法（对外的 CLI 契约与拆分前完全一致，hub 与各启动脚本零改动）：
    python3 agent_node.py --port 8622 --token-file ~/.deskport-agent-node/token
        → front 模式：HTTP 面 + 注册表 + worker 管理（无会话态）。
    python3 agent_node.py --worker --sid <sid> --spec <file> --kimi <bin> --data <dir>
        → worker 模式：一会话一进程，持有 kimi acp 子进程（内部使用，front 拉起）。

拆分动机与设计：docs/plan/node-process-split.md。front 重启不杀 worker
（detached）；worker 代码升级走停车回收协议。同一份代码跑在本地 node、
SSH 隧道后的远程 node、联邦成员的本地 node——节点等价，无任何节点类型特判。
"""
import argparse
import os
import shutil
import sys

if sys.version_info < (3, 11):
    raise SystemExit('agent node 需要 Python ≥ 3.11（tomllib 用于模型自动发现），'
                     '当前 %s。建议用 uv: `uv python install 3.13` 后以该解释器启动'
                     % sys.version.split()[0])


def _resolveToken(args):
    """令牌优先级（R4-6）：token-file > 环境变量 AGENT_NODE_TOKEN > --token（已废弃）。"""
    token = ''
    if args.token_file:
        import secrets
        path = args.token_file
        if not os.path.isfile(path):
            try:
                os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
                with open(path, 'x', encoding='utf-8') as f:
                    f.write(secrets.token_hex(24))
            except FileExistsError:
                pass
        try:
            with open(path, 'r', encoding='utf-8') as f:
                token = f.read().strip()
        except OSError:
            token = ''
        if os.name == 'posix' and token:
            try:
                mode = os.stat(path).st_mode & 0o777
                if mode & 0o077:
                    print('警告: 令牌文件 %s 权限 %04o 宽于 600，同机其他用户'
                          '可读；建议 chmod 600 %s' % (path, mode, path),
                          file=sys.stderr)
            except OSError:
                pass
        if not token:
            print('警告: 令牌文件 %s 为空，除 /health 外的请求将全部放行，'
                  '请写入令牌内容' % path, file=sys.stderr)
    elif (os.environ.get('AGENT_NODE_TOKEN') or '').strip():
        token = os.environ['AGENT_NODE_TOKEN'].strip()
    elif args.token:
        print('警告: --token 已废弃——明文令牌会出现在进程参数里'
              '（ps -eo args 同机可见），请改用 --token-file 或环境变量 '
              'AGENT_NODE_TOKEN', file=sys.stderr)
        token = args.token.strip()
    if not token:
        print('警告: 未配置任何令牌，除 /health 外的请求将全部放行；'
              '建议 --token-file 或 AGENT_NODE_TOKEN', file=sys.stderr)
    return token


def main():
    parser = argparse.ArgumentParser(description='Deskport Agent Node')
    parser.add_argument('--port', type=int, default=8622)
    parser.add_argument('--token', default='',
                        help='[已废弃] 明文令牌会出现在进程参数里（ps 可见），'
                             '改用 --token-file 或环境变量 AGENT_NODE_TOKEN')
    parser.add_argument('--token-file', default='',
                        help='从文件读令牌；不存在则以随机值原子创建（与 Deskport 共享）')
    parser.add_argument('--kimi', default=os.environ.get('KIMI_BIN') or shutil.which('kimi'))
    parser.add_argument('--data', default=os.path.join(os.path.expanduser('~'),
                                                       '.deskport-agent-node'))
    parser.add_argument('--log-file', default=os.environ.get('AGENT_NODE_LOG_FILE', ''),
                        help='启用按大小+天数轮转的日志文件（默认不接管 stdout/stderr）')
    parser.add_argument('--log-max-mb', type=int, default=10)
    parser.add_argument('--log-days', type=int, default=14)
    # 以下为内部使用（front 拉起 worker），help 隐藏
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--sid', default='', help=argparse.SUPPRESS)
    parser.add_argument('--spec', default='', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.kimi:
        print('找不到 kimi 可执行文件，请用 --kimi 指定', file=sys.stderr)
        sys.exit(2)
    os.makedirs(args.data, exist_ok=True)

    if args.worker:
        import worker_main
        worker_main.run(args.sid, args.spec, args.kimi, args.data)
        return

    if args.log_file:
        import node_logging
        node_logging.setupRotatingLog(
            args.log_file, max_bytes=max(1, args.log_max_mb) * 1024 * 1024,
            max_days=max(1, args.log_days), redirect_stdio=True)
    import node_front
    from model_probe import ModelProber
    token = _resolveToken(args)
    prober = ModelProber(args.kimi, args.data)
    node_front.run(args.kimi, args.data, args.port, token, prober)


if __name__ == '__main__':
    main()

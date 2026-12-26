# -*- coding: utf-8 -*-
"""限速用真实客户端 IP: 受信任反代配置开关 (票据尾项③)。

缺省不信任 X-Forwarded-For: 直接用连接来源 remote_addr, 伪造头
无法绕过限速。部署在反代/隧道后时在 config.json 配
"trustedProxies": ["127.0.0.1", "::1"] (IP 或 CIDR, 指反代本身的
连接来源); 只有来源命中受信任名单才解析 XFF, 且从链尾向左跳过
受信任跳, 第一个不受信任地址才是真实客户端 (防客户端在链头塞
伪造地址)。网页登录/CLI 登录/联邦敲门限速共用 clientIp()。
"""
import ipaddress

import config


def _networks():
    raw = config.load().get('trustedProxies')
    nets = []
    for item in raw if isinstance(raw, list) else []:
        try:
            nets.append(ipaddress.ip_network(str(item).strip(),
                                             strict=False))
        except ValueError:
            continue        # 配错的条目忽略, 不放宽信任
    return nets


def _parse(value):
    """解析单个地址 (容忍 [v6]:port / v4:port 写法); 非法返回 None。"""
    text = str(value or '').strip()
    if text.startswith('[') and ']' in text:
        text = text[1:text.index(']')]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        pass
    if text.count(':') == 1:        # v4:port
        try:
            return ipaddress.ip_address(text.rsplit(':', 1)[0])
        except ValueError:
            return None
    return None


def _trusted(ip, nets):
    return ip is not None and any(ip.version == net.version and ip in net
                                  for net in nets)


def clientIp(req):
    """请求真实客户端 IP (字符串); 无来源时回 'unknown'。"""
    remote = _parse(getattr(req, 'remote_addr', '') or '')
    if remote is None:
        return str(getattr(req, 'remote_addr', '') or 'unknown')
    nets = _networks()
    if not nets or not _trusted(remote, nets):
        return str(remote)
    chain = []
    for part in (req.headers.get('X-Forwarded-For') or '').split(','):
        ip = _parse(part)
        if ip is not None:
            chain.append(ip)
    for ip in reversed(chain):
        if not _trusted(ip, nets):
            return str(ip)
    return str(chain[0]) if chain else str(remote)

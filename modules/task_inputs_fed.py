# -*- coding: utf-8 -*-
"""跨机附件投递的联邦成员通道：成员 Deskport 的文件写端点。

用与文件页联邦转发同一套头（`X-Deskport-Token` + `X-Deskport-From`），
受两层开关约束（错误信息必须说清是哪一层）:

    中枢   remotes[].filesWrite   没开 → 直接 403，不发请求；
    成员   config.federationRoots 没配 → 先按 federation-info 的
           writeRootsConfigured 拒绝，再按成员的 403 原文兜底。

联邦不转发永久删除，失败清理走 `recycle-delete`（成员机回收站）；
上传同名自动 `(2)`，不覆盖。
"""
import io
import os
from urllib.parse import quote

import requests

import config
from modules import fsutil, node_path
from modules.federation import write as federation_write
from modules.task_inputs_base import DeliverError, memberError

HTTP_TIMEOUT = 30


class FedTarget:
    kind = 'federation'

    def __init__(self, member):
        self.member = member
        self.name = member.get('name') or member.get('id') or ''
        # 成员机器的路径语义（批次 NODE-OS）：hub 是 Windows、成员是 Linux
        # 时拿本机 os.path 拼/归一会把对端路径搅乱；os 未知（老成员）保持
        # 原行为（本机 os.path）
        self.pm = node_path.pathModule(node_path.nodeOs(self.name), os.path)
        self.created = []      # [(path, isDir)] 本次落的顶层条目
        self._cache = {}
        self._info = None
        self.session = requests.Session()

    # ---- HTTP ----
    def _call(self, method, path, timeout=HTTP_TIMEOUT, fromHeader=True, **kw):
        headers = {'X-Deskport-Token': self.member.get('token') or ''}
        if fromHeader:
            headers['X-Deskport-From'] = quote(config.getBrandName(), safe='')
            headers['X-Deskport-Actor'] = quote('task-inputs', safe='')
        try:
            resp = self.session.request(method, self.member['base'] + path,
                                        headers=headers, timeout=timeout, **kw)
        except requests.RequestException as e:
            raise DeliverError('执行点 %s 不可达: %s'
                               % (self.name, str(e)[:200]), 502)
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {}
        return resp.status_code, (data if isinstance(data, dict) else {})

    def info(self):
        """成员声明：maxUploadMB 与根白名单是否已配（只问一次）。"""
        if self._info is None:
            # 能力声明是只读端点，必须不带 X-Deskport-From（成员端联邦
            # 白名单不含它）；与 files_federation._memberUploadLimitMB 同口径。
            status, data = self._call('GET', '/api/files/federation-info',
                                      timeout=6, fromHeader=False)
            self._info = data if status == 200 else {}
        return self._info

    def join(self, *parts):
        return self.pm.join(*[str(p) for p in parts if str(p)])

    def realpath(self, path):
        """成员侧没有 realpath 端点：只能按成员声明的路径语义词法归一化。

        软链解析只有成员自己的文件系统能做到（它写文件时同样受
        federationRoots 约束）；这里是根复核的尽力而为版。
        """
        return self.pm.normpath(path)

    # ---- 远端探测 ----
    def _names(self, directory):
        """目录下一层名字（小写集合）；目录不存在返回 None。按目录缓存。"""
        key = self.pm.normcase(self.pm.normpath(directory))
        if key in self._cache:
            return self._cache[key]
        status, data = self._call('GET', '/api/files',
                                  params={'path': directory, 'hidden': '1'})
        if status == 200:
            names = {str(e.get('name') or '').lower()
                     for e in data.get('entries') or []}
        elif status == 404:
            names = None
        else:
            raise memberError(status, data, directory)
        self._cache[key] = names
        return names

    def isdir(self, path):
        return self._names(path) is not None

    def exists(self, path):
        parent, name = self.pm.split(path)
        names = self._names(parent or self.pm.sep)
        return names is not None and name.lower() in names

    # ---- 写 ----
    def _mkdir(self, parent, name):
        status, data = self._call('POST', '/api/files/new-folder',
                                  json={'path': parent, 'name': name})
        if status == 200:
            self._forget(parent)
            return True
        if status == 409:
            return False
        raise memberError(status, data, self.join(parent, name))

    def _forget(self, directory):
        self._cache.pop(self.pm.normcase(self.pm.normpath(directory)), None)

    def ensureDir(self, path):
        path = self.pm.normpath(path)
        if self.exists(path):
            return False
        parent = self.pm.dirname(path)
        name = self.pm.basename(path)
        if not parent or not name:
            raise DeliverError('执行点上的路径不合法: %s' % path)
        if not self.exists(parent):
            raise DeliverError('执行点 %s 的工作目录不存在: %s'
                               % (self.name, parent))
        return self._mkdir(parent, name)

    def _unique(self, directory, name, isDir):
        return fsutil.uniquePath(directory, name, isDir=isDir, start=2, sep='',
                                 pathmod=self.pm, exists=self.exists)

    def mkdirUnique(self, name, directory, track=True):
        target = self._unique(directory, name, True)
        parent, base = self.pm.split(target)
        self._mkdir(parent, base)
        if track:
            self.created.append((target, True))
        return target

    def _upload(self, name, directory, payload, track):
        target = self._unique(directory, name, False)
        parent, base = self.pm.split(target)
        status, data = self._call('POST', '/api/files/upload',
                                  data={'path': parent},
                                  files={'file': (base, payload)})
        if status != 200:
            raise memberError(status, data, target)
        path = str(data.get('path') or self.join(parent, base))
        self._forget(parent)
        if track:
            self.created.append((path, False))
        return path

    def putFile(self, localPath, name, directory, track=False):
        with open(localPath, 'rb') as fh:
            return self._upload(name, directory, fh, track)

    def putBytes(self, raw, name, directory, track=False):
        return self._upload(name, directory, io.BytesIO(raw), track)

    def _recycle(self, path):
        """移进成员机回收站一项；返回删不掉的路径（404 = 已经不在了）。"""
        try:
            status, _data = self._call('POST', '/api/files/recycle-delete',
                                       json={'paths': [path]})
        except DeliverError:
            return [path]
        return [] if status in (200, 404) else [path]

    def cleanup(self, base, made):
        """倒序删本次落的条目，再删本次建的空目录；返回残留路径。

        联邦没有永久删除：一律走 recycle-delete（成员机回收站）。文件没删
        干净就不动目录（目录里还有别人的重投文件时也删不掉）。
        """
        left = []
        for path, _isDir in reversed(self.created):
            left += self._recycle(path)
        if left or not made.get('task'):
            return left
        left = self._recycle(base)
        if not left and made.get('inputs'):
            left = self._recycleEmpty(self.pm.dirname(base))
        return left

    def _recycleEmpty(self, path):
        """删共享的 `.deskport-inputs`：非空（别的任务还在用）不算失败。"""
        try:
            self._forget(path)
            if self._names(path) != set():
                return []
        except DeliverError:
            return []
        return self._recycle(path)

    def maxMB(self):
        local = federation_write.uploadLimitMB()
        try:
            memberMB = int(self.info().get('maxUploadMB') or 0)
        except (TypeError, ValueError):
            memberMB = 0
        if not local:
            return memberMB          # 本机不限 -> 跟随成员 (0 亦不限)
        return min(local, memberMB) if memberMB > 0 else local

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

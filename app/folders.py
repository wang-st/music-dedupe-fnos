"""扫描目录选择。飞牛使用系统授权范围，本地开发使用配置的音乐目录。"""

from __future__ import annotations

import os


class FolderError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class FolderAccess:
    def __init__(self, roots, provider=None, labels=None):
        self.roots = tuple(roots)
        self.provider = provider
        self.labels = labels

    def allowed_roots(self):
        try:
            roots = self.provider() if self.provider else self.roots
        except (OSError, RuntimeError) as exc:
            raise FolderError(str(exc), 502) from exc
        return list(dict.fromkeys(os.path.realpath(root) for root in roots))

    def describe(self, paths):
        names = self.labels(paths) if self.labels and paths else {}
        return [{"path": path, "label": names.get(path, path)} for path in paths]

    def browse(self, path, selected):
        allowed = self.allowed_roots()
        current = ""
        parent = ""
        children = allowed
        if path:
            current = os.path.realpath(path)
            if not os.path.isabs(path) or not within_roots(current, allowed):
                raise FolderError("该文件夹不在应用已授权的范围内，请先选择并授权。", 403)
            try:
                with os.scandir(current) as entries:
                    children = sorted({os.path.realpath(entry.path) for entry in entries
                                       if not entry.name.startswith(".") and entry.is_dir()
                                       and within_roots(os.path.realpath(entry.path), allowed)},
                                      key=str.casefold)
            except OSError as exc:
                raise FolderError("无法读取该文件夹，请检查目录是否存在及访问权限。", 403) from exc
            candidate = os.path.dirname(current)
            if candidate != current and within_roots(candidate, allowed):
                parent = candidate
        return {
            "path": current, "parent": parent, "allowedRoots": allowed,
            "folders": self.describe(children), "selected": self.describe(selected),
            "native": self.provider is not None,
        }


def resolve_scan_roots(raw, allowed):
    if not isinstance(raw, list) or not raw or any(
            not isinstance(path, str) or not path.strip() or not os.path.isabs(path)
            for path in raw):
        raise FolderError("请选择至少一个扫描文件夹。")
    roots = list(dict.fromkeys(os.path.realpath(path) for path in raw))
    for root in roots:
        if not within_roots(root, allowed):
            raise FolderError("选择的文件夹尚未授权，请重新选择并授权。", 403)
        try:
            # fnOS 的 ACL 与 POSIX 权限位可能不同，直接读取目录验证实际权限。
            with os.scandir(root) as entries:
                next(entries, None)
        except OSError as exc:
            raise FolderError("选择的文件夹无法读取，请检查访问权限。", 403) from exc
    # 同时选择父子目录时只扫描父目录，避免重复遍历。
    return [root for root in roots if not any(
        root != other and within_roots(root, [other]) for other in roots)]


def within_roots(path, roots):
    return any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in roots)

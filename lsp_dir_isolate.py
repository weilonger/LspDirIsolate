"""DirIsolate（包名保留为 LspDirIsolate）

同一份代码在多个目录里各有一份副本（分支、worktree、vendor 副本等）并且同时开在一个
Sublime 窗口里时，符号索引会把它们全部收进来，于是 “Definitions of xxx” 会列出三条
同名路径。

本插件在客户端这一层对“跳转类”结果做后置过滤：

    * 当前文件属于 Branch1  ->  只保留 Branch1 的结果
    * 当前文件属于 Branch2  ->  只保留 Branch2 的结果

支持两条来源：

1. Sublime Text 4 内置的 Goto Definition / Goto Reference / 悬停定义
   （Default/symbol.py 的 lookup_symbol / lookup_references）。
2. LSP 插件（如果以后装了）：包装 Session.send_request_async / request。

过滤发生在结果拿到之后、展示之前，因此单结果直跳、多结果 quick panel、悬停弹窗都生效；
不影响补全、诊断、重命名、格式化。

只有配置了 roots 才会生效；没配置时完全不介入。

日志：Packages/User/LspDirIsolate.log
"""

import glob
import html
import importlib
import os
import re
import sys
import time
import traceback

import sublime
import sublime_plugin

PACKAGE_NAME = "LspDirIsolate"
SETTINGS_FILE = PACKAGE_NAME + ".sublime-settings"
PROJECT_KEY = "lsp_dir_isolate"
LOG_FILE = PACKAGE_NAME + ".log"

DEFAULT_METHODS = [
    "textDocument/definition",
    "textDocument/declaration",
    "textDocument/typeDefinition",
    "textDocument/implementation",
    "textDocument/references",
    "workspace/symbol",
]

DEFAULTS = {
    "enabled": True,
    "roots": [],
    "auto_roots_from_window": False,
    "strict": False,
    "methods": DEFAULT_METHODS,
    "fallback_when_empty": False,
    "debug": False,
    "selftest_symbol": "",
    "hover_definitions": True,
    "ctrl_click": True,
    "reference_scan": True,
    "reference_scan_limit": 400,
    "reference_scan_extensions": [],
}

_settings = None

# ---- Sublime Text 内置跳转（Default/symbol.py） ---------------------------
_symbol_module = None
_symbol_patched = False
_symbol_originals = {}
_symbol_checked = False
_diagnostics_done = False

# ---- LSP（可选） ----------------------------------------------------------
_lsp_class = None
_lsp_patch_installed = False
_lsp_attempts = 0
MAX_LSP_ATTEMPTS = 60

# window.id() -> 最近一次有文件名的 view 路径。
_last_file_by_window = {}

_LOG_PATH = None
_MAX_LOG_SIZE = 512 * 1024


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------


def _log(message):
    """写一行到 Packages/User/LspDirIsolate.log，失败静默。"""
    global _LOG_PATH
    try:
        if _LOG_PATH is None:
            _LOG_PATH = os.path.join(sublime.packages_path(), "User", LOG_FILE)
        try:
            if os.path.getsize(_LOG_PATH) > _MAX_LOG_SIZE:
                os.remove(_LOG_PATH)
        except OSError:
            pass
        with open(_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write("{} {}\n".format(time.strftime("%H:%M:%S"), message))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 生命周期
# ---------------------------------------------------------------------------


def plugin_loaded():
    global _settings
    _settings = sublime.load_settings(SETTINGS_FILE)
    _settings.add_on_change(PACKAGE_NAME, _on_settings_changed)
    _log("plugin_loaded (ST %s)" % sublime.version())
    sublime.set_timeout(_install_all, 0)
    sublime.set_timeout(_probe_override, 3000)


def plugin_unloaded():
    try:
        if _settings:
            _settings.clear_on_change(PACKAGE_NAME)
    except Exception:
        pass
    _restore_hover_settings()
    _uninstall_symbol_patch()
    _uninstall_lsp()
    _log("plugin_unloaded")


def _restore_hover_settings():
    """插件卸掉/改配置后，把被关掉的浏览器原生悬停还回去。"""
    try:
        windows = sublime.windows()
    except Exception:
        return
    for window in windows:
        try:
            views = window.views()
        except Exception:
            continue
        for view in views:
            try:
                settings = view.settings()
                if settings.get("show_definitions") is False:
                    settings.erase("show_definitions")
                if settings.get("lsp_dir_isolate_active") is True:
                    settings.erase("lsp_dir_isolate_active")
            except Exception:
                pass


def _on_settings_changed():
    _log("settings changed")
    _apply_all_window_settings()


def _install_all():
    try:
        if not _install_symbol_patch():
            # Default 包可能晚一点加载；本机实测它还在另一个 plugin host 里，
            # 这时会一直走本插件自己的悬停实现。
            _retry_symbol_patch(3)
    except Exception:
        _log("install symbol patch failed:\n" + traceback.format_exc())
    try:
        _install_lsp()
    except Exception:
        _log("install lsp failed:\n" + traceback.format_exc())
    # 会话恢复的 view 可能在本插件加载前就 load 完，on_load 不会再触发，
    # 这里补一遍；symbol patch 装好后再补一遍（悬停是否接管取决于它）。
    sublime.set_timeout(_apply_all_window_settings, 50)
    sublime.set_timeout(_apply_all_window_settings, 2500)


def _retry_symbol_patch(remaining):
    if _symbol_patched or remaining <= 0:
        return

    def attempt():
        try:
            ok = _install_symbol_patch()
        except Exception:
            _log("symbol patch retry error:\n" + traceback.format_exc())
            return
        if not ok:
            _retry_symbol_patch(remaining - 1)

    sublime.set_timeout(attempt, 2000)


# ---------------------------------------------------------------------------
# 内置 Goto Definition / Goto Reference 的过滤
# ---------------------------------------------------------------------------


def _is_symbol_globals(globals_dict):
    return (
        isinstance(globals_dict, dict)
        and callable(globals_dict.get("lookup_symbol"))
        and callable(globals_dict.get("navigate_to_symbol"))
    )


def _find_symbol_globals():
    """找到内置 Default/symbol.py 的模块全局字典。

    注意：ST 会把不同包分到不同的 plugin host 进程里（本机实测 Default 与
    本插件不在同一个 host），所以这里经常找不到 —— 找不到时悬停由本插件自己画。
    """
    for name, module in list(sys.modules.items()):
        if not name or module is None or "symbol" not in name.lower():
            continue
        globals_dict = getattr(module, "__dict__", None)
        if _is_symbol_globals(globals_dict):
            return globals_dict

    candidates = []
    for registry in _command_registries():
        candidates.extend(list(registry))
    try:
        for listeners in sublime_plugin.all_callbacks.values():
            candidates.extend(list(listeners))
    except Exception:
        pass

    for candidate in candidates:
        cls = candidate if isinstance(candidate, type) else candidate.__class__
        for method_name in ("run", "on_hover", "default_on_hover"):
            method = getattr(cls, method_name, None)
            globals_dict = getattr(method, "__globals__", None)
            if _is_symbol_globals(globals_dict):
                return globals_dict
    return None


def _dump_command_diagnostics():
    """找不到 symbol 模块时，把跳转命令的归属模块写进日志。"""
    global _diagnostics_done
    _diagnostics_done = True
    try:
        for registry in _command_registries():
            found = []
            for cls in list(registry):
                name = _command_name(cls)
                if not any(
                    key in name
                    for key in ("goto_definition", "goto_reference", "goto_symbol", "open_symbol")
                ):
                    continue
                module_name = getattr(cls, "__module__", "?")
                module = sys.modules.get(module_name)
                found.append(
                    "%s -> %s (module %s, lookup_symbol=%s)"
                    % (
                        name,
                        cls,
                        module_name,
                        bool(module and callable(getattr(module, "lookup_symbol", None))),
                    )
                )
            _log("commands: %r" % (found,))
    except Exception:
        _log("command diagnostics failed:\n" + traceback.format_exc())


def _command_registries():
    registries = []
    for registry_name in (
        "application_command_classes",
        "window_command_classes",
        "text_command_classes",
    ):
        registry = getattr(sublime_plugin, registry_name, None)
        if isinstance(registry, (list, tuple, dict)):
            registries.append(registry)
    return registries


def _command_name(cls):
    try:
        name = cls.name()
        if isinstance(name, str):
            return name
    except Exception:
        pass
    return getattr(cls, "__name__", "").lower()


def _install_symbol_patch():
    global _symbol_module, _symbol_checked, _symbol_patched

    globals_dict = _find_symbol_globals()
    if globals_dict is None:
        if not _symbol_checked:
            _symbol_checked = True
            _log("Default/symbol.py not reachable; hover falls back to own implementation")
        return False

    if _symbol_patched and _symbol_module is globals_dict:
        return True

    try:
        for attr in ("lookup_symbol", "lookup_references"):
            original = globals_dict.get(attr)
            while getattr(original, "__dir_isolate_wrapper__", False):
                original = getattr(original, "__wrapped__", original)
                break
            if not callable(original):
                continue
            _symbol_originals[attr] = original
            globals_dict[attr] = _make_symbol_wrapper(attr, original)
        globals_dict["_dir_isolate_patched"] = True
    except Exception:
        _log("symbol patch failed:\n" + traceback.format_exc())
        return False

    _symbol_module = globals_dict
    _symbol_patched = True
    # 原生悬停重新接管
    _restore_hover_settings()
    _log("patched built-in lookup_symbol / lookup_references")
    return True


def _make_symbol_wrapper(attr, original):
    def wrapper(*args, **kwargs):
        locations = original(*args, **kwargs)
        try:
            window = args[0] if args else kwargs.get("window")
            return _filter_locations(window, locations, attr)
        except Exception:
            _log("%s filter error:\n%s" % (attr, traceback.format_exc()))
            return locations

    wrapper.__name__ = getattr(original, "__name__", attr)
    wrapper.__dir_isolate_wrapper__ = True
    wrapper.__wrapped__ = original
    return wrapper


def _uninstall_symbol_patch():
    global _symbol_patched

    globals_dict = _symbol_module
    if globals_dict is None:
        _symbol_patched = False
        return
    try:
        for attr, original in list(_symbol_originals.items()):
            globals_dict[attr] = original
        globals_dict["_dir_isolate_patched"] = False
    except Exception:
        pass
    _symbol_originals.clear()
    _symbol_module = None
    _symbol_patched = False


def _filter_locations(window, locations, label="lookup"):
    """按当前文件所在的隔离目录过滤 SymbolLocation 列表。"""
    if not locations or window is None:
        return locations

    config = _config(window)
    if not config["enabled"]:
        return locations

    file_path = _window_file_path(window)
    if not file_path:
        return locations

    roots = _roots(config, window)
    if not roots:
        return locations

    current_root = _current_root(file_path, roots)
    if not current_root:
        _log("%s: %s not in any root" % (label, file_path))
        return locations

    siblings = _sibling_roots(roots, current_root)
    kept = []
    for location in locations:
        path = getattr(location, "path", None)
        if path is None:
            kept.append(location)
            continue
        if config["strict"]:
            if _is_under(path, current_root):
                kept.append(location)
        elif _is_under(path, current_root) or not any(
            _is_under(path, sibling) for sibling in siblings
        ):
            kept.append(location)

    if len(kept) != len(locations):
        _log(
            "%s: %d -> %d (root=%s, excluded=%s)"
            % (
                label,
                len(locations),
                len(kept),
                current_root,
                (";".join(siblings) if config.get("debug") else "%d dirs" % len(siblings))
                or "-",
            )
        )

    if not kept and config["fallback_when_empty"]:
        _log("empty after filtering, fallback to original")
        return locations
    return kept


# ---------------------------------------------------------------------------
# LSP（可选，装了 LSP 才生效）
# ---------------------------------------------------------------------------


def _install_lsp():
    global _lsp_attempts, _lsp_class, _lsp_patch_installed

    if _lsp_patch_installed:
        return

    session_class = _find_session_class()
    if session_class is None:
        _lsp_attempts += 1
        if _lsp_attempts <= MAX_LSP_ATTEMPTS:
            sublime.set_timeout(_install_lsp, 500)
        return

    _lsp_class = session_class
    try:
        if hasattr(session_class, "send_request_async"):
            _patch_send_request_async(session_class)
            seam = "send_request_async"
        elif hasattr(session_class, "request"):
            _patch_request(session_class)
            seam = "request"
        else:
            _log("unsupported LSP Session API")
            return
    except Exception:
        _log("LSP patch failed:\n" + traceback.format_exc())
        return

    _lsp_patch_installed = True
    _log("patched LSP %s.%s" % (getattr(session_class, "__module__", "?"), seam))


def _uninstall_lsp():
    global _lsp_patch_installed
    cls = _lsp_class
    if cls is None:
        return
    try:
        if getattr(cls, "_lsp_dir_isolate_installed", False):
            original = getattr(cls, "_lsp_dir_isolate_original", None)
            attr = getattr(cls, "_lsp_dir_isolate_attr", None)
            if original is not None and attr:
                setattr(cls, attr, original)
            cls._lsp_dir_isolate_installed = False
    except Exception:
        pass
    _lsp_patch_installed = False


def _find_session_class():
    for name, module in list(sys.modules.items()):
        if not name or not name.endswith("core.sessions"):
            continue
        cls = getattr(module, "Session", None)
        if cls is not None and (
            hasattr(cls, "send_request_async") or hasattr(cls, "request")
        ):
            return cls
    for module_name in ("LSP.plugin.core.sessions", "LSP.core.sessions"):
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        cls = getattr(module, "Session", None)
        if cls is not None:
            return cls
    return None


def _patch_send_request_async(session_class):
    original = session_class.send_request_async

    def send_request_async(self, request, on_result, on_error=None):
        if not callable(on_result):
            return original(self, request, on_result, on_error)
        return original(self, request, _wrap_lsp_callback(self, request, on_result), on_error)

    session_class.send_request_async = send_request_async
    session_class._lsp_dir_isolate_installed = True
    session_class._lsp_dir_isolate_original = original
    session_class._lsp_dir_isolate_attr = "send_request_async"


def _patch_request(session_class):
    original = session_class.request

    def request(self, r):
        controller = original(self, r)
        handlers = getattr(self, "_response_handlers", None)
        if isinstance(handlers, dict):
            for request_id, entry in list(handlers.items()):
                if entry and entry[0] is r:
                    handlers[request_id] = (
                        entry[0],
                        _wrap_lsp_callback(self, r, entry[1]),
                        entry[2],
                    )
                    break
        return controller

    session_class.request = request
    session_class._lsp_dir_isolate_installed = True
    session_class._lsp_dir_isolate_original = original
    session_class._lsp_dir_isolate_attr = "request"


def _wrap_lsp_callback(session, request, on_result):
    def wrapped(result):
        try:
            result = _filter_lsp_response(session, request, result)
        except Exception:
            _log("LSP filter error:\n" + traceback.format_exc())
        on_result(result)

    return wrapped


def _filter_lsp_response(session, request, result):
    if result is None:
        return result

    method = getattr(request, "method", None)
    window = getattr(session, "window", None)
    config = _config(window)

    if not config["enabled"] or method not in config["methods"]:
        return result

    file_path = _request_file_path(session, request)
    if not file_path:
        return result

    roots = _roots(config, window)
    if not roots:
        return result

    current_root = _current_root(file_path, roots)
    if not current_root:
        return result

    if isinstance(result, dict):
        items = [result]
        single = True
    elif isinstance(result, list):
        items = result
        single = False
    else:
        return result

    if not items:
        return result

    siblings = _sibling_roots(roots, current_root)
    kept = [item for item in items if _keep_lsp_item(item, config, current_root, siblings)]

    _log(
        "%s: %d -> %d (root=%s)"
        % (method, len(items), len(kept), current_root)
    )

    if len(kept) == len(items):
        return result

    if not kept:
        if config["fallback_when_empty"]:
            return result
        return None if single else []

    return kept[0] if single else kept


def _keep_lsp_item(item, config, current_root, siblings):
    path = _item_path(item)
    if path is None:
        return True
    if config["strict"]:
        return _is_under(path, current_root)
    if _is_under(path, current_root):
        return True
    for sibling in siblings:
        if _is_under(path, sibling):
            return False
    return True


def _item_path(item):
    if not isinstance(item, dict):
        return None
    uri = None
    if isinstance(item.get("uri"), str):
        uri = item["uri"]
    elif isinstance(item.get("targetUri"), str):
        uri = item["targetUri"]
    else:
        location = item.get("location")
        if isinstance(location, dict) and isinstance(location.get("uri"), str):
            uri = location["uri"]
    if not uri:
        return None
    return _uri_to_path(uri)


def _uri_to_path(uri):
    if not uri.startswith("file:"):
        return None
    for module in list(sys.modules.values()):
        func = getattr(module, "uri_to_filename", None)
        if callable(func) and getattr(module, "__name__", "").endswith("core.url"):
            try:
                return func(uri)
            except Exception:
                break
    from urllib.parse import unquote, urlparse

    path = unquote(urlparse(uri).path)
    if os.name == "nt" and len(path) > 2 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return path


def _request_file_path(session, request):
    view = getattr(request, "view", None)
    if view is not None:
        try:
            if view.is_valid():
                name = view.file_name()
                if name:
                    return name
        except Exception:
            pass

    window = getattr(session, "window", None)
    if window is None:
        return None

    name = _window_file_path(window)
    if name:
        return name
    try:
        return _last_file_by_window.get(window.id())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 目录工具
# ---------------------------------------------------------------------------


def _window_file_path(window):
    try:
        active = window.active_view()
    except Exception:
        active = None
    if active is not None:
        try:
            name = active.file_name()
            if name:
                return name
        except Exception:
            pass
    try:
        return _last_file_by_window.get(window.id())
    except Exception:
        return None


def _roots(config, window):
    roots = []

    raw = config.get("roots")
    if isinstance(raw, str):
        raw = [raw]

    if raw:
        for pattern in raw:
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            expanded = os.path.expandvars(os.path.expanduser(pattern.strip()))
            if os.altsep:
                expanded = expanded.replace(os.altsep, os.sep)
                expanded = expanded.replace("/", os.sep)
            matches = glob.glob(expanded) if glob.has_magic(expanded) else [expanded]
            for match in matches:
                if os.path.isdir(match):
                    roots.append(os.path.normpath(os.path.abspath(match)))
    elif config.get("auto_roots_from_window", False) and window is not None:
        try:
            roots = [os.path.normpath(folder) for folder in window.folders()]
        except Exception:
            roots = []

    unique = []
    seen = set()
    for root in roots:
        key = os.path.normcase(root)
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return unique


def _current_root(file_path, roots):
    best = None
    for root in roots:
        if _is_under(file_path, root):
            if best is None or len(root) > len(best):
                best = root
    return best


def _sibling_roots(roots, current_root):
    """当前目录之外的其它隔离目录。

    父子目录也算不同隔离区：配置 `Branch*` + `Branch*/*` 时，
    `Branch1` 和 `Branch1/CRM_NEW` 各自独立，编辑 CRM_NEW 时不会看到
    `Branch1` 根下其它位置的结果（判断顺序见 `_filter_locations`：
    先看是否在当前 root 里，避免把当前 root 自己排除掉）。
    """
    current = os.path.normcase(current_root)
    return [root for root in roots if os.path.normcase(root) != current]


def _short_dir_list(dirs, limit=4):
    """info 面板里把一长串排除目录压缩一下。"""
    if not dirs:
        return "（无）"
    if len(dirs) <= limit:
        return ", ".join(dirs)
    return "%s … 还有 %d 个" % (", ".join(dirs[:limit]), len(dirs) - limit)


def _is_under(path, root):
    if not path or not root:
        return False
    normalized_path = os.path.normcase(os.path.normpath(path))
    normalized_root = os.path.normcase(os.path.normpath(root))
    if normalized_path == normalized_root:
        return True
    if not normalized_root.endswith(os.sep):
        normalized_root += os.sep
    return normalized_path.startswith(normalized_root)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _config(window=None):
    config = dict(DEFAULTS)

    try:
        if _settings is not None:
            for key in DEFAULTS:
                value = _settings.get(key)
                if value is not None:
                    config[key] = value
    except Exception:
        pass

    if window is not None:
        try:
            data = window.project_data() or {}
            override = (data.get("settings") or {}).get(PROJECT_KEY)
            if isinstance(override, dict):
                config.update(override)
        except Exception:
            pass

    methods = config.get("methods")
    if not isinstance(methods, list):
        config["methods"] = list(DEFAULT_METHODS)

    return config


# ---------------------------------------------------------------------------
# 覆盖内置 goto_definition / goto_reference（过滤后展示）
# ---------------------------------------------------------------------------

PROBE_SYMBOL = "__dir_isolate_probe_zzz__"
_probe_done = False
_probe_called = False


def _lookup_definition(window, symbol, kind=None):
    if kind is None:
        kind = sublime.KIND_ID_AMBIGUOUS
    return window.symbol_locations(
        symbol,
        sublime.SYMBOL_SOURCE_ANY,
        sublime.SYMBOL_TYPE_DEFINITION,
        kind_id=kind,
    )


def _lookup_references(window, symbol):
    return window.symbol_locations(
        symbol,
        sublime.SYMBOL_SOURCE_ANY,
        sublime.SYMBOL_TYPE_REFERENCE,
    )


def _symbol_at_point(view, pt):
    symbol = view.substr(
        view.expand_by_class(
            pt,
            sublime.CLASS_WORD_START | sublime.CLASS_WORD_END,
            "[]{}()<>:.",
        )
    )
    locations = _lookup_definition(view.window(), symbol)
    if not locations:
        symbol = view.substr(view.word(pt))
        locations = _lookup_definition(view.window(), symbol)
    return symbol, locations


def _format_location(location):
    return "%s:%d" % (location.display_name, location.row)


def _navigate(window, symbol, locations, placeholder, defer=False):
    if not locations:
        sublime.status_message("Unable to find " + symbol)
        return

    if len(locations) == 1:
        _open_location(window, locations[0])
        return

    seen = set()
    unique = []
    for location in locations:
        key = (
            os.path.normcase(getattr(location, "path", "") or ""),
            getattr(location, "row", 0),
            getattr(location, "col", 0),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(location)

    if len(unique) < len(locations):
        _log("%s: %d -> %d duplicate" % (symbol, len(locations), len(unique)))
    locations = unique

    if len(locations) == 1:
        _open_location(window, locations[0])
        return

    def on_select(index, event=None):
        if index < 0:
            return
        _open_location(window, locations[index])

    def on_highlight(index):
        if index < 0:
            return
        window.open_file(
            locations[index].path_encoded_position(),
            sublime.ENCODED_POSITION | sublime.FORCE_GROUP | sublime.TRANSIENT,
        )

    def show():
        try:
            items = [
                sublime.QuickPanelItem(
                    _format_location(location),
                    annotation=location.syntax,
                    kind=location.kind,
                )
                for location in locations
            ]
            window.show_quick_panel(
                items,
                on_select,
                flags=sublime.WANT_EVENT,
                on_highlight=on_highlight,
                placeholder=placeholder,
            )
        except Exception:
            # QuickPanelItem/注解在个别 ST 版本上不认，退成纯文本列表
            _log("quick panel fallback:\n" + traceback.format_exc())
            window.show_quick_panel(
                [_format_location(location) for location in locations],
                on_select,
                flags=sublime.WANT_EVENT,
                on_highlight=on_highlight,
                placeholder=placeholder,
            )

    if defer:
        # 鼠标事件还没处理完时弹面板会被随后的 mouse-up 关掉，挪到下一拍
        sublime.set_timeout(show, 0)
    else:
        show()


def _open_location(window, location):
    window.open_file(
        location.path_encoded_position(),
        sublime.ENCODED_POSITION | sublime.FORCE_GROUP,
    )


class DirIsolateGotoDefinitionCommand(sublime_plugin.WindowCommand):
    """替代内置 goto_definition：结果按当前隔离目录过滤。"""

    def name(self):
        return "dir_isolate_goto_definition"

    def run(
        self,
        event=None,
        symbol=None,
        kind=sublime.KIND_ID_AMBIGUOUS,
        side_by_side=False,
        replace=False,
        clear_to_right=False,
    ):
        global _probe_called

        window = self.window
        view = window.active_view()

        if symbol == PROBE_SYMBOL:
            _probe_called = True

        if not symbol and not view:
            return

        pt = -1
        if not symbol:
            if event and "x" in event and "y" in event:
                pt = view.window_to_text((event["x"], event["y"]))
            elif len(view.sel()) > 0:
                pt = view.sel()[0].begin()
            else:
                pt = -1
            symbol, locations = _symbol_at_point(view, pt)
        else:
            locations = _lookup_definition(window, symbol, kind)

        if not symbol or not symbol.strip():
            # Ctrl+左键点在空白处时不要弹 “Unable to find ”
            return

        locations = _filter_locations(window, locations, "goto_definition")
        if pt >= 0 and view is not None:
            # User::Role 只跳 User 命名空间下的 Role
            locations = _disambiguate_definitions(view, pt, symbol, locations)
        _log("goto_definition(%s): %d locations" % (symbol, len(locations)))

        if symbol == PROBE_SYMBOL:
            return

        if (
            event
            and pt >= 0
            and view is not None
            and _point_in_locations(view, pt, symbol, locations)
        ):
            # Ctrl+左键点在定义自身上：和悬停定义处一致，列引用（不是原地再打开一次）
            _log("goto_definition(%s): on definition -> references" % symbol)
            window.run_command(
                "dir_isolate_goto_reference",
                {
                    "symbol": symbol,
                    "point": pt,
                    "defer": True,
                    "exclude_point": True,
                },
            )
            return

        _navigate(
            window,
            symbol,
            locations,
            "Definitions of " + symbol,
            defer=bool(event),
        )

    def is_visible(self, event=None, **args):
        return True

    def want_event(self):
        return True


class DirIsolateGotoReferenceCommand(sublime_plugin.WindowCommand):
    """替代内置 goto_reference：结果按当前隔离目录过滤。"""

    def name(self):
        return "dir_isolate_goto_reference"

    def run(
        self,
        symbol=None,
        side_by_side=False,
        replace=False,
        clear_to_right=False,
        point=None,
        defer=False,
        exclude_point=False,
    ):
        window = self.window
        view = window.active_view()

        if not symbol and not view:
            return

        pt = point if point is not None else -1
        namespace, includes, bases = [], [], []
        if not symbol:
            pt = view.sel()[0].begin() if len(view.sel()) > 0 else -1
            symbol = view.substr(
                view.expand_by_class(
                    pt,
                    sublime.CLASS_WORD_START | sublime.CLASS_WORD_END,
                    "[]{}()<>:.",
                )
            )
            namespace, includes, bases = _reference_scope(view, window, pt, symbol)
            locations = _lookup_references(window, symbol)
            if not locations:
                word = view.substr(view.word(pt))
                if word != symbol:
                    symbol = word
                    namespace, includes, bases = _reference_scope(
                        view, window, pt, symbol
                    )
                    locations = _lookup_references(window, symbol)
        else:
            if view is not None and pt >= 0:
                namespace, includes, bases = _reference_scope(view, window, pt, symbol)
            locations = _lookup_references(window, symbol)

        locations = _filter_locations(window, locations, "goto_reference")
        locations = _filter_references_for_scope(
            locations, symbol, namespace, includes, bases, window
        )
        if exclude_point and pt >= 0 and view is not None:
            # 从定义处点进来时，把定义自己那条去掉
            locations = _without_current_point(view, pt, symbol, locations)
        _log("goto_reference(%s): %d locations" % (symbol, len(locations)))

        # controller action -> config/routes.rb 对应行（只在定义处触发）
        route_hits = []
        if exclude_point and pt >= 0 and view is not None:
            route_hits = _route_locations(view, pt, symbol)

        if not locations and view is not None:
            # 先看已打开的文件，再退到后台扫描当前 root
            locations = _filter_locations(
                window,
                _references_in_open_files(view, -1, symbol),
                "goto_reference:open-file",
            )
            locations = _filter_references_for_scope(
                locations, symbol, namespace, includes, bases, window
            )

        if locations or route_hits:
            merged = _merge_locations(locations, route_hits)
            _navigate(
                window,
                symbol,
                merged,
                ("References / Routes for " if route_hits else "References to ")
                + symbol,
                defer=defer,
            )
            return

        def on_done(scanned):
            extra = (
                _filter_locations(window, scanned, "goto_reference:scan")
                if scanned
                else []
            )
            extra = _filter_references_for_scope(
                extra, symbol, namespace, includes, bases, window
            )
            if not extra and namespace:
                # 作用域过滤太严就退回未过滤结果，别让 Shift+F12 变成空列表
                extra = _filter_locations(window, scanned, "goto_reference:scan")
            if exclude_point and pt >= 0 and view is not None:
                extra = _without_current_point(view, pt, symbol, extra)
            _log("goto_reference(%s): %d scanned" % (symbol, len(extra)))
            _navigate(
                window,
                symbol,
                extra,
                "References to " + symbol,
                defer=defer,
            )

        _async_reference_search(window, symbol, on_done)

    def is_visible(self, event=None, **args):
        return True

    def want_event(self):
        return True


class DirIsolateGotoSymbolInProjectCommand(sublime_plugin.WindowCommand):
    """替代内置 goto_symbol_in_project（Ctrl+Shift+R）：结果同样按隔离目录过滤。"""

    def name(self):
        return "dir_isolate_goto_symbol_in_project"

    def run(self, query=None):
        self.window.show_input_panel(
            "Goto Symbol in Project:",
            query or "",
            self._on_query,
            None,
            None,
        )

    def _on_query(self, query):
        window = self.window
        query = (query or "").strip()
        if not query:
            return

        try:
            locations = window.symbol_locations(
                query,
                sublime.SYMBOL_SOURCE_ANY,
                sublime.SYMBOL_TYPE_DEFINITION,
            )
        except Exception:
            _log("goto_symbol_in_project failed:\n" + traceback.format_exc())
            return

        locations = _filter_locations(window, locations, "goto_symbol_in_project")
        _log("goto_symbol_in_project(%s): %d locations" % (query, len(locations)))
        _navigate(window, query, locations, "Symbols matching " + query)


def _probe_override():
    """启动后探测一次：确认 ST 真的把 goto_definition 派发给了插件命令。"""
    global _probe_done
    if _probe_done:
        return
    window = sublime.active_window()
    if window is None:
        sublime.set_timeout(_probe_override, 1000)
        return
    if not _config(window).get("roots"):
        _log("probe: no roots configured, skip")
        return
    _probe_done = True
    config = _config(window)
    window.run_command("goto_definition", {"symbol": PROBE_SYMBOL})
    sublime.set_timeout(
        lambda: _log(
            ("probe: redirect ACTIVE" if _probe_called else "probe: redirect NOT ACTIVE")
        )
        if (not _probe_called or config.get("debug"))
        else None,
        300,
    )
    if config.get("debug") and config.get("selftest_symbol"):
        symbol = config["selftest_symbol"]
        sublime.set_timeout(
            lambda: window.run_command("dir_isolate_selftest", {"symbol": symbol}),
            1200,
        )


# ---------------------------------------------------------------------------
# 监听 / 命令
# ---------------------------------------------------------------------------


_HOVER_CSS = """
body { font-family: system; }
h1 { font-size: 1.05rem; font-weight: bold; margin: 0 0 0.4em 0; }
h1 code { font-size: 0.9em; font-weight: normal; color: color(var(--foreground) a(0.7)); }
p { font-size: 1rem; margin: 0; line-height: 1.35; }
a { text-decoration: none; }
span.syntax { color: color(var(--foreground) a(0.5)); font-style: italic; font-size: 0.9em; padding-left: 6px; }
"""


def _open_target(location, add_jump_point=-1):
    """弹窗里的链接优先用内置 open_symbol_definition；不可用时退回 open_file。"""
    position = location.path_encoded_position()
    for cls in getattr(sublime_plugin, "window_command_classes", ()):
        if getattr(cls, "__name__", "") == "OpenSymbolDefinition":
            args = {"path": position, "hide_popup": True}
            if add_jump_point is not None and add_jump_point >= 0:
                args["add_jump_point"] = add_jump_point
            return "open_symbol_definition", args
    return "open_file", {"file": position, "encoded_position": True}


def _location_link(location, add_jump_point=-1):
    command, args = _open_target(location, add_jump_point)
    # sublime.command_url 已经做过 HTML 转义，这里不能再转一次，
    # 否则 href 里的引号会变成 &amp;quot;，点击时命令解析失败。
    href = sublime.command_url(command, args)
    return '<a href="%s">%s</a> <span class="syntax">%s</span>' % (
        href,
        html.escape(_format_location(location)),
        html.escape(location.syntax or ""),
    )


def _definitions_html(symbol, definitions, references, max_refs=30, add_jump_point=-1):
    parts = ["<body id=show-definitions><style>%s</style>" % _HOVER_CSS]
    escaped = html.escape(symbol)

    if definitions:
        parts.append(
            "<h1>Definition%s of <code>%s</code></h1><p>%s</p>"
            % (
                "s" if len(definitions) > 1 else "",
                escaped,
                "<br>".join(
                    _location_link(location, add_jump_point) for location in definitions
                ),
            )
        )

    if references:
        shown = references[:max_refs]
        more = len(references) - len(shown)
        parts.append(
            "%s<h1>Reference%s of <code>%s</code></h1><p>%s%s</p>"
            % (
                "<br>" if definitions else "",
                "s" if len(references) > 1 else "",
                escaped,
                "<br>".join(
                    _location_link(location, add_jump_point) for location in shown
                ),
                ("<br>%d more not shown" % more) if more > 0 else "",
            )
        )

    parts.append("</body>")
    return "".join(parts)


def _scanning_html(symbol):
    """定义处还没拿到引用时的占位弹窗，扫描完会替换掉。"""
    return (
        '<body id=show-definitions><style>%s</style>'
        "<h1>References of <code>%s</code></h1><p>scanning…</p></body>"
        % (_HOVER_CSS, html.escape(symbol))
    )


class _HitLocation(object):
    """和 SymbolLocation 结构兼容的最小对象，供弹窗渲染使用。"""

    def __init__(self, path, row, col, syntax):
        self.path = path
        self.row = row
        self.col = col
        self.syntax = syntax
        self.kind = (sublime.KIND_ID_AMBIGUOUS, "", "")
        self.display_name = os.path.basename(path)

    def path_encoded_position(self):
        return "%s:%d:%d" % (self.path, self.row, self.col)


def _view_syntax_name(view):
    try:
        raw = view.settings().get("syntax") or ""
    except Exception:
        return ""
    name = os.path.basename(raw)
    for ext in (".sublime-syntax", ".tmLanguage"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def _point_hits_location(view, location, point, symbol):
    """鼠标点（view 内偏移）是否落在这一处上。

    索引里的 `col` 偶尔比实际词首偏 1（`def foo` 会指到 `foo` 的第二个字符），
    所以两边各放宽 2 个字符，免得悬停/点击正好差一格就认不出来。
    """
    path = getattr(location, "path", None)
    file_name = view.file_name()
    if not path or not file_name:
        return False
    if os.path.normcase(path) != os.path.normcase(file_name):
        return False
    try:
        begin = view.text_point(
            max(location.row - 1, 0), max(location.col, 0)
        )
    except Exception:
        return False
    return begin - 2 <= point <= begin + len(symbol) + 2


def _without_current_point(view, point, symbol, locations):
    """把鼠标正指着的那一处去掉（否则悬停在定义上会把它自己列出来）。"""
    kept = []
    for location in locations:
        if _point_hits_location(view, location, point, symbol):
            continue
        kept.append(location)
    return kept


def _references_in_open_files(view, point, symbol, limit=60):
    """ST 的引用索引只覆盖部分语法作用域，很多时候是 0 条；这里补扫已打开的文件。"""
    window = view.window()
    if window is None:
        return []
    try:
        pattern = re.compile(r"\b%s\b" % re.escape(symbol))
    except re.error:
        return []

    hits = []
    for other in window.views():
        path = other.file_name()
        if not path:
            continue
        try:
            regions = other.find_all(pattern)
        except Exception:
            continue
        syntax = _view_syntax_name(other)
        for region in regions:
            if other.id() == view.id() and region.begin() <= point <= region.end():
                continue
            row, col = other.rowcol(region.begin())
            hits.append(_HitLocation(path, row + 1, col, syntax))
            if len(hits) >= limit:
                return hits
    return hits


# ---- 项目内引用扫描（ST 的引用索引不覆盖方法调用时的兜底） ----------------

SCAN_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".vscode",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    "bower_components",
    "vendor",
    "build",
    "dist",
    "target",
    "tmp",
    "temp",
    "log",
    "logs",
    "coverage",
    "bin",
    "obj",
    "Pods",
    "DerivedData",
    ".gradle",
    ".next",
    ".nuxt",
    "site-packages",
}

SCAN_EXTENSIONS = (
    ".rb",
    ".erb",
    ".rake",
    ".gemspec",
    ".py",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".vue",
    ".svelte",
    ".php",
    ".go",
    ".java",
    ".kt",
    ".kts",
    ".cs",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".m",
    ".mm",
    ".swift",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".sass",
    ".less",
    ".sql",
    ".yml",
    ".yaml",
    ".json",
    ".slim",
    ".haml",
    ".xml",
)

SCAN_MAX_FILE_BYTES = 1024 * 1024
REF_CACHE_TTL = 300
_ref_cache = {}
_ref_scan_pending = {}
# view.id() -> (point, symbol)，用来判断扫描回来后鼠标是否还停在同一处。
_hover_sessions = {}


def _scan_extensions(config):
    raw = config.get("reference_scan_extensions")
    if isinstance(raw, str):
        raw = [raw]
    if not raw:
        return SCAN_EXTENSIONS
    result = set()
    for ext in raw:
        if not isinstance(ext, str) or not ext.strip():
            continue
        ext = ext.strip().lower()
        if not ext.startswith("."):
            ext = "." + ext
        result.add(ext)
    return tuple(result) or SCAN_EXTENSIONS


def _scan_symbol_in_root(root, symbol, limit, extensions):
    """在 root 下逐行找整词匹配，返回 [(path, row, col)]。"""
    try:
        pattern = re.compile(r"(?<![\w$])%s(?![\w$])" % re.escape(symbol))
    except re.error:
        return []

    skip = set()
    for name in SCAN_SKIP_DIRS:
        skip.add(name.lower())

    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name
            for name in dirnames
            if not name.startswith(".") and name.lower() not in skip
        ]
        for name in filenames:
            if os.path.splitext(name)[1].lower() not in extensions:
                continue
            path = os.path.join(dirpath, name)
            try:
                if os.path.getsize(path) > SCAN_MAX_FILE_BYTES:
                    continue
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    for lineno, line in enumerate(handle, 1):
                        for match in pattern.finditer(line):
                            hits.append((path, lineno, match.start()))
                            if len(hits) >= limit:
                                return hits
            except (OSError, UnicodeError):
                continue
    return hits


def _scan_root_hits(root, symbol, limit, extensions):
    key = (os.path.normcase(root), symbol, limit, extensions)
    entry = _ref_cache.get(key)
    now = time.time()
    if entry and now - entry[0] < REF_CACHE_TTL:
        return entry[1]
    hits = _scan_symbol_in_root(root, symbol, limit, extensions)
    _ref_cache[key] = (now, hits)
    if len(_ref_cache) > 64:
        oldest = sorted(_ref_cache.items(), key=lambda item: item[1][0])[:16]
        for old_key, _ in oldest:
            _ref_cache.pop(old_key, None)
    return hits


def _hits_to_locations(hits):
    return [_HitLocation(path, row, col, "") for path, row, col in hits]


def _current_scan_root(window):
    config = _config(window)
    if not config.get("reference_scan", True):
        return None, config
    file_path = _window_file_path(window)
    roots = _roots(config, window)
    root = _current_root(file_path, roots) if file_path else None
    return root, config


def _clear_hover_session(view):
    try:
        _hover_sessions.pop(view.id(), None)
    except Exception:
        pass


def _start_reference_scan(window, view, symbol, point):
    root, config = _current_scan_root(window)
    if not root:
        return
    try:
        limit = int(config.get("reference_scan_limit", 400) or 400)
    except (TypeError, ValueError):
        limit = 400
    extensions = _scan_extensions(config)
    key = (os.path.normcase(root), symbol, limit, extensions)
    if _ref_scan_pending.get(key):
        return
    _ref_scan_pending[key] = True
    session = (view.id(), point, symbol)

    def worker():
        try:
            hits = _scan_root_hits(root, symbol, limit, extensions)
        except Exception:
            _log("reference scan failed:\n" + traceback.format_exc())
            hits = []
        finally:
            _ref_scan_pending.pop(key, None)
        sublime.set_timeout(
            lambda: _finish_reference_scan(window, session, symbol, hits), 0
        )

    sublime.set_timeout_async(worker, 0)


def _finish_reference_scan(window, session, symbol, hits):
    """扫描完成后，如果鼠标还停在同一处就把弹窗内容更新一下。"""
    try:
        view_id, point = session[0], session[1]
        info = _hover_sessions.get(view_id)
        if not info or info[0] != point or info[1] != symbol:
            return
        mode = info[2] if len(info) > 2 else "shown"

        view = window.active_view()
        if view is None or view.id() != view_id:
            return
        if mode == "shown" and not view.is_popup_visible():
            # 弹窗已经被用户关掉/移开，不再打扰
            return

        filtered_definitions = _filter_locations(
            window, _lookup_definition(window, symbol), "hover:definition"
        )
        if not _point_in_locations(view, point, symbol, filtered_definitions):
            # 悬停的是调用处，不列引用
            return

        filtered_definitions = _disambiguate_definitions(
            view, point, symbol, filtered_definitions
        )
        namespace, includes, bases = _definition_scope(
            view, point, symbol, filtered_definitions
        )

        # 定义处不显示“自己”
        definitions = _without_current_point(
            view, point, symbol, filtered_definitions
        )
        references = _filter_locations(
            window, _hits_to_locations(hits), "hover:scan-reference"
        )
        references = _filter_references_for_scope(
            references, symbol, namespace, includes, bases, window
        )
        references = _without_current_point(view, point, symbol, references)
        # controller action 顺带把 routes.rb 里对应的行列出来
        references = _merge_locations(
            references, _route_locations(view, point, symbol)
        )
        if not references:
            if mode == "scanning":
                # 占位弹窗没有可显示的内容，收掉
                try:
                    view.hide_popup()
                except Exception:
                    pass
                _clear_hover_session(view)
            return

        _log("hover(%s): scan %d ref" % (symbol, len(references)))
        _hover_sessions[view_id] = (point, symbol, "shown")
        view.show_popup(
            _definitions_html(symbol, definitions, references, add_jump_point=point),
            flags=sublime.HIDE_ON_MOUSE_MOVE_AWAY,
            location=point,
            max_width=1024,
        )
    except Exception:
        _log("reference scan render failed:\n" + traceback.format_exc())


def _async_reference_search(window, symbol, on_done):
    """给 goto_reference 用：索引里没有时，后台扫一遍当前 root 再回调。"""
    root, config = _current_scan_root(window)
    if not root:
        on_done([])
        return
    try:
        limit = int(config.get("reference_scan_limit", 400) or 400)
    except (TypeError, ValueError):
        limit = 400
    extensions = _scan_extensions(config)

    def worker():
        try:
            hits = _scan_root_hits(root, symbol, limit, extensions)
        except Exception:
            _log("reference scan failed:\n" + traceback.format_exc())
            hits = []
        locations = _hits_to_locations(hits)
        sublime.set_timeout(lambda: on_done(locations), 0)

    sublime.set_timeout_async(worker, 0)


def _point_in_locations(view, point, symbol, locations):
    """鼠标是否正指在其中一个定义位置上。"""
    return any(
        _point_hits_location(view, location, point, symbol)
        for location in locations
    )


def _qualifiers_at_point(view, point, symbol):
    """取鼠标左边的作用域前缀，例如 `User::Role` 里的 ["User"]。"""
    try:
        line = view.line(point)
        prefix = view.substr(sublime.Region(line.begin(), point))
    except Exception:
        return []
    # 去掉光标右边没选中的半个单词：`User::Ro|le` -> `User::`
    prefix = re.sub(r"[A-Za-z0-9_]*$", "", prefix)
    match = re.search(r"((?:[A-Za-z_]\w*::)+)$", prefix)
    if not match:
        return []
    return [part for part in match.group(1).split("::") if part]


_namespace_cache = {}
_source_line_cache = {}


def _file_stamp(path):
    """文件身份 = 路径 + mtime + 大小（文件改过就让各种缓存失效）。"""
    try:
        stat = os.stat(path)
        return (os.path.normcase(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (os.path.normcase(path), 0, 0)


def _source_lines(path):
    """按文件缓存所有行（命名空间推断要反复读同一批文件）。

    缓存键带上 mtime/size：文件改过（git 切分支、外部格式化）就重新读，
    免得拿旧内容判断命名空间。
    """
    key = _file_stamp(path)
    if key in _source_line_cache:
        return _source_line_cache[key]
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        lines = []
    if len(_source_line_cache) > 200:
        _source_line_cache.clear()
    _source_line_cache[key] = lines
    return lines


def _namespace_chain(path, row):
    """读定义所在文件，返回该行所处的 class/module 链。

    支持 `class User::Role` 和 `module User` / `class Role` 两种写法。
    """
    key = _file_stamp(path) + (row,)
    if key in _namespace_cache:
        return _namespace_cache[key]

    chain = []
    try:
        stack = []
        for index, line in enumerate(_source_lines(path), 1):
            if index > row:
                break
            match = re.match(
                r"^([ \t]*)(?:class|module)\s+([A-Za-z_][\w:]*)", line
            )
            if not match:
                continue
            indent = len(match.group(1).replace("\t", "    "))
            names = [name for name in match.group(2).split("::") if name]
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, names))
        for _, names in stack:
            chain.extend(names)
    except Exception:
        chain = []

    if len(_namespace_cache) > 500:
        _namespace_cache.clear()
    _namespace_cache[key] = chain
    return chain


def _qualified_symbol(view, point, symbol):
    """`User::Role` 里悬停 Role 时返回完整的 `User::Role`，否则返回 symbol。"""
    qualifiers = _qualifiers_at_point(view, point, symbol)
    if not qualifiers:
        return symbol
    return "::".join(qualifiers + [symbol])


_scope_cache = {}
_const_scope_cache = {}

SCOPE_DEPTH = 5


def _read_scope(path, row):
    """直接读文件，返回该行所在的 (class/module 链, include/extend/prepend, 父类)。"""
    stack = []
    for index, line in enumerate(_source_lines(path), 1):
        if index > row:
            break

        match = re.match(
            r"^([ \t]*)(class|module)\s+([A-Za-z_][\w:]*)(?:\s*<\s*([A-Za-z_][\w:]*))?",
            line,
        )
        if match:
            indent = len(match.group(1).replace("\t", "    "))
            names = [name for name in match.group(3).split("::") if name]
            base = match.group(4)
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append(
                (
                    indent,
                    names,
                    [],
                    [part for part in base.split("::") if part] if base else [],
                )
            )
            continue

        match = re.match(r"^([ \t]*)(include|extend|prepend)\s+(.+)$", line)
        if match and stack:
            indent = len(match.group(1).replace("\t", "    "))
            if indent <= stack[-1][0]:
                continue
            for name in re.findall(r"[A-Z][\w:]*", match.group(3)):
                stack[-1][2].append([part for part in name.split("::") if part])

    chain = []
    includes = []
    bases = []
    for _, names, extra, parent in stack:
        chain.extend(names)
        includes.extend(extra)
        if parent:
            bases.append(parent)
    return chain, includes, bases


def _constant_scope_location(window, names):
    """常量名 `A::B` → 它的定义位置 (path, row)，只在当前隔离目录里找。

    项目里同名类不少（`ContactsController` 就有好几个），一定要核对命名空间。
    """
    key = (window.id(), tuple(names))
    if key in _const_scope_cache:
        return _const_scope_cache[key]

    result = None
    try:
        locations = _lookup_definition(window, names[-1])
    except Exception:
        locations = []

    current = None
    try:
        file_path = _window_file_path(window)
        if file_path:
            current = _current_root(file_path, _roots(_config(window), window))
    except Exception:
        current = None

    for location in locations or []:
        path = getattr(location, "path", None)
        if not path:
            continue
        if current and not _is_under(path, current):
            continue
        if _namespace_matches(_namespace_chain(path, location.row), names):
            result = (path, location.row)
            break

    if len(_const_scope_cache) > 300:
        _const_scope_cache.clear()
    _const_scope_cache[key] = result
    return result


def _expand_ancestors(chain, includes, bases, window):
    """把 include / 父类一层层展开（`A < B < C`、模块再 include 模块都算）。"""
    if window is None:
        return includes, bases

    seen = {tuple(chain)}
    frontier = []
    for names in list(includes) + list(bases):
        key = tuple(names)
        if key in seen:
            continue
        seen.add(key)
        frontier.append(key)

    extra = []
    for _ in range(SCOPE_DEPTH):
        if not frontier:
            break
        next_frontier = []
        for names in frontier:
            found = _constant_scope_location(window, list(names))
            if not found:
                continue
            sub_chain, sub_includes, sub_bases = _read_scope(found[0], found[1])
            for more in sub_includes + sub_bases:
                key = tuple(more)
                if key in seen:
                    continue
                seen.add(key)
                extra.append(more)
                next_frontier.append(key)
            del sub_chain
        frontier = next_frontier

    return includes + extra, bases


def _enclosing_scope(path, row, window=None):
    """该行所在的 class/module 链，以及 include / 父类（可递归展开）。

    返回 (chain, includes, bases)，例如：

        class Client::ContactsController < BaseResourceController
          include Helper::ContactInfoHelper
          include TaskListHelper
          def cancan_handle

    -> (["Client", "ContactsController"],
        [["Helper", "ContactInfoHelper"], ["TaskListHelper"]],
        [["BaseResourceController"]])

    传了 window 时会把 include 的模块、父类的父类……继续展开，
    这样 `def` 在 `ApplicationController`、调用写在孙子类里也能对上。
    """
    key = _file_stamp(path) + (row, window.id() if window is not None else 0)
    if key in _scope_cache:
        return _scope_cache[key]

    chain, includes, bases = _read_scope(path, row)
    includes, bases = _expand_ancestors(chain, includes, bases, window)

    if len(_scope_cache) > 500:
        _scope_cache.clear()
    _scope_cache[key] = (chain, includes, bases)
    return chain, includes, bases


def _namespace_matches(candidate, names):
    """candidate 与 names 互相是后缀就算同一个（相对/绝对写法都兼容）。"""
    if not candidate or not names:
        return False
    if len(candidate) >= len(names):
        return candidate[-len(names) :] == names
    return names[-len(candidate) :] == candidate


def _receiver_at_point(view, point, symbol):
    """光标前面写了 `A::B.` / `Const.` 这种接收者吗？

    返回 ("constant", ["A", "B"]) 表示接收者是个常量（可以按命名空间筛）；
    ("other", []) 表示是 `obj.` 这种不知道类型的接收者；None 表示没有接收者
    （或者是在写 `def self.foo` / `self.foo`，按当前类的作用域处理）。
    """
    try:
        begin = view.line(point).begin()
        prefix = view.substr(sublime.Region(begin, point))
    except Exception:
        return None, []
    prefix = re.sub(r"[A-Za-z0-9_]*$", "", prefix)
    match = re.search(r"([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)\s*\.\s*$", prefix)
    if not match:
        return None, []
    receiver = match.group(1)
    if receiver in ("self", "super"):
        return None, []
    before = prefix[: match.start()].rstrip()
    if re.search(r"\bdef\s*$", before):
        # `def self.foo` 里的 self 不是接收者
        return None, []
    parts = [part for part in receiver.split("::") if part]
    if parts and all(part[:1].isupper() for part in parts):
        return "constant", parts
    return "other", []


def _disambiguate_methods(view, point, symbol, locations):
    """方法定义：优先同一个类的，其次这个类 include / 继承进来的。

    `Client::ContactsController` 里的 `cancan_handle` 只会指向自己这个类、
    `TaskListHelper` 之类 include 进来的模块，以及 `BaseResourceController` 里的定义；
    别的控制器里同名的方法不再列出。

    `TaskListHelper.get_all_serires` 这种显式接收者的，直接按接收者的命名空间筛；
    `some_obj.foo` 不知道对象类型，保持全部候选（让用户自己选）。
    """
    kind, receiver = _receiver_at_point(view, point, symbol)
    if kind == "constant":
        matched = [
            location
            for location in locations[:20]
            if _namespace_matches(
                _namespace_chain(
                    getattr(location, "path", "") or "",
                    getattr(location, "row", 0) or 0,
                ),
                receiver,
            )
        ]
        if matched and len(matched) != len(locations):
            _log(
                "receiver %s.%s: %d -> %d"
                % ("::".join(receiver), symbol, len(locations), len(matched))
            )
        return matched or locations
    if kind == "other":
        # `obj.foo` 的接收者类型静态看不出来，别按当前类瞎筛
        return locations

    file_path = view.file_name()
    if not file_path:
        return locations
    try:
        row = view.rowcol(point)[0] + 1
    except Exception:
        return locations

    chain, includes, bases = _enclosing_scope(file_path, row, view.window())
    if not chain:
        return locations

    # include 进来的模块、父类的父类都算（Rails 里一长串继承）
    allowed = [chain] + includes + bases
    matched = []
    for location in locations[:20]:
        candidate = _namespace_chain(
            getattr(location, "path", "") or "",
            getattr(location, "row", 0) or 0,
        )
        if any(_namespace_matches(candidate, names) for names in allowed):
            matched.append(location)

    if matched and len(matched) != len(locations):
        _log(
            "scope %s: %d -> %d"
            % ("::".join(chain + [symbol]), len(locations), len(matched))
        )
    return matched or locations


def _qualified_name(path, row, symbol):
    """某个定义位置的完整名字。

    * `class User::Role` / `module A` + `class B`：链尾就是符号本身时，
      完整名就是这条链（`User::Role`）；
    * 常量写在模块里（`module A` 里 `ENTITY = ...`）：链 + 符号
      （`A::ENTITY`）；
    * 顶层定义：只有符号名。
    """
    chain = _namespace_chain(path, row)
    if not chain:
        return [symbol]
    if chain[-1] == symbol:
        return chain
    return chain + [symbol]


def _disambiguate_definitions(view, point, symbol, locations):
    """按命名空间筛选定义：`User::Role` / `CustomElementHelper::ENTITY` 别串台。"""
    route_target = _route_controller_at_point(view, point, symbol)
    if route_target:
        controller, app_root = route_target
        expected = os.path.normcase(
            os.path.join(
                app_root,
                "app",
                "controllers",
                controller.replace("/", os.sep) + "_controller.rb",
            )
        )
        matched = [
            location
            for location in locations
            if os.path.normcase(getattr(location, "path", "") or "") == expected
        ]
        if len(matched) != len(locations):
            _log(
                "route %s#%s: %d -> %d"
                % (controller, symbol, len(locations), len(matched))
            )
        # 已经知道是哪个 controller 了，就别退回同名方法
        return matched

    if len(locations) < 2:
        return locations

    qualifiers = _qualifiers_at_point(view, point, symbol)
    if qualifiers:
        targets = [qualifiers + [symbol]]
    elif symbol[:1].isupper():
        # 光写 `ENTITY`：先按当前文件所处的 module/class 链猜，
        # 从最具体的（最长的）开始，逐级放宽到顶层。
        chain = _namespace_at_point(view, point, symbol)
        if not chain:
            return locations
        targets = [chain[:depth] + [symbol] for depth in range(len(chain), -1, -1)]
    else:
        # 方法定义：按当前类 + include 进来的模块筛选
        return _disambiguate_methods(view, point, symbol, locations)

    for target in targets:
        matched = [
            location
            for location in locations[:20]
            if _qualified_name(location.path, location.row, symbol)[
                -len(target) :
            ]
            == target
        ]
        if not matched:
            continue
        if len(matched) != len(locations):
            _log(
                "namespace %s: %d -> %d"
                % ("::".join(target), len(locations), len(matched))
            )
        return matched

    if not qualifiers:
        # 没有命名空间写法可依据，别乱过滤
        return locations

    # 定义文件没写命名空间（`module User` + `class Role` 分行的老写法）时按路径兜底
    expected = qualifiers + [symbol]
    lowered = [name.lower() for name in qualifiers]
    by_path = []
    for location in locations:
        folders = [
            part.lower()
            for part in os.path.normpath(location.path).split(os.sep)[:-1]
        ]
        if all(name in folders for name in lowered):
            by_path.append(location)
    if by_path and len(by_path) != len(locations):
        _log(
            "namespace(path) %s: %d -> %d"
            % ("::".join(expected), len(locations), len(by_path))
        )
    return by_path or locations


def _namespace_at_point(view, point, symbol):
    """光写常量名时，用当前文件所在作用域作为命名空间。"""
    qualifiers = _qualifiers_at_point(view, point, symbol)
    if qualifiers:
        return qualifiers
    if not symbol[:1].isupper():
        return []
    try:
        file_path = view.file_name()
        row = view.rowcol(point)[0] + 1
    except Exception:
        return []
    if not file_path:
        return []
    return _namespace_chain(file_path, row)


def _read_source_line(path, row):
    lines = _source_lines(path)
    if 1 <= row <= len(lines):
        return lines[row - 1]
    return None


def _nearest_symbol_start(line, symbol, col):
    """行内最靠近 col 的那个符号出现位置（col 可能是 0/1 基）。"""
    best = None
    best_distance = None
    for match in re.finditer(r"(?<!\w)%s(?!\w)" % re.escape(symbol), line):
        distance = min(abs(match.start() - col), abs(match.start() - (col - 1)))
        if best_distance is None or distance < best_distance:
            best = match.start()
            best_distance = distance
    return best


def _reference_qualifiers(path, row, col, symbol):
    """引用处写了 `A::B::` 前缀吗？返回 ["A", "B"]；读不到行时返回 None。"""
    line = _read_source_line(path, row)
    if line is None:
        return None
    best = _nearest_symbol_start(line, symbol, col)
    if best is None:
        return None
    prefix = line[:best]
    match = re.search(r"((?:[A-Za-z_]\w*::)+)$", prefix)
    if not match:
        return []
    return [part for part in match.group(1).split("::") if part]


def _filter_references_for_namespace(locations, symbol, namespace):
    """常量的引用也要分命名空间。

    `Task::SuggestedActionsHelper::ENTITY` 的引用只包括：
    * 显式写了 `Task::SuggestedActionsHelper::ENTITY` / `SuggestedActionsHelper::ENTITY` 的；
    * 写在 `module Task; module SuggestedActionsHelper` 里面的裸 `ENTITY`。
    `CustomElementHelper::ENTITY` 这类别的命名空间的引用会被丢掉。
    """
    if not namespace or not symbol[:1].isupper() or not locations:
        return locations

    kept = []
    for location in locations:
        path = getattr(location, "path", None)
        if not path:
            kept.append(location)
            continue
        row = getattr(location, "row", 0) or 0
        col = getattr(location, "col", 0) or 0
        qualifiers = _reference_qualifiers(path, row, col, symbol)
        if qualifiers is None:
            kept.append(location)  # 读不到源码就不猜
            continue
        if qualifiers:
            if namespace[-len(qualifiers) :] == qualifiers:
                kept.append(location)
            continue
        chain = _namespace_chain(path, row)
        if chain[-len(namespace) :] == namespace:
            kept.append(location)

    if len(kept) != len(locations):
        _log(
            "namespace refs %s: %d -> %d"
            % ("::".join(namespace + [symbol]), len(locations), len(kept))
        )
    return kept


def _filter_method_references(
    locations, symbol, namespace, includes, bases, window=None
):
    """方法的引用：按类作用域筛，`obj.method` 这种显式接收者保留。

    同一个 `rebuild_sensitive_info` 在每个 controller 里都有一份，裸写/符号写法
    只能算本类的。判断“这个引用点能不能看到那个定义”是**有方向**的：

    * 引用点本身就在定义所在的类 / 模块里；
    * 引用点所在的类 `include` / 继承了定义所在的类或模块
      （`def` 在 `Helper::ContactInfoHelper`，调用写在 `Client::ContactsController` 里）；
    * 引用点写在定义所在的类 `include` 进来的模块里。

    注意不能拿“两边都 include 了同一个模块”（比如都 `include AuditLifecycle`）
    当依据——那会把所有 controller 的同名方法串起来。
    """
    kept = []
    for location in locations:
        path = getattr(location, "path", None)
        if not path:
            kept.append(location)
            continue
        row = getattr(location, "row", 0) or 0
        col = getattr(location, "col", 0) or 0
        line = _read_source_line(path, row)
        if line is None:
            kept.append(location)
            continue
        start = _nearest_symbol_start(line, symbol, col)
        if start is None:
            kept.append(location)
            continue
        prefix = line[:start].rstrip()
        if prefix.endswith("."):
            # `self.rebuild_sensitive_info` 还是本类；`obj.foo` 看不出接收者类型
            if not re.search(r"(^|[^\w.])self\s*\.\s*$", prefix):
                kept.append(location)
                continue

        chain, cand_includes, cand_bases = _enclosing_scope(path, row, window)

        if _namespace_matches(chain, namespace):
            kept.append(location)
            continue

        # 引用所在的类 include / 继承了定义所在的类或模块
        if any(
            _namespace_matches(entry, namespace)
            for entry in list(cand_includes) + list(cand_bases)
        ):
            kept.append(location)
            continue

        # 引用写在定义所在的类 include / 继承来的模块、父类里
        if any(
            _namespace_matches(chain, entry)
            for entry in list(includes) + list(bases)
        ):
            kept.append(location)

    if len(kept) != len(locations):
        _log(
            "scope refs %s: %d -> %d"
            % ("::".join(namespace + [symbol]), len(locations), len(kept))
        )
    return kept


def _filter_references_for_scope(
    locations, symbol, namespace, includes=(), bases=(), window=None
):
    """引用的命名空间/作用域过滤（常量看命名空间，方法看类 + include）。"""
    if not namespace or not locations:
        return locations
    if symbol[:1].isupper():
        return _filter_references_for_namespace(locations, symbol, namespace)
    return _filter_method_references(
        locations, symbol, namespace, includes, bases, window
    )


def _definition_scope(view, point, symbol, locations):
    """鼠标正指着的那个定义所在的命名空间（方法再带上 include / 父类）。"""
    for location in locations:
        if not _point_hits_location(view, location, point, symbol):
            continue
        if symbol[:1].isupper():
            namespace = _qualified_name(location.path, location.row, symbol)[:-1]
            return namespace, [], []
        return _enclosing_scope(location.path, location.row, view.window())
    return [], [], []


def _reference_scope(view, window, point, symbol):
    """查引用时用哪个作用域（先用定义位置，找不到再按当前作用域猜）。"""
    if not symbol:
        return [], [], []
    qualifiers = _qualifiers_at_point(view, point, symbol)
    if qualifiers:
        return qualifiers, [], []
    definitions = _filter_locations(
        window, _lookup_definition(window, symbol), "scope-ref-target"
    )
    definitions = _disambiguate_definitions(view, point, symbol, definitions)
    if len(definitions) == 1:
        location = definitions[0]
        if symbol[:1].isupper():
            return _qualified_name(location.path, location.row, symbol)[:-1], [], []
        return _enclosing_scope(location.path, location.row, window)
    if symbol[:1].isupper():
        return _namespace_at_point(view, point, symbol), [], []
    return [], [], []


# ---- Rails 路由反查：controller action -> config/routes.rb 里对应的行 ---------

_route_cache = {}

_ROUTE_VERBS = ("index", "create", "new", "edit", "show", "update", "destroy")
_SINGULAR_ACTIONS = ("new", "create", "edit", "update", "show", "destroy")


def _route_action_filter(options, key):
    """从 `only: [:index, :show]` / `except: %i[new edit]` 取出 action 名。"""
    match = re.search(
        r"\b%s:\s*(%%[iI]\[[^\]]*\]|\[[^\]]*\]|:[A-Za-z_]\w*)" % key, options
    )
    if not match:
        return None
    raw = match.group(1)
    if raw.startswith(":"):
        return {raw[1:]}
    inner = raw.split("[", 1)[1].rsplit("]", 1)[0]
    return set(re.findall(r"[A-Za-z_]\w*", inner))


def _pluralize_resource(name):
    """只处理 `resource :integration` 这种单数写法，够用即可。"""
    if name.endswith("s"):
        return name
    if len(name) > 1 and name.endswith("y") and name[-2] not in "aeiou":
        return name[:-1] + "ies"
    return name + "s"


def _resolve_route_controller(module_parts, raw):
    """`namespace :client` 里的 `"clients#x"` 实际是 `client/clients`。"""
    if not module_parts:
        return raw
    prefix = "/".join(module_parts)
    if raw == prefix or raw.startswith(prefix + "/"):
        return raw
    return prefix + "/" + raw


def _opens_route_block(stripped):
    if re.search(r"\bdo\s*(\|[^|]*\|)?\s*$", stripped):
        return True
    return bool(re.match(r"(if|unless|case|begin|while|until|for)\b", stripped))


def _route_entries(path):
    """把 routes.rb 粗解析成 [(controller_path, action, row), ...]。

    Rails 的 DSL 太灵活，这里只覆盖项目里实际用到的写法：namespace / scope /
    resources / resource / member / collection / `=> "ctrl#action"` / `to:` /
    `action:` 覆盖。按 `end` 配对而不是缩进配对（scope 里的 namespace 可能顶格写）。
    """
    key = _file_stamp(path)
    if key in _route_cache:
        return _route_cache[key]

    entries = []
    stack = []
    base = {"module": [], "resource": None}

    def push(module_parts, resource):
        stack.append({"module": list(module_parts), "resource": resource})

    if os.path.isfile(path):
        for row, raw in enumerate(_source_lines(path), 1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue

            if re.match(r"end\b", stripped):
                if stack:
                    stack.pop()
                continue

            context = stack[-1] if stack else base
            module_parts = context["module"]
            resource = context["resource"]

            match = re.match(r"namespace\s+[:\"']([\w/]+)", stripped)
            if match:
                push(module_parts + [match.group(1)], None)
                continue

            match = re.match(r"resources\s+[:\"']([\w/]+)", stripped)
            if match:
                name = match.group(1)
                custom = re.search(r"\bcontroller:\s*[:\"']([\w/]+)", stripped)
                controller = "/".join(module_parts + [custom.group(1) if custom else name])
                only = _route_action_filter(stripped, "only")
                except_ = _route_action_filter(stripped, "except")
                for action in _ROUTE_VERBS:
                    if only is not None and action not in only:
                        continue
                    if except_ is not None and action in except_:
                        continue
                    entries.append((controller, action, row))
                push(module_parts, controller)
                continue

            match = re.match(r"resource\s+[:\"']([\w/]+)", stripped)
            if match:
                controller = "/".join(
                    module_parts + [_pluralize_resource(match.group(1))]
                )
                only = _route_action_filter(stripped, "only")
                except_ = _route_action_filter(stripped, "except")
                for action in _SINGULAR_ACTIONS:
                    if only is not None and action not in only:
                        continue
                    if except_ is not None and action in except_:
                        continue
                    entries.append((controller, action, row))
                push(module_parts, controller)
                continue

            match = re.match(r"(member|collection)\s+do\b", stripped)
            if match:
                push(module_parts, resource)
                continue

            match = re.search(r"""['"]([\w/]+)#([A-Za-z_]\w*)['"]""", stripped)
            if match:
                entries.append(
                    (
                        _resolve_route_controller(module_parts, match.group(1)),
                        match.group(2),
                        row,
                    )
                )
                if _opens_route_block(stripped):
                    push(module_parts, resource)
                continue

            if resource:
                match = re.match(
                    r"(?:get|post|put|patch|delete|match)\s+"
                    r"(?::([A-Za-z_]\w*)|[\"']([A-Za-z_]\w*)[\"'])",
                    stripped,
                )
                if match:
                    action = match.group(1) or match.group(2)
                    override = re.search(
                        r"\baction:\s*[\"']([A-Za-z_]\w*)[\"']", stripped
                    )
                    if override:
                        action = override.group(1)
                    entries.append((resource, action, row))
                    if _opens_route_block(stripped):
                        push(module_parts, resource)
                    continue

            if _opens_route_block(stripped):
                push(module_parts, resource)

    if len(_route_cache) > 24:
        _route_cache.clear()
    _route_cache[key] = entries
    return entries


def _controller_path(file_path):
    """`.../app/controllers/client/clients_controller.rb` -> `client/clients`。"""
    if not file_path:
        return ""
    norm = file_path.replace("\\", "/")
    marker = "/app/controllers/"
    index = norm.lower().rfind(marker.lower())
    if index < 0:
        return ""
    rel = norm[index + len(marker):]
    if rel.endswith("_controller.rb"):
        rel = rel[: -len("_controller.rb")]
    else:
        return ""
    if not rel or rel.startswith("concerns/"):
        return ""
    return rel


def _defines_method_at(view, point, symbol):
    """点击/悬停的是不是这一行 `def symbol`（而不是某个调用）。"""
    try:
        line = view.substr(view.line(point))
    except Exception:
        return False
    match = re.match(r"\s*def\s+(?:self\.)?([A-Za-z_]\w*[?!=]?)", line)
    return bool(match) and match.group(1) == symbol


def _rails_app_root(file_path):
    """`.../CRM_NEW/app/controllers/...` -> `.../CRM_NEW`。"""
    if not file_path:
        return ""
    norm = file_path.replace("\\", "/")
    marker = norm.lower().rfind("/app/controllers/")
    if marker < 0:
        return ""
    return norm[:marker].replace("/", os.sep)


def _route_locations(view, point, symbol):
    """当前 controller action 在 config/routes.rb 里对应的行（只限当前隔离目录）。"""
    if not symbol or symbol[:1].isupper():
        return []
    file_path = view.file_name()
    controller = _controller_path(file_path)
    if not controller or not _defines_method_at(view, point, symbol):
        return []

    window = view.window()
    if window is None:
        return []
    try:
        roots = _roots(_config(window), window)
    except Exception:
        roots = []
    # 只有配了隔离目录才接管；Rails 根目录从控制器自身路径推出来，
    # 这样 roots 只配到 `Branch*` 也能找到 `CRM_NEW/config/routes.rb`。
    if not _current_root(file_path, roots):
        return []

    app_root = _rails_app_root(file_path)
    if not app_root:
        return []
    routes_path = os.path.join(app_root, "config", "routes.rb")
    if not os.path.isfile(routes_path):
        return []

    hits = []
    for ctrl, action, row in _route_entries(routes_path):
        if ctrl == controller and action == symbol:
            hits.append(_HitLocation(routes_path, row, 0, "Ruby"))
    if hits:
        _log("routes(%s#%s): %d" % (controller, symbol, len(hits)))
    return hits


def _routes_app_root(file_path):
    """`.../CRM_NEW/config/routes.rb` -> `.../CRM_NEW`。"""
    if not file_path:
        return ""
    norm = file_path.replace("\\", "/")
    marker = "/config/routes.rb"
    if not norm.lower().endswith(marker):
        return ""
    return norm[: -len(marker)].replace("/", os.sep)


def _route_controller_at_point(view, point, symbol):
    """在 routes.rb 里点一个 action 时，返回它对应的 (controller_path, app_root)。

    只看当前这一行：`namespace :client` 里 `"clients#card_list"` 实际是
    `client/clients#card_list`，只应该跳到 `app/controllers/client/clients_controller.rb`。
    """
    if not symbol or not symbol[:1].islower():
        return None
    file_path = view.file_name()
    app_root = _routes_app_root(file_path)
    if not app_root:
        return None
    try:
        row = view.rowcol(point)[0] + 1
    except Exception:
        return None

    controllers = set()
    for controller, action, entry_row in _route_entries(file_path):
        if entry_row == row and action == symbol:
            controllers.add(controller)
    if len(controllers) == 1:
        return controllers.pop(), app_root
    return None


def _merge_locations(locations, extra):
    """合并两组位置，按 文件+行+列 去重，保持原顺序。"""
    seen = set()
    merged = []
    for location in list(locations or []) + list(extra or []):
        key = (
            os.path.normcase(getattr(location, "path", "") or ""),
            getattr(location, "row", 0) or 0,
            getattr(location, "col", 0) or 0,
        )
        if key in seen:
            continue
        seen.add(key)
        merged.append(location)
    return merged


def _hover_scope_allowed(view, point):
    def score(scopes):
        return view.score_selector(point, scopes)

    if score("text.html") and not score("text.html source"):
        return bool(
            score("meta.attribute-with-value.class")
            or score("meta.attribute-with-value.id")
        )
    if not score("source"):
        return False
    if score("comment"):
        return False
    if score("string") and not score("string source"):
        return False
    return True


def _hover_setting_targets(config, window):
    """窗口里每个 view 该不该接管悬停 / Ctrl+左键。"""
    roots = _roots(config, window)
    hover = bool(
        config["enabled"]
        and config.get("hover_definitions", True)
        and roots
        and not _symbol_patched
    )
    ctrl_click = bool(
        config["enabled"] and config.get("ctrl_click", True) and roots
    )
    return hover, ctrl_click


def _apply_view_flags(view, hover, ctrl_click):
    """按算好的开关写 view 设置（view 设置是每个文件独立的）。"""
    settings = view.settings()
    if hover:
        if settings.get("show_definitions") is not False:
            settings.set("show_definitions", False)
    elif settings.get("show_definitions") is False:
        settings.erase("show_definitions")

    # Ctrl+左键的 mousemap 用这个 context 判断是否该由本插件接管；
    # 没配 roots 时它是 false，Ctrl+左键仍然是原生“加光标”。
    if ctrl_click:
        if settings.get("lsp_dir_isolate_active") is not True:
            settings.set("lsp_dir_isolate_active", True)
    elif settings.get("lsp_dir_isolate_active") is True:
        settings.erase("lsp_dir_isolate_active")


def _apply_hover_setting(view):
    """给这一个 view 设置悬停/Ctrl+左键的开关。"""
    try:
        window = view.window()
        if window is None:
            return
        _apply_view_flags(
            view, *_hover_setting_targets(_config(window), window)
        )
    except Exception:
        pass


def _apply_window_settings(window, view=None):
    """把开关刷到窗口里所有 view。

    会话恢复时 view 可能在本插件加载前就已经 load 完，`on_load` 不会再触发；
    只给“当前激活的 view”设置会让别的 tab 上的 Ctrl+左键失效（不跳转、也没列表）。
    """
    try:
        targets = _hover_setting_targets(_config(window), window)
    except Exception:
        return

    if view is not None:
        try:
            _apply_view_flags(view, *targets)
        except Exception:
            pass

    try:
        views = window.views()
    except Exception:
        return
    for each in views:
        try:
            _apply_view_flags(each, *targets)
        except Exception:
            pass


def _apply_all_window_settings():
    for window in sublime.windows():
        _apply_window_settings(window)



class LspDirIsolateListener(sublime_plugin.EventListener):

    def on_window_command(self, window, command_name, args):
        """内置的这几个跳转命令拦不到 Python，只能用这个钩子改道到本插件的实现。"""
        if command_name == "goto_definition":
            target = "dir_isolate_goto_definition"
        elif command_name == "goto_reference":
            target = "dir_isolate_goto_reference"
        elif command_name == "goto_symbol_in_project":
            target = "dir_isolate_goto_symbol_in_project"
        else:
            return None

        try:
            config = _config(window)
            if not config["enabled"] or not _roots(config, window):
                return None
        except Exception:
            return None

        return (target, args or {})

    def on_activated(self, view):
        _remember(view)
        _apply_window_settings(view.window(), view)

    def on_load(self, view):
        _remember(view)
        _apply_window_settings(view.window(), view)

    def on_hover(self, view, point, hover_zone):
        try:
            if _symbol_patched:
                # 原生悬停已经接管（lookup_symbol / lookup_references 已过滤）
                return
            if hover_zone != sublime.HOVER_TEXT:
                return
            if view.is_auto_complete_visible():
                return

            window = view.window()
            if window is None:
                return

            config = _config(window)
            if not (config["enabled"] and config.get("hover_definitions", True)):
                return
            if not _roots(config, window):
                return

            _apply_hover_setting(view)
            if not _hover_scope_allowed(view, point):
                return

            symbol = view.substr(
                view.expand_by_class(
                    point,
                    sublime.CLASS_WORD_START | sublime.CLASS_WORD_END,
                    "[]{}()<>:.",
                )
            )
            locations = _lookup_definition(window, symbol)
            if not locations:
                symbol = view.substr(view.word(point))
                locations = _lookup_definition(window, symbol)
            if not symbol.strip():
                return

            locations = _filter_locations(window, locations, "hover:definition")
            locations = _disambiguate_definitions(view, point, symbol, locations)

            # 只有悬停在“定义”上才列引用；悬停在调用处时和原生一样只看定义
            on_definition = _point_in_locations(view, point, symbol, locations)
            namespace, includes, bases = [], [], []
            if on_definition:
                # 常量和方法的引用都要按定义所在的命名空间/类筛
                namespace, includes, bases = _definition_scope(
                    view, point, symbol, locations
                )
                references = _filter_locations(
                    window, _lookup_references(window, symbol), "hover:reference"
                )
                references = _filter_references_for_scope(
                    references, symbol, namespace, includes, bases, window
                )
                references = _without_current_point(view, point, symbol, references)

                # ST 的引用索引覆盖不全，索引里没有时退而扫描已打开的文件
                if not references:
                    references = _filter_locations(
                        window,
                        _references_in_open_files(view, point, symbol),
                        "hover:open-file-reference",
                    )
                    references = _filter_references_for_scope(
                        references, symbol, namespace, includes, bases, window
                    )
                # controller action 顺带列出 routes.rb 里对应的行
                references = _merge_locations(
                    references, _route_locations(view, point, symbol)
                )
            else:
                references = []

            # 定义处不显示“自己”这一条
            locations = _without_current_point(view, point, symbol, locations)

            _log("hover(%s): %d def, %d ref" % (symbol, len(locations), len(references)))

            if not locations and not references:
                if on_definition:
                    # 定义处暂时没有引用：先给个占位弹窗，扫描完再替换
                    _hover_sessions[view.id()] = (point, symbol, "scanning")
                    view.show_popup(
                        _scanning_html(symbol),
                        flags=sublime.HIDE_ON_MOUSE_MOVE_AWAY,
                        location=point,
                        max_width=1024,
                    )
                    _start_reference_scan(window, view, symbol, point)
                else:
                    _clear_hover_session(view)
                return

            _hover_sessions[view.id()] = (point, symbol, "shown")
            view.show_popup(
                _definitions_html(symbol, locations, references, add_jump_point=point),
                flags=sublime.HIDE_ON_MOUSE_MOVE_AWAY,
                location=point,
                max_width=1024,
            )

            # 索引里的引用太少时，后台扫一遍当前 root，扫到就更新弹窗
            if on_definition and len(references) < 5:
                _start_reference_scan(window, view, symbol, point)
        except Exception:
            _log("hover error:\n" + traceback.format_exc())

    def on_activated_async(self, view):
        _remember(view)
        _apply_window_settings(view.window(), view)
        # 插件（或内置 symbol.py）重载后，模块/类对象会换新，需要重新挂载。
        _install_symbol_patch()
        if not _lsp_patch_installed:
            _install_lsp()


def _remember(view):
    try:
        name = view.file_name()
        if not name:
            return
        window = view.window()
        if window is not None:
            _last_file_by_window[window.id()] = name
    except Exception:
        pass


class DirIsolateSelfTestCommand(sublime_plugin.WindowCommand):
    """不弹任何 UI，只在日志里对比过滤前后的索引结果条数。"""

    def name(self):
        return "dir_isolate_selftest"

    def run(self, symbol="is_sensitive_info"):
        window = self.window
        config = _config(window)
        roots = _roots(config, window)

        try:
            raw = window.symbol_locations(
                symbol, sublime.SYMBOL_SOURCE_ANY, sublime.SYMBOL_TYPE_DEFINITION
            )
        except Exception:
            _log("selftest: symbol_locations failed:\n" + traceback.format_exc())
            return

        _log("selftest %r: index returned %d location(s)" % (symbol, len(raw)))
        for location in raw[:12]:
            _log("  index: %s" % getattr(location, "path", "?"))

        for root in roots:
            siblings = _sibling_roots(roots, root)
            if config["strict"]:
                kept = [l for l in raw if _is_under(getattr(l, "path", ""), root)]
            else:
                kept = [
                    l
                    for l in raw
                    if _is_under(getattr(l, "path", ""), root)
                    or not any(
                        _is_under(getattr(l, "path", ""), s) for s in siblings
                    )
                ]
            _log(
                "  if file is in %s -> %d kept, excluded=%s"
                % (root, len(kept), ";".join(siblings) or "-")
            )


class LspDirIsolateInfoCommand(sublime_plugin.TextCommand):

    def run(self, edit):
        window = self.view.window()
        if window is None:
            return
        config = _config(window)
        roots = _roots(config, window)
        file_path = self.view.file_name()
        current = _current_root(file_path, roots) if file_path else None
        siblings = _sibling_roots(roots, current) if current else []

        lines = [
            "file        : {}".format(file_path or "-"),
            "enabled     : {}".format(config["enabled"]),
            "strict      : {}".format(config["strict"]),
            "redirect    : {}".format(
                "on" if _probe_called else ("off" if _probe_done else "pending")
            ),
            "builtin hook: {}".format("on (lookup_symbol)" if _symbol_patched else "off"),
            "lsp hook    : {}".format("on" if _lsp_patch_installed else "off (no LSP)"),
            "hover       : {}".format(
                "on"
                if config.get("hover_definitions") and self.view.settings().get("show_definitions") is False
                else "off (native or disabled)"
            ),
            "current root: {}".format(current or "（未识别，跳转不过滤）"),
            "excluded dir: {} ({} 个)".format(
                _short_dir_list(siblings), len(siblings)
            ),
            "",
            "all roots ({}):".format(len(roots)),
        ]
        lines.extend("  " + root for root in roots)
        if not roots:
            lines.append(
                "  （未配置 roots，插件当前不生效；在 LspDirIsolate 设置里填 roots 后才会过滤）"
            )

        text = "\n".join(lines)
        print("[{}]\n{}".format(PACKAGE_NAME, text))
        _log("info:\n" + text)
        panel = window.create_output_panel("lsp_dir_isolate")
        panel.run_command("append", {"characters": text + "\n"})
        window.run_command("show_panel", {"panel": "output.lsp_dir_isolate"})
        sublime.status_message(
            "{}: {}".format(PACKAGE_NAME, current or "no isolation root")
        )


class LspDirIsolateToggleCommand(sublime_plugin.ApplicationCommand):

    def run(self):
        settings = sublime.load_settings(SETTINGS_FILE)
        enabled = not settings.get("enabled", True)
        settings.set("enabled", enabled)
        sublime.save_settings(SETTINGS_FILE)
        _log("toggled enabled=%s" % enabled)
        sublime.status_message(
            "{}: {}".format(PACKAGE_NAME, "on" if enabled else "off")
        )



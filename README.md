# LspDirIsolate（目录隔离）

只保留“当前文件所在目录”的跳转结果。

典型场景：`Branch1/`、`Branch2/`、`Branch3/` 三份同样的代码同时开在一个 Sublime 窗口里，
符号索引会把三份都收进来，于是 `Definitions of xxx`（F12）会列出三条一模一样的路径。
配置好隔离目录后，文件在 `Branch1` 里就只显示 `Branch1` 的定义，另外两个分支的结果被丢掉。
分支下面的每个项目也能各自隔离（`Branch1/CRM_NEW`、`Branch2/CRM_NEW`、`Branch1/Home`
互不影响），只要把 `roots` 写成 `Branch*` + `Branch*/*`，见 [配置](#配置)。

**只有配置了 `roots` 才会生效；不配置时插件完全不介入。**

## 功能一览

| 功能 | 说明 |
|---|---|
| 隔离目录过滤 | 只保留当前 `roots` 目录里的结果。`roots` 支持 glob（`Branch*` + `Branch*/*`），可以隔离到“分支下的某个项目”，`Branch1/CRM_NEW` 与 `Branch2/CRM_NEW` 互不影响 |
| 原生跳转改道 | `F12`、`Ctrl+F12`、`Shift+F12`、`Ctrl+Shift+R` 全部转到本插件实现，结果先按目录过滤再展示；单结果直跳，多结果 quick panel |
| 悬停接管 | 关掉原生 `show_definitions`，由 `on_hover` 自己画弹窗，过滤规则和跳转完全一致 |
| `Ctrl+左键` 双向 | 在调用处 → 跳定义；在定义自身上 → 列出引用（`References to ...`，不含自己）；多个结果弹 quick panel。未配置 `roots` 时保留原生“加光标” |
| 引用兜底扫描 | ST 引用索引查不到时，先搜已打开文件，再后台扫描当前 root（整词匹配，跳过 `.git` / `node_modules` / `vendor` / `build` 等），扫完回填弹窗；5 分钟缓存 |
| 命名空间消歧 | `User::Role`、`CustomElementHelper::ENTITY` 按完整限定名匹配，同名不同命名空间双向都不串台；定义文件没写 `module` 时按目录兜底 |
| 方法作用域 | 方法按“当前类/模块 + `include` / `extend` / `prepend` + 父类”判断，间接 include、父类的父类最多向上展开 5 层，别的类的同名方法不会算进来 |
| 引用方向过滤 | 只有当引用点在定义类内、引用所在类 include/继承了定义类、或引用写在定义类 include 的模块里时才算引用；两边 include 同一个模块不算 |
| controller → route | 在 controller 的 `def action` 上 `Ctrl+左键` 或悬停，除引用外还列出 `config/routes.rb` 里映射到 `controller#action` 的行；支持 `resources` / `resource` / `namespace` / `member` / `collection` / `only:` / `except:` / `action:` 覆盖 / 嵌套 resources |
| route → controller | 在 `routes.rb` 点 `"clients#card_list"` 里的 action 时，先按当前 `namespace` 算出真实 controller，只跳对应文件，不再弹别的 controller 里的同名方法（CSS 同名符号也会排除） |
| 增量缓存 | 作用域解析、路由表都按 `(路径, mtime, size)` 缓存，外部改文件（切分支、格式化）后自动失效 |
| 可配置 | `reference_scan`、`hover_definitions`、`ctrl_click`、`strict`、`fallback_when_empty` 等都能单独关掉 |

## 做法

Sublime Text 4 的 `goto_definition` / `goto_reference` 是**原生实现**（C++，不在
`Default/symbol.py` 里，所以 Python 无法直接覆盖命令）。本插件用
`EventListener.on_window_command()` 在执行前把这两个命令**改道**到自己的实现：

```python
def on_window_command(self, window, command_name, args):
    if command_name == "goto_definition":
        return ("dir_isolate_goto_definition", args)
```

改道后的实现调用同一个索引 API（`window.symbol_locations(...)`），按当前文件所在的
隔离目录过滤 `SymbolLocation.path`，然后再跳转 / 弹面板。

覆盖范围：

| 入口 | 是否过滤 |
|---|---|
| `F12` / 菜单 / 右键 `Goto Definition` | ✅ 改道到自己的实现 |
| `Shift+F12` `Goto Reference` | ✅ 改道到自己的实现 |
| `Ctrl+F12`（side-by-side 定义） | ✅（按普通跳转处理） |
| `Ctrl+左键` | ✅ 在调用处跳定义；在定义自身上列引用（`References to ...`，不含自己）；controller action 还会附上 `config/routes.rb` 里对应的路由行；多个结果显示 quick panel。未配置 roots 时保持原生“加光标” |
| 悬停 Definitions 弹窗 | ✅ 关掉原生实现，由插件的 `on_hover` 按同样规则过滤；controller action 的定义上会多出路由行 |
| `Ctrl+Shift+R` Goto Symbol in Project | ✅ 改道到自己的实现（输入符号名 → 过滤后的结果列表） |
| 补全 / 诊断 / 重命名 / 格式化 | 不涉及 |

> 这几个命令在 build 4200 里都是 `sublime_text.exe` 里的原生实现，改不了它的源码，
> 所以采用两种等价做法：
> 1. `on_window_command` 把命令改道到本插件的 Python 实现；
> 2. 把视图的 `show_definitions` 设为 `false` 关掉原生悬停，再由 `on_hover` 显示过滤后的弹窗。

过滤发生在结果拿到之后、展示之前，因此单结果直跳、多结果 quick panel 都生效。

### 悬停弹窗里的引用（ST 索引查不到时）

Sublime 的引用索引只覆盖部分语法作用域（`Indexed Reference List.tmPreferences`）。
Ruby 的方法调用基本不会被索引，所以原生悬停很多时候只有 `Definition of ...`、
没有 `References of ...`。本插件的处理顺序是：

1. 悬停在**定义**上时才算引用；悬停在调用处只显示定义（和原生行为一致）；
   定义处不显示“自己”这一条，引用还没算出来时先显示 `scanning…` 占位；
2. 先用 `window.symbol_locations(..., SYMBOL_TYPE_REFERENCE)` 拿索引里的引用；
3. 再加已打开文件里的匹配；
4. 还不够 5 条时，后台扫描当前 root 里的源码文件（跳过 `.git` / `node_modules` /
   `build` / `vendor` 等），扫到后把弹窗内容更新一次。

扫描是异步的，不阻塞界面；结果按 `(root, 符号)` 缓存 5 分钟。可以用
`reference_scan` / `reference_scan_limit` / `reference_scan_extensions` 调整，
或在 `.sublime-project` 里关掉。

### controller action → `config/routes.rb`

在 `app/controllers/**/*_controller.rb` 里的 `def action` 上 `Ctrl+左键`（或悬停），
除了引用，还会把同一个 Rails 应用 `config/routes.rb` 里映射到
`controller#action` 的行一起列出来：

- 显式写法：`get/post/put/patch/delete/match "path" => "ctrl#action"`、`to: "ctrl#action"`；
- `resources :clients`：`index/create/new/edit/show/update/destroy`，支持 `only:` / `except:`；
- `resource :integration`：单数资源，controller 名按复数处理；
- `namespace :client` 会拼到 controller 前面（`client/clients`），`scope` 只影响路径；
- `member do` / `collection do` 里的自定义 action、`on: :member/:collection`、
  `action: "xxx"` 覆盖都支持；嵌套 `resources` 按 Rails 规则用子资源自己的 controller。

路由行排在引用后面：只有一条就直接跳过去；标题会变成
`References / Routes for xxx`。`routes.rb` 从 controller 自身的
`.../app/controllers/...` 往上推，所以 `roots` 只配到 `Branch*` 也能找到
`CRM_NEW/config/routes.rb`；没配 `roots` 时这个功能不启用。

不覆盖：`mount`、`concerns` / `draw :xxx` 拆出去的路由、`scope module:`、
引擎内部的 `config/routes.rb`、运行时拼出来的路由。

反过来，在 `routes.rb` 里点 `"clients#card_list"` 的 action 时，也会按当前
`namespace :client` 先算出 `client/clients`，只跳到
`app/controllers/client/clients_controller.rb`，不会再弹出
`contact/contacts_controller.rb` 里同名的方法（CSS 之类的同名符号也会被排除）。

### 命名空间消歧（`User::Role` / `CustomElementHelper::ENTITY` ≠ 所有同名符号）

ST 的符号索引只记名字，`window.symbol_locations("Role")` 会把 `Role`、`Firm::Role`、
`User::Role`、`Role::Role` 全都返回，常量也一样（`CustomElementHelper::ENTITY` 和
`SuggestedActionsHelper::ENTITY` 都叫 `ENTITY`）。插件在目录过滤后还会做一次限定名匹配：

1. 从光标左边取出 `A::B::` 前缀（`User::Role` → `["User"]`）；
2. 对每个候选定义读它所在文件的 `class` / `module` 链
   （支持 `class User::Role` 和 `module User` + `class Role` 两种写法）；
3. 算出候选的完整名：
   - 定义行本身就是 `class` / `module` → 用链尾（`User::Role`）；
   - 定义是模块里的常量（`module A` 里 `ENTITY = ...`）→ 链 + 符号（`A::ENTITY`）；
   - 顶层定义 → 只有符号名；
4. 只保留完整名以光标处的名字结尾的定义；定义文件没写命名空间时按路径兜底
   （`models/user/role.rb` 的 `user/` 目录段）；
5. 引用也是同样口径：扫描/索引拿到的候选会逐个看它在那行里的写法——
   * 显式写了 `A::B::ENTITY` → 必须和当前命名空间对得上，`CustomElementHelper::ENTITY`
     不会算进 `Task::SuggestedActionsHelper::ENTITY`；
   * 裸写 `ENTITY` → 只有当那一行确实位于目标 module/class 里面才算；
   * `Shift+F12` 如果按命名空间过滤后一条不剩，会退回未过滤结果，不会给个空列表。

光写 `ENTITY`（没有 `A::` 前缀）时，会先按**当前文件所处的 module/class 链**猜：
`module Task; module SuggestedActionsHelper` 里的 `ENTITY` 优先匹配
`Task::SuggestedActionsHelper::ENTITY`，匹配不到再逐级放宽，最后匹配不到就不过滤
（不会因为猜错把结果藏起来）。

### 方法（`def`）的消歧

同名方法在 Rails 项目里到处都是（每个 controller 都有 `cancan_handle`）。选中一个方法名时：

1. 光标前是 `A::B.method` / `Const.method` 这种**常量接收者** → 只保留接收者命名空间里的定义，
   `Alert::Result.get_user_top` 不会列到 `Workflow.get_user_top`；
2. 没有接收者（裸写 `foo` / `:foo` / `before_action :foo`）→ 只保留**当前类自己的定义**，
   加上这个类 `include` / `extend` / `prepend` 进来的模块、以及父类里的定义
   （`Client::ContactsController` 里的 `format_ret_data` 能跳进 `Helper::ContactInfoHelper`）；
3. `obj.foo` 这种接收者是变量、静态看不出类型的 → 保留全部候选，弹列表让你选，
   不按当前类瞎筛；
4. 一条都匹配不上时也不过滤，避免把结果藏起来。

悬停在方法定义上列引用时，判断是**有方向**的，只认同一个作用域里的引用：

* 引用点本身就在这个类/模块里；
* 引用点所在的类 `include` / 继承了定义所在的类或模块
  （`def` 在 `Helper::ContactInfoHelper`，调用写在 `Client::ContactsController` 里）；
* 引用点写在定义所在的类 `include` 进来的模块里。

**两个类都 `include AuditLifecycle` 不算“同一个方法”**——这正是以前
`Client::ContactsController#rebuild_sensitive_info` 的定义会把
`Client::ClientsController`、`Contact::ContactsController` 里的同名调用全列出来的原因。
`self.foo` 按本类算，`obj.foo`（接收者类型不明）才保留。

同样的逻辑用在悬停、`F12` 和 `Ctrl+左键` 上。`Ctrl+左键` 的 mousemap 用
`lsp_dir_isolate_active` 这个 view 设置做守卫；插件会把开关刷到窗口里**所有** tab
（会话恢复的旧 tab 不会因为没被激活过而漏掉），没配 `roots` 时所有 tab 都恢复原生行为。

## 安装位置

```
%APPDATA%\Sublime Text\Packages\LspDirIsolate\
    lsp_dir_isolate.py
    LspDirIsolate.sublime-settings
    LspDirIsolate.sublime-commands
    Default.sublime-mousemap
    Main.sublime-menu
    README.md
```

一条命令：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

然后重启 Sublime Text。

### 千万不要放 package-metadata.json

Package Control 4.x 启动时会执行 `remove_orphaned_packages()`：

```python
def is_managed(self, package_name):
    return package_file_exists(package_name, 'package-metadata.json')

orphaned = set(filter(self.manager.is_managed, found_packages - installed_packages))
if self.manager.settings.get('remove_orphaned', True):
    self.remove_packages(orphaned, package_kind='orphaned')
```

`Packages\LspDirIsolate` 不在 `installed_packages` 列表里，一旦带上
`package-metadata.json` 就会被当成“孤儿包”在下次启动时直接删掉。
所以这个包里**故意没有**这个文件。

## 配置

- 菜单：`Preferences > Package Settings > LspDirIsolate > Settings`
- 命令面板：`LspDirIsolate: Settings`

覆盖配置写到 `Packages\User\LspDirIsolate.sublime-settings`：

```jsonc
{
    "enabled": true,

    // 必须配置这个才生效
    "roots": [
        "D:/document/code/advyzon/Branch1",
        "D:/document/code/advyzon/Branch2",
        "D:/document/code/advyzon/Branch3"
    ],
    // 或者 glob：["D:/document/code/advyzon/Branch*"]
    //
    // 想让分支下面每个项目也各自独立（Branch1/CRM_NEW ≠ Branch2/CRM_NEW，
    // 也 ≠ 同分支的 Branch1/Home）就再加一层：
    //   ["D:/document/code/advyzon/Branch*", "D:/document/code/advyzon/Branch*/*"]
    // 父子目录同时命中时取最深的那个作为当前隔离区。

    // false: 只排除其它隔离目录（gem / 系统库照常可跳）
    // true : 只保留当前隔离目录里的结果
    "strict": false,

    "fallback_when_empty": false,
    "debug": false,

    // 悬停定义弹窗（关掉原生实现，由插件接管并过滤）
    "hover_definitions": true,

    // Ctrl+左键跳转定义（多个结果弹 quick panel；未配置 roots 时不动这个键）
    "ctrl_click": true,

    // ST 索引里没有引用时，后台扫描当前 root 补全引用列表
    "reference_scan": true,
    "reference_scan_limit": 400,
    "reference_scan_extensions": [],

    // 可选：启动自检用的符号名（配合 debug 使用，验证完删掉）
    "selftest_symbol": "is_sensitive_info"
}
```

也可以在 `.sublime-project` 里按项目覆盖（优先级高于全局设置）：

```jsonc
{
    "folders": [{ "path": "." }],
    "settings": {
        "lsp_dir_isolate": {
            "roots": ["D:/document/code/advyzon/Branch*"],
            "strict": false
        }
    }
}
```

> 如果以后装了 LSP 插件，本插件也会一并包装 `Session.send_request_async` /
> `Session.request`，过滤 LSP 的 definition / references / workspace symbol 结果。

## 排查

- 命令面板 → `LspDirIsolate: Show Current Isolation`：显示当前文件、识别到的 root、
  被排除的目录、全部 roots，以及 `redirect: on/off`。
- 日志文件：`Packages\User\LspDirIsolate.log`（`debug: true` 时记录每次过滤）

正常日志长这样：

```
plugin_loaded (ST 4200)
probe: redirect ACTIVE
goto_definition(is_sensitive_info): 3 -> 1 (root=...\Branch1, excluded=...\Branch2;...\Branch3)
hover(is_sensitive_info): 1 def, 0 ref
hover(is_sensitive_info): scan 6 ref
```

`probe: redirect ACTIVE` 表示改道生效；`NOT ACTIVE` 说明有别的包也接管了该命令。

## 注意

- 需要 Sublime Text 4（4050+，`symbol_locations` 需要 4085+；已在 build 4200 验证）。
- 隔离目录必须在同一个窗口里打开（按窗口判断当前文件属于哪个 root）。
- 只过滤“跳转类”结果，不动索引本身，也不改语言服务器。
- 悬停弹窗是插件自己画的，标题为 `Definition(s) of` / `Reference(s) of`；
  链接点击走 ST 的 `open_symbol_definition`，和原生弹窗行为一致。
- 引用扫描只匹配整词、跳过常见构建/依赖目录，不解析语法；大型仓库首次扫描
  单个符号约 1–3 秒（后台线程，5 分钟缓存），觉得慢可以关掉 `reference_scan`。
- 命名空间/作用域的推断结果按文件缓存，缓存键带 mtime + 大小，外部改文件
  （git 切分支、格式化）后会自动重读，不会拿旧内容判断。
- 方法的作用域判断是静态的：同一个类、`include` / `extend` / `prepend` 进来的模块、
  父类，以及这些模块/父类自己再 include 的模块、父类的父类（最多向上展开 5 层，
  遇到循环会跳过）。动态 `include`/`class_eval`/`included do` 里定义的方法认不出；
  `include` 之后裸写常量也不追。
- `Ctrl+左键`被本插件接管后会失去原生“加光标”（多选）功能；需要多光标时把
  `ctrl_click` 设为 `false`，或改用中键/`Ctrl+Shift+左键` 的等价操作。
